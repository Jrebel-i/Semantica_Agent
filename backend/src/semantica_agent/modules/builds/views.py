"""Internal verified read view for retrieval and export adapters."""

import json
from dataclasses import dataclass

from sqlalchemy import Engine, select

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory, database_session
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.projects.models import Project

from .indexes import verify_published
from .models import Build
from .policy import baseline, comparable, digest, published_row, restrict
from .usecases import check_scope, current_id
from .visibility import effective_recall, hide_topics, withdrawals


@dataclass(frozen=True)
class ReleaseView:
    project_id: str
    release_id: str
    manifest: dict
    vectors: dict[str, list[float]] | None = None
    storage_backend: str = "postgresql"
    manifest_digest: str = ""
    member_count: int | None = None
    a_recall_enabled: bool = True
    withdrawn_sections: frozenset[str] = frozenset()


def require_native_release(project: Project, manifest: dict) -> None:
    """Only warehouse releases are tied to the pinned native model contract."""
    from ..semantics.native import REVISION

    if project.project_type == "warehouse" and manifest.get("ossie_revision") != REVISION:
        raise AppError.conflict(
            "OSSIE_REVISION_MISMATCH", "发布的 Ossie 修订缺失或不匹配，请重新构建"
        )


def read_release(
    engine: Engine, settings: Settings, pid: str, *, user_id: str, release_id: str | None = None
) -> ReleaseView:
    """Pin once per request. Callers must also enforce their tool and evidence scopes."""
    return _read(engine, settings, pid, user_id, release_id, permission="ask:chat")


def current_for_export(
    engine: Engine,
    settings: Settings,
    pid: str,
    *,
    user_id: str,
    expected: str | None,
    catalog: bool = False,
) -> ReleaseView:
    """Exports guard the current version. The read-only catalog can pin history."""
    return _read(
        engine, settings, pid, user_id, expected, permission="knowledge:assets", catalog=catalog
    )


def read_for_search(engine, settings, pid, user_id, release_id, *, permission):
    if permission not in {"retrieval:debug", "ask:chat"}:
        raise AppError.forbidden("RETRIEVAL_FORBIDDEN", "没有检索权限")
    return _read(
        engine,
        settings,
        pid,
        user_id,
        release_id,
        permission=permission,
        search=True,
    )


def _read(
    engine,
    settings,
    pid,
    user_id,
    release_id,
    *,
    permission,
    search=False,
    source_only=False,
    catalog=False,
) -> ReleaseView:
    export = permission == "knowledge:assets"
    with database_session(engine) as session:
        actor = resolve_job_actor(session, user_id=user_id, job_id="release_read", project_id=pid)
        require_permission(actor, permission, project_id=pid)
        project = session.get(Project, pid)
        version = (
            current_id(session, pid)
            if (export and not catalog) or release_id is None
            else release_id
        )
        if export:
            if project and project.status != "active":
                raise AppError.conflict("PROJECT_INACTIVE", "归档项目暂停导出")
            if project and project.project_type != "warehouse":
                raise AppError.conflict("WAREHOUSE_REQUIRED", "纯知识项目不支持物理模型导出")
            if release_id is not None and release_id != version:
                raise AppError.conflict("RELEASE_CHANGED", "生效版本已变更，请重新预览")
        build = published_row(session, pid, version, Build.storage_backend) if version else None
        if catalog and release_id and not build:
            raise AppError.conflict("RELEASE_CHANGED", "指定发布不可用")
        if not project or project.status != "active" or not build:
            raise AppError.not_found("RELEASE_NOT_FOUND", "没有可读的发布版本")
        if digest(build.manifest) != build.published_digest:
            raise AppError.unavailable("RELEASE_INVALID", "发布清单无法核验")
        inputs = json.loads(build.manifest)
        require_native_release(project, inputs)
        a_recall_enabled = effective_recall(session, inputs, version)
        if inputs["b_version"]:
            check_scope(session, settings, pid, inputs)
        published = build.storage_backend
        if published != "postgresql":
            raise AppError.conflict("RELEASE_BACKEND_UNAVAILABLE", "发布存储类型无效")
        fingerprint = build.published_digest
        member_count = len(inputs["chunks"]) + len(inputs["graph"])
    try:
        # The PG search adapter verifies the seal and authorization in its query transaction.
        vectors = None
        if not source_only and (not search or engine.dialect.name == "sqlite"):
            vectors = verify_published(
                engine, settings, project, user_id, version, inputs, permission, search=search
            )
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError.unavailable("RELEASE_UNAVAILABLE", "发布索引无法核验") from exc
    withdrawn = frozenset()
    if (
        inputs.get("reviews")
        or inputs["b_version"]
        or inputs.get("evidence_manifest")
        or (search and inputs.get("documents"))
    ):
        with create_session_factory(engine).begin() as session:
            if inputs["b_version"]:
                check_scope(session, settings, pid, inputs)
            a_recall_enabled = a_recall_enabled and effective_recall(session, inputs, version)
            blocked = _runtime_blocks(
                session,
                settings,
                project,
                inputs,
                online_recall=a_recall_enabled,
                actor_user_id=user_id,
                permission=permission,
            )
            restrict(inputs, blocked)
            hidden = blocked.keys() & inputs.get("topics", {}).keys()
            hide_topics(inputs, hidden)
            for ref in hidden:
                inputs["quarantine"].pop(ref, None)
            withdrawn = frozenset(hidden) | _exclude_withdrawn(session, pid, inputs)
    if vectors is not None:
        vectors = {chunk["id"]: vectors[chunk["id"]] for chunk in inputs["chunks"]}
    return ReleaseView(
        pid,
        version,
        inputs,
        vectors,
        published,
        fingerprint,
        member_count,
        a_recall_enabled,
        withdrawn,
    )


