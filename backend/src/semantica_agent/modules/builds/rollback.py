"""Verify immutable snapshots outside the write transaction and switch under the project lock."""

from uuid import uuid4

from sqlalchemy import Engine, select

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents.snapshots import current_snapshot_ref
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _record_audit,
    _utc_now,
    resolve_job_actor,
)
from semantica_agent.modules.warehouse.publication import latest_success, lock_project

from .events import pending
from .indexes import verify_published
from .models import Build, CurrentRelease, Rollback
from .policy import baseline
from .schemas import ReleaseSummary, RollbackPreview
from .usecases import _available, check_scope, current_id, project_for
from .views import _runtime_blocks


def _summary(session, version, inputs):
    return ReleaseSummary(
        storage_backend="postgresql"
        if inputs["index_config"]["backend"] == "postgresql"
        else "legacy",
        document_mode=inputs.get("a_policy", {}).get("mode", "bootstrap"),
        online_recall=inputs.get("a_policy", {}).get("online_recall", True),
        integrity="pending",
        reused_chunks=session.scalar(
            select(Build.reused_chunks).where(
                Build.project_id == inputs["project_id"], Build.release_id == version
            )
        ),
        release_id=version,
        a_version=inputs["a_version"],
        b_version=inputs["b_version"],
        c_commit=inputs["c_commit"],
        mapping_sha256=inputs["mapping_sha256"],
        graph_version=version,
        vector_version=version,
    )


def _dependencies(inputs):
    refs = {row["id"]: (row["sources"], None, None) for row in inputs["graph"]}
    for ref, item in inputs["evidence"].items():
        refs[ref] = (
            item["sources"],
            item.get("table_ref"),
            item.get("column"),
            item["sql_eligible"],
        )
    return refs


def _changed():
    raise AppError(status_code=409, code="RELEASE_CHANGED", message="生效版本已变更，请重新预览")


def rollback(
    engine: Engine,
    settings: Settings,
    pid: str,
    target: str,
    actor: SessionData,
    *,
    expected: str | None = None,
    request_id: str | None = None,
) -> RollbackPreview:
    factory = create_session_factory(engine)
    with factory() as session:
        project = project_for(session, pid, actor, write=True)
        _available(session, pid)
        current = current_id(session, pid)
        if not current or current == target or expected and current != expected:
            _changed()
        before = baseline(session, pid, current)
        after = baseline(session, pid, target)
        if after["b_version"]:
            check_scope(session, settings, pid, after)
            blocked = _runtime_blocks(session, settings, project, after)
        else:
            blocked = {}
        old, new = _dependencies(before), _dependencies(after)
        latest = latest_success(session, pid) if after["b_version"] else None
        preview = RollbackPreview(
            current=_summary(session, current, before),
            target=_summary(session, target, after),
            dependencies=sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k)),
            disabled=sorted(after["quarantine"].keys() | blocked.keys()),
            pending=bool(pending(session, pid))
            or current_snapshot_ref(session, pid) != after["a_version"]
            or (project.git_head or "empty_tree") != after["c_commit"]
            or (latest.batch_id if latest else None) != after["b_version"],
        )

    def authorize_switch(identity):
        if preview.current.storage_backend != preview.target.storage_backend:
            from .cutover import check
            from .document_policy import authorize

            authorize(identity, pid)
            if preview.target.storage_backend == "postgresql":
                check(settings, pid, identity, current, expected or current)

    authorize_switch(actor)
    try:
        verify_published(engine, settings, project, actor.user.user_id, target, after)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError(
            status_code=409, code="ROLLBACK_UNAVAILABLE", message="目标发布索引不完整，无法回滚"
        ) from exc
    preview.target.integrity = "verified"
    if expected is None:
        return preview
    if (preview.current.document_mode, preview.current.online_recall) != (
        preview.target.document_mode,
        preview.target.online_recall,
    ):
        raise AppError(
            status_code=409,
            code="ZONE_A_POLICY_CONFLICT",
            message="回滚不能改变文档治理策略，请先显式申请模式变更",
        )
    with factory.begin() as session:
        lock_project(session, pid)
        live = resolve_job_actor(session, user_id=actor.user.user_id, job_id=request_id)
        project_for(session, pid, live, write=True)
        authorize_switch(live)
        _available(session, pid)
        if current_id(session, pid) != expected or baseline(session, pid, target) != after:
            _changed()
        if after["b_version"]:
            check_scope(session, settings, pid, after)
        if preview.current.storage_backend != preview.target.storage_backend:
            from .cutover import lock_versions

            # Legacy readers verify the two stores only. Frozen vectors remain
            # readable after the embedding service has been rotated.
            legacy = after if preview.target.storage_backend == "legacy" else before
            versions = legacy["index_config"]["services"]
            lock_versions(
                session,
                {"services": {k: v for k, v in versions.items() if k in {"neo4j", "milvus"}}},
            )
        if after["index_config"]["backend"] == "postgresql":
            from .pg_retention import pin_release

            pin_release(session, actor.user.user_id, pid, target)
        now = _utc_now()
        for event in pending(session, pid):
            event.state = "needs_reconcile"
            event.error_code = "ROLLBACK_PAUSED"
            event.updated_at = now
        session.get(CurrentRelease, pid).release_id = target
        key = uuid4().hex
        session.add(
            Rollback(
                rollback_id=key,
                project_id=pid,
                previous=current,
                target=target,
                user_id=actor.user.user_id,
                created_at=now,
            )
        )
        _record_audit(
            session,
            action="build_rollback",
            outcome="success",
            request_id=request_id,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            now=now,
            reason_code=key,
        )
    return preview
