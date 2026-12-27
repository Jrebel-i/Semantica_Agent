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
):
    from .impacts import blocking_reasons

    return blocking_reasons(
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
    from semantica_agent.modules.warehouse.models import DtbPullBatch

    from .diff import compare
    from .impacts import cause, changes, impacts
    from .join_guard import join_blocks
    from .sources import compile_sources

    pid = project.project_id
    if online_recall is None:
        online_recall = effective_recall(session, inputs)
    blocked = impacts(session, inputs, online_recall=online_recall)
    # Consent can change independently of both the release pointer and B batch.
    revoked = revoked_clue_refs(session, inputs, actor_user_id, permission)
    if revoked:
        from .diff import _walk
        from .impacts import dependencies

        edges, _ = dependencies(inputs)
        for ref in _walk(edges, revoked):
            item = cause(inputs, ref, "source_withdrawn", "cli_consent")
            blocked[ref].append(dict(item, recovery_basis=None))
    if not inputs["b_version"]:
        return blocked
    latest = session.scalar(
        select(DtbPullBatch.batch_id)
        .where(
            DtbPullBatch.project_id == pid,
            DtbPullBatch.status == "succeeded",
            DtbPullBatch.snapshot_status == "imported",
        )
        .order_by(DtbPullBatch.created_at.desc(), DtbPullBatch.batch_id.desc())
        .limit(1)
    )

    def merge(ref, item):
        if not any(row["id"] == item["id"] and not row["recovery_basis"] for row in blocked[ref]):
            blocked[ref].append(dict(item, recovery_basis=None))

    # Declaration state changes without a new B delivery. Check even the same batch.
    if inputs.get("grain_proofs"):
        from ..projects.pg_scope import authorize_grain_scope
        from ..warehouse.grain import active_grain_blocks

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
        for ref, reasons in grain_blocks.items():
            for reason in reasons:
                merge(ref, cause(inputs, ref, "grain_proof", reason, reason))

    try:
        for ref, diagnostics in join_blocks(
            session, project, inputs, actor_user_id=actor_user_id, permission=permission
        ).items():
            for join, report, reason in diagnostics:
                merge(ref, cause(inputs, join, "join_proof", report, f"{join} · {reason}"))
        if latest == inputs["b_version"] and comparable(session, inputs, inputs):
            return blocked
        candidate = None
        if online_recall:
            try:
                candidate = compile_sources(
                    session,
                    settings,
                    session.get(Project, pid),
                    allow_stale=True,
                    actor_user_id=actor_user_id,
                    grain_permission=permission,
                )
            except (AppError, ValueError, OSError, KeyError, TypeError):
                # A draft or stale topic must not prevent checking the live B snapshot.
                pass
        if candidate is None:
            # An archived release can recheck B without opening A or the current Git tree.
            from .sources import _warehouse

            candidate = dict(inputs, chunks=[], policy=dict(inputs["policy"]), quarantine={})
            _warehouse(session, settings, pid, candidate, {})
        if not comparable(session, inputs, candidate):
            raise ValueError("Scope baseline required")
        delta = compare(session, project, inputs, candidate)
        for item in changes(inputs, candidate, delta):
            merge(item["ref"], item)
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