def effective_document_versions(session, pid: str) -> dict[str, str]:
    """Only the verified current release can mark a document version effective."""
    version = current_id(session, pid)
    if not version:
        return {}
    try:
        documents = baseline(session, pid, version).get("documents", {})
    except AppError as exc:
        if exc.code != "BUILD_BASE_INVALID":
            raise
        # An unverifiable release cannot establish effectiveness or block source access.
        return {}
    blocked = _withdrawn_documents(session, pid, documents)
    return {doc: meta["version_id"] for doc, meta in documents.items() if doc not in blocked}


def _withdrawn_documents(session, pid, docs):
    return set(withdrawals(session, pid, docs))


def _exclude_withdrawn(session, pid, inputs):
    """Filter only search projections. Pinned evidence retains its original anchors."""
    blocked = _withdrawn_documents(session, pid, inputs["documents"])
    if not blocked:
        return frozenset()
    sections = frozenset(
        chunk["source"]
        for chunk in inputs["chunks"]
        if chunk["zone"] == "A" and chunk["doc_id"] in blocked
    )
    inputs["chunks"] = [c for c in inputs["chunks"] if c["source"] not in sections]
    inputs["mentions"] = [m for m in inputs["mentions"] if m["doc_id"] not in blocked]
    return sections


def approval_refs(view):
    """Resolve a release's exact revision owners, including inherited evidence."""
    from collections import defaultdict

    result = defaultdict(set)

    def add(record, ref):
        if record and record.get("proposal_id") and type(record.get("revision")) is int:
            result[record["proposal_id"], record["revision"]].add(ref)

    for row in view.get("evidence_manifest", []):
        add(row, row["entity_ref"])
    for ref, row in view.get("asset_reviews", {}).items():
        add(row, ref)
    for node in view.get("graph", []):
        if node.get("zone") == "C":
            add(view.get("reviews", {}).get(node.get("file_path")), node["id"])
    return result


def revoked_clue_refs(db, view, user_id, permission):
    from ..distillation.evolution_models import CliEvolutionClue as C
    from ..distillation.evolution_models import EvolutionRevisionSource as S
    from ..distillation.evolution_models import EvolutionSignal as Signal
    from ..distillation.models import DistillationRevision as R
    from ..projects.pg_scope import evolution_read_scope

    owners = approval_refs(view)
    if not owners:
        return set()
    pid = view["project_id"]
    if not user_id:
        # Unauthenticated internal previews cannot establish a live consent proof.
        from ..distillation.models import DistillationProposal as P

        revoked = set(
            db.scalars(
                select(P.proposal_id).filter_by(project_id=pid, commit_error_code="SOURCE_REVOKED")
            )
        )
        return {ref for (key, _), refs in owners.items() if key in revoked for ref in refs}
    with evolution_read_scope(db, project_id=pid, actor_user_id=user_id, permission=permission):
        revoked = select(C.clue_id).where(C.project_id == pid, C.state == "REVOKED")
        signals = select(Signal.signal_id).where(
            Signal.project_id == pid, Signal.source_ref.in_(revoked)
        )
        rows = db.execute(
            select(R.proposal_id, R.revision).where(
                R.project_id == pid,
                S.project_id == pid,
                R.revision_id == S.revision_id,
                R.proposal_id.in_({k for k, _ in owners}),
                S.source_id.in_(revoked) | S.signal_id.in_(signals),
            )
        )
        return {ref for row in rows for ref in owners.get(tuple(row), ())}


