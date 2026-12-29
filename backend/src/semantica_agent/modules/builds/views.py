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

from .graph_utils import manifest_dependencies, walk_graph
from .indexes import verify_published
from .models import Build
from .policy import baseline, digest, published_row, restrict
from .release_projection import project_release, retained_quarantine
from .usecases import check_scope, current_id
from .visibility import (
    effective_recall,
    hide_topics,
    online_policy,
    source_failures,
    withdrawals,
    withdrawn_anchor_docs,
    withdrawn_refs,
)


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
    a_frozen: bool = False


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
        a_recall_enabled, a_frozen = online_policy(session, inputs, version)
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
    inputs = project_release(inputs)
    withdrawn = frozenset()
    live_keys = ("reviews", "asset_reviews", "b_version", "evidence_manifest", "documents")
    if any(inputs.get(key) for key in live_keys):
        with create_session_factory(engine).begin() as session:
            if inputs["b_version"]:
                check_scope(session, settings, pid, inputs)
            recall, frozen = online_policy(session, inputs, version)
            a_recall_enabled = a_recall_enabled and recall
            a_frozen = a_frozen or frozen
            docs, restricted = live_source_restrictions(
                session,
                pid,
                inputs,
                online_recall=a_recall_enabled,
                actor_user_id=user_id,
                permission=permission,
            )
            withdrawn = _exclude_withdrawn(session, pid, inputs, blocked=docs)
            hidden = restricted.keys() & inputs.get("topics", {}).keys()
            non_topic = {ref: reasons for ref, reasons in restricted.items() if ref not in hidden}
            if non_topic:
                restrict(inputs, non_topic)
            hide_topics(inputs, hidden)
            withdrawn |= hidden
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
        a_frozen,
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


def _exclude_withdrawn(session, pid, inputs, *, blocked=None):
    """Filter only search projections. Pinned evidence retains its original anchors."""
    if blocked is None:
        blocked = _withdrawn_documents(session, pid, inputs["documents"])
    if not blocked:
        return frozenset()
    sections = frozenset(
        chunk["source"]
        for chunk in inputs["chunks"]
        if chunk["zone"] == "A" and chunk["doc_id"] in blocked
    )
    removed_nodes = set(blocked) | set(sections)
    for node in inputs.get("graph", ()):
        if node.get("zone") == "A" and (
            node["id"] in removed_nodes
            or node.get("doc_id") in blocked
            or any(src in removed_nodes for src in node.get("sources", ()))
        ):
            removed_nodes.add(node["id"])
    inputs["chunks"] = [c for c in inputs["chunks"] if c["source"] not in sections]
    inputs["mentions"] = [m for m in inputs["mentions"] if m["doc_id"] not in blocked]
    if removed_nodes and inputs.get("graph"):
        inputs["graph"] = [n for n in inputs["graph"] if n["id"] not in removed_nodes]
        for n in inputs["graph"]:
            for key in ("sources", "reverse_refs"):
                if key in n:
                    n[key] = [ref for ref in n[key] if ref not in removed_nodes]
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


def live_source_restrictions(
    session,
    pid: str,
    inputs: dict,
    *,
    online_recall=None,
    actor_user_id=None,
    permission="ask:chat",
) -> tuple[set[str], dict[str, list[str]]]:
    """Compute read-only live source restrictions (withdrawals, transient damage, revoked clues)."""
    docs = _withdrawn_documents(session, pid, inputs.get("documents", {}))
    anchor_withdrawn = withdrawn_anchor_docs(session, pid, inputs)
    all_withdrawn = docs | anchor_withdrawn
    if online_recall is None:
        online_recall = effective_recall(session, inputs)
    failures = source_failures(session, inputs, online_recall=online_recall)
    damage_roots = {
        ref
        for ref, items in failures.items()
        if any(code == "evidence_damaged" for code, _ in items)
    }
    withdrawn_roots = (
        docs
        | withdrawn_refs(inputs, all_withdrawn)
        | revoked_clue_refs(session, inputs, actor_user_id, permission)
    )
    zone_a_nodes = {n["id"] for n in inputs.get("graph", ()) if n.get("zone") == "A"}
    restricted: dict[str, list[str]] = {}
    if withdrawn_roots or damage_roots:
        edges, _ = manifest_dependencies(inputs)
        for ref in sorted(walk_graph(edges, withdrawn_roots) - docs - zone_a_nodes):
            restricted.setdefault(ref, []).append("项目来源已撤回")
        for ref in sorted(walk_graph(edges, damage_roots) - docs - zone_a_nodes):
            restricted.setdefault(ref, []).append("证据损坏或授权失效")
    return docs, restricted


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
    """Compatibility for callers still consuming a map of live source restrictions."""
    _, restricted = live_source_restrictions(
        session,
        project.project_id,
        inputs,
        online_recall=online_recall,
        actor_user_id=actor_user_id,
        permission=permission,
    )
    blocks = retained_quarantine(inputs) if include_quarantine else {}
    for ref, reasons in restricted.items():
        blocks[ref] = sorted(set(blocks.get(ref, ())) | set(reasons))
    return blocks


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
    """Compatibility shim returning only live source-visibility restrictions."""
    _, restricted = live_source_restrictions(
        session,
        project.project_id,
        inputs,
        online_recall=online_recall,
        actor_user_id=actor_user_id,
        permission=permission,
    )
    result = {}
    for ref, reasons in restricted.items():
        items = []
        for reason in reasons:
            code = "evidence_damaged" if reason == "证据损坏或授权失效" else "source_withdrawn"
            key = digest(json.dumps([project.project_id, ref, code, reason], ensure_ascii=False))
            items.append(
                {
                    "id": key,
                    "ref": ref,
                    "definition_sha256": digest(ref),
                    "cause_code": code,
                    "trigger_evidence": code,
                    "reason": reason,
                    "recovery_basis": None,
                }
            )
        result[ref] = items
    return result
