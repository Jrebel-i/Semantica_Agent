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
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.publication import lock_project

from .events import pending
from .indexes import verify_published
from .models import Build, CurrentRelease, Rollback
from .policy import baseline
from .schemas import ReleaseSummary, RollbackPreview
from .usecases import _available, check_scope, current_id, project_for
from .views import _runtime_blocks, require_native_release


def _summary(session, version, inputs):
    return ReleaseSummary(
        storage_backend="postgresql",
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
    raise AppError.conflict("RELEASE_CHANGED", "生效版本已变更，请重新预览")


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
    with factory.begin() as session:
        project = project_for(session, pid, actor, write=True)
        _available(session, pid)
        current = current_id(session, pid)
        if not current or current == target or expected and current != expected:
            _changed()
        before = baseline(session, pid, current)
        after = baseline(session, pid, target)
        require_native_release(project, after)
        if after["b_version"]:
            check_scope(session, settings, pid, after)
        blocked = _runtime_blocks(
            session,
            settings,
            project,
            after,
            actor_user_id=actor.user.user_id,
            permission="builds:manage",
            include_quarantine=True,
        )
        old, new = _dependencies(before), _dependencies(after)
        latest = latest_delivered_batch(session, pid) if after["b_version"] else None
        preview = RollbackPreview(
            current=_summary(session, current, before),
            target=_summary(session, target, after),
            dependencies=sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k)),
            disabled=sorted(blocked),
            pending=bool(pending(session, pid))
            or current_snapshot_ref(session, pid) != after["a_version"]
            or (project.git_head or "empty_tree") != after["c_commit"]
            or (latest.batch_id if latest else None) != after["b_version"],
        )

    try:
        verify_published(engine, settings, project, actor.user.user_id, target, after)
    except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
        raise AppError.conflict("ROLLBACK_UNAVAILABLE", "目标发布索引不完整，无法回滚") from exc
    preview.target.integrity = "verified"
    if expected is None:
        return preview
    if (preview.current.document_mode, preview.current.online_recall) != (
        preview.target.document_mode,
        preview.target.online_recall,
    ):
        raise AppError.conflict(
            "ZONE_A_POLICY_CONFLICT", "回滚不能改变文档治理策略，请先显式申请模式变更"
        )
    with factory.begin() as session:
        lock_project(session, pid)
        live = resolve_job_actor(
            session, user_id=actor.user.user_id, job_id=request_id, project_id=pid
        )
        locked_project = project_for(session, pid, live, write=True)
        _available(session, pid)
        # Reopen the exact sealed view under #20. Consent may have been revoked
        # during index verification even when the release digest is unchanged.
        locked_target = baseline(session, pid, target)
        if current_id(session, pid) != expected or locked_target != after:
            _changed()
        if locked_target["b_version"]:
            check_scope(session, settings, pid, locked_target)
        blocked = _runtime_blocks(
            session,
            settings,
            locked_project,
            locked_target,
            actor_user_id=live.user.user_id,
            permission="builds:manage",
            include_quarantine=True,
        )
        preview.disabled = sorted(blocked)
        from .pg_retention import pin_release

        pin_release(session, actor.user.user_id, pid, target)
        now = _utc_now()
        for event in pending(session, pid):
            event.state = "needs_reconcile"
            event.error_code = "ROLLBACK_PAUSED"
            event.updated_at = now
        from semantica_agent.modules.distillation.feedback_receipts import (
            snapshot_published_adoptions,
        )

        snapshot_published_adoptions(session, project_id=pid, release_id=current)
        from ..distillation.evolution.verification import refresh_project_alignment

        session.get(CurrentRelease, pid).release_id = target
        refresh_project_alignment(session, pid)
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