def _runtime_blocks(
    session,
    settings,
    project,
    inputs,
    *,
    online_recall=None,
    actor_user_id=None,
    permission="ask:chat",
    include_quarantine=False,
):
    from .impacts import blocking_reasons

    blocks = blocking_reasons(
        runtime_impacts(
            session,
            settings,
            project,
            inputs,
            online_recall=online_recall,
            actor_user_id=actor_user_id,
            permission=permission,
        )
    )
    if include_quarantine:
        for ref, reasons in inputs["quarantine"].items():
            if ref in inputs["evidence"] and not inputs["evidence"][ref]["sql_eligible"]:
                # Eligibility belongs to this release. Its historical compiler messages
                # must not masquerade as today's physical diagnosis in delivery.
                blocks.setdefault(ref, ["固定发布未授予 SQL 执行资格"])
            else:
                blocks[ref] = sorted(set(blocks.get(ref, ())) | set(reasons))
    return blocks


def _published_failures(inputs):
    from .table_diff import published_type_failures

    check_types = False
    # Compiler diagnostics on the sealed release remain useful even without a ledger row.
    for ref, reasons in inputs["quarantine"].items():
        node = inputs["evidence"].get(ref)
        if not node or node.get("status") == "valid" or ref in inputs.get("join_failures", {}):
            continue
        for reason in reasons:
            if reason.startswith("B1 未找到原物理列"):
                detail = f"{node['table_ref']}.{node['column']} · {reason}"
                yield ref, "b1_missing_column", detail, ref
            elif reason.startswith("B1 列类型"):
                yield ref, "b1_type_drift", reason, ref
            elif "B1 类型" in reason or "B1 列类型" in reason:
                check_types = True
            elif "粒度" in reason:
                yield ref, "grain_proof", reason, ref
            elif "B1" in reason:
                yield ref, "physical", reason, ref
    if check_types:
        yield from published_type_failures(inputs)


def _reviewed_field_types(session, pid, inputs):
    """Resolve the reviewed baseline column types only for fields isolated by type drift."""
    quarantined = [
        (ref, node)
        for ref, node in inputs["evidence"].items()
        if ref.startswith("field:")
        and not node.get("sql_eligible")
        and node.get("table_ref")
        and node.get("column")
        and any(
            r.startswith("B1 列类型") or "B1 类型" in r
            for r in inputs.get("quarantine", {}).get(ref, ())
        )
    ]
    if not quarantined:
        return {}
    from semantica_agent.modules.distillation.models import DistillationRevision
    from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot

    reviews = inputs.get("reviews", {})
    by_file = {}
    for _, node in quarantined:
        path = node.get("file_path")
        if path and path not in by_file:
            rev = reviews.get(path)
            if rev and rev.get("proposal_id") and rev.get("revision") is not None:
                by_file[path] = session.scalar(
                    select(DistillationRevision.b_snapshot_ref).where(
                        DistillationRevision.project_id == pid,
                        DistillationRevision.proposal_id == rev["proposal_id"],
                        DistillationRevision.revision == rev["revision"],
                    )
                )
            else:
                by_file[path] = None
    result = {}
    cache = {}
    for ref, node in quarantined:
        table_fqn = node["table_ref"]
        batch_id = by_file.get(node.get("file_path"))
        key = (table_fqn, batch_id)
        if key not in cache:
            row = None
            if batch_id and batch_id != "b_snap_empty":
                row = session.scalar(
                    select(ZoneBTableSnapshot).where(
                        ZoneBTableSnapshot.project_id == pid,
                        ZoneBTableSnapshot.batch_id == batch_id,
                        ZoneBTableSnapshot.table_fqn == table_fqn,
                    )
                )
            if row is None:
                row = session.scalar(
                    select(ZoneBTableSnapshot)
                    .join(
                        DtbPullBatch,
                        (DtbPullBatch.project_id == ZoneBTableSnapshot.project_id)
                        & (DtbPullBatch.batch_id == ZoneBTableSnapshot.batch_id),
                    )
                    .where(
                        ZoneBTableSnapshot.project_id == pid,
                        ZoneBTableSnapshot.table_fqn == table_fqn,
                        DtbPullBatch.status == "succeeded",
                        DtbPullBatch.snapshot_status == "imported",
                        DtbPullBatch.scope_hash == inputs.get("scope_hash"),
                    )
                    .order_by(DtbPullBatch.created_at.asc(), DtbPullBatch.batch_id.asc())
                    .limit(1)
                )
            cache[key] = (
                {
                    c["column_name"]: c["data_type"].strip().lower()
                    for c in json.loads(row.columns_json)
                }
                if row
                else {}
            )
        if col_type := cache[key].get(node["column"]):
            result[ref] = col_type
    return result


