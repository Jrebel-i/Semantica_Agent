"""Verify immutable snapshots outside the write transaction and switch under the project lock."""

from uuid import uuid4

from sqlalchemy import Engine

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
from .indexes import open_reader
from .models import CurrentRelease, Rollback
from .policy import baseline
from .schemas import ReleaseSummary, RollbackPreview
from .usecases import _available, check_scope, current_id, project_for
from .views import _runtime_blocks


def _summary(version, inputs):
    return ReleaseSummary(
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
            current=_summary(current, before),
            target=_summary(target, after),
            dependencies=sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k)),
            disabled=sorted(after["quarantine"].keys() | blocked.keys()),
            pending=bool(pending(session, pid))
            or current_snapshot_ref(session, pid) != after["a_version"]
            or (project.git_head or "empty_tree") != after["c_commit"]
            or (latest.batch_id if latest else None) != after["b_version"],
        )
    try:
        reader = open_reader(settings, engine, project, after["index_config"])
        reader.verify(target, after["graph"], after["chunks"])
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError(
            status_code=409, code="ROLLBACK_UNAVAILABLE", message="目标发布索引不完整，无法回滚"
        ) from exc
    if expected is None:
        return preview
    with factory.begin() as session:
        lock_project(session, pid)
        live = resolve_job_actor(session, user_id=actor.user.user_id, job_id=request_id)
        project_for(session, pid, live, write=True)
        _available(session, pid)
        if current_id(session, pid) != expected or baseline(session, pid, target) != after:
            _changed()
        if after["b_version"]:
            check_scope(session, settings, pid, after)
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