def runtime_impacts(
    session,
    settings,
    project,
    inputs,
    *,
    online_recall=None,
    actor_user_id=None,
    permission="ask:chat",
):
    """Apply negative evidence only. Never add an unpublished asset to a pinned read."""
    from semantica_agent.modules.warehouse.delivery import latest_delivered_batch

    from .diff import _walk
    from .impacts import cause, dependencies, impacts
    from .join_guard import join_blocks
    from .table_diff import current_physical_failures, tables

    pid = project.project_id
    if online_recall is None:
        online_recall = effective_recall(session, inputs)
    blocked = impacts(session, inputs, online_recall=online_recall)
    # Consent can change independently of both the release pointer and B batch.
    revoked = revoked_clue_refs(session, inputs, actor_user_id, permission)
    edges, _ = dependencies(inputs)
    if revoked:
        for root in revoked:
            item = cause(inputs, root, "source_withdrawn", "cli_consent")
            for ref in _walk(edges, [root]):
                blocked[ref].append(dict(item, recovery_basis=None))
    if not inputs["b_version"]:
        return blocked
    batch = latest_delivered_batch(session, pid)
    latest = batch.batch_id if batch else None

    def merge(ref, item):
        if not any(row["id"] == item["id"] and not row["recovery_basis"] for row in blocked[ref]):
            blocked[ref].append(dict(item, recovery_basis=None))

    def physical(findings, version):
        for root, code, reason, field_ref in findings:
            item = cause(inputs, root, code, f"{version} · {reason}", reason)
            node = inputs["evidence"].get(field_ref, {})
            if code != "grain_proof" and node.get("table_ref"):
                item.update(table_fqn=node["table_ref"], column=node.get("column"))
            for target in _walk(edges, [root]):
                merge(target, item)

    def join_failure(root, report, reason):
        item = cause(inputs, root, "join_proof", report, reason)
        for target in _walk(edges, [root]):
            if not any(
                row["cause_code"] == "join_proof"
                and row["ref"] == root
                and row["trigger_evidence"] == report
                and not row["recovery_basis"]
                for row in blocked[target]
            ):
                merge(target, item)

    for root, report in inputs.get("join_failures", {}).items():
        join_failure(root, report, "、".join(inputs["quarantine"].get(root, ())))
    # Declaration state changes without a new B delivery. Check even the same batch.
    if inputs.get("grain_proofs"):
        from ..projects.pg_scope import authorize_grain_scope
        from ..warehouse.grain import active_grain_blocks, grain_reason

        if actor_user_id:
            try:
                authorize_grain_scope(
                    session, project_id=pid, actor_user_id=actor_user_id, permission=permission
                )
                grain_blocks = active_grain_blocks(session, pid, inputs)
            except AppError as exc:
                if exc.status_code not in (401, 403):
                    raise
                # Keep unrelated assets readable, including on SQLite without RLS.
                grain_blocks = active_grain_blocks(session, pid, inputs, authorized=False)
        else:
            grain_blocks = active_grain_blocks(session, pid, inputs)
        declarations = (
            {
                grain_reason(pid, proof, ref): name
                for name, proof in inputs["grain_proofs"].items()
                if proof.get("declaration_id")
                for ref in proof["affected_refs"]
            }
            if grain_blocks
            else {}
        )
        for ref, reasons in grain_blocks.items():
            for reason in reasons:
                item = cause(inputs, ref, "grain_proof", reason, reason)
                item["table_fqn"] = declarations.get(reason)
                merge(ref, item)

    try:
        live = join_blocks(
            session, project, inputs, actor_user_id=actor_user_id, permission=permission
        )
        for ref, diagnostics in live.items():
            for join, report, reason in diagnostics:
                if ref == join:
                    join_failure(join, report, f"{join} · {reason}")
        if latest == inputs["b_version"] and comparable(session, inputs, inputs):
            physical(_published_failures(inputs), latest)
            return blocked
        if not batch:
            raise ValueError("Missing imported snapshot")
        candidate = dict(
            project_id=pid,
            b_version=latest,
            scope_hash=batch.scope_hash,
            scope=json.loads(batch.scope_snapshot_json)["catalog_whitelist"],
            manifest_sha256=batch.manifest_sha256,
        )
        check_scope(session, settings, pid, candidate)
        if not comparable(session, inputs, candidate):
            raise ValueError("Scope baseline required")
        current = {
            "table:" + name: {"payload": table.schema}
            for name, table in tables(session, candidate).items()
            if table.schema["query_policy"] == "queryable"
        }
        physical(
            current_physical_failures(
                inputs, current, reviewed_types=_reviewed_field_types(session, pid, inputs)
            ),
            latest,
        )
    except (AppError, ValueError, OSError, KeyError, TypeError):
        for node in inputs["graph"]:
            if node["zone"] == "B" or node.get("sql_eligible"):
                merge(
                    node["id"],
                    cause(
                        inputs,
                        node["id"],
                        "unknown",
                        latest or inputs["b_version"],
                        "来源变更尚无法核验",
                    ),
                )
    return blocked
