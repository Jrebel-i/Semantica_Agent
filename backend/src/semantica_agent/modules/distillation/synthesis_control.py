"""Commit a versioned run transition, S01 dispatch and replay receipt together."""

from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session
from semantica_agent.modules.projects.models import Project

from . import budget_ledger
from . import evidence_ledger as ledger
from .evidence_sources import read_one_source, reauthorize
from .frozen_sources import freeze_sources
from .synthesis_review import (
    MigrationDecision,
    MigrationReviewRecord,
    clear_run_blocker,
    migration_review_kind,
    reopen_evidence,
)


class SynthesisCommand(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    expected_version: int = Field(ge=1)
    idempotency_key: str = Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9._:-]+$")
    retry_uncertain: bool = False


class MigrationReviewCommand(SynthesisCommand, MigrationDecision):
    pass


class SynthesisControlResult(BaseModel):
    synthesis_run_id: str
    version: int
    phase: str
    job_id: str | None
    previous_id: str | None


def visible_phase(db, run):
    if run.phase == "queued":
        from .synthesis_worker import pause_requested

        if pause_requested(db, run):
            return "pausing"
    return run.phase


def actions(phase, *, review_kind=None, baseline_stale=False):
    allowed = _phase_actions(phase, review_kind)
    if baseline_stale:
        return [action for action in allowed if action == "reanalyze"]
    return allowed


def _phase_actions(phase, review_kind):
    if phase in ("kept", "superseded"):
        return []
    if phase == "pausing":
        return ["cancel"]
    if phase == "queued":
        return ["pause", "cancel"]
    if review_kind:
        return ["supplement", "keep", "reanalyze"]
    if phase == "cancelled":
        return ["resume", "reanalyze"]
    if phase in ("discovered", "blocked", "failed", "paused"):
        return ["resume", "reanalyze", "cancel"]
    return ["reanalyze"]


def _changed(run):
    return AppError.conflict(
        "SYNTHESIS_VERSION_CHANGED",
        "执行或操作已变化，请重新核对进度",
        data=dict(version=run.version, phase=run.phase),
    )


def budget_available(db, run):
    # S01 does not spend model quota. The dispatcher atomically reserves the
    # exact request later. Reject an already exhausted parent before enqueuing.
    for concept in ("", run.run_id):
        row = db.get(
            budget_ledger._Scope, (run.project_id, run.task_id, concept, ""), with_for_update=True
        )
        if not row:
            continue
        try:
            budget_ledger._remaining([row], _utc_now())
        except TimeoutError:
            return False
        if row.usage["overruns"] or any(
            row.usage[k] >= row.limits[k] for k in budget_ledger._USAGE
        ):
            return False
    return True


def _exhausted():
    return AppError.conflict("SYNTHESIS_BUDGET_EXHAUSTED", "任务或概念的剩余额度不足")


def project_lock(db, pid, uid, *, locked=False):
    project = db.get(Project, pid, with_for_update=not locked)
    actor = resolve_job_actor(db, user_id=uid, job_id="synthesis_control", project_id=pid)
    for permission in ("distill:manage", "knowledge:assets", "ask:chat"):
        require_permission(actor, permission, project_id=pid)
    if not project or project.status != "active":
        raise AppError.conflict("PROJECT_INACTIVE", "项目不可用，无法更改执行状态")


def _check(db, settings, pid, rid, uid, action, body):
    from semantica_agent.modules.documents.snapshots import has_preloaded_evidence

    from .synthesis_locks import lock_run
    from .synthesis_records import Operation

    run = lock_run(
        db,
        rid,
        pid=pid,
        preflight=action in ("resume", "supplement") and not has_preloaded_evidence(db, pid),
    )
    project_lock(db, pid, uid, locked=run is not None)
    if not run or run.frozen.get("project_id") != pid:
        raise AppError.not_found("SYNTHESIS_RUN_NOT_FOUND", "未找到该执行")
    receipt = db.scalar(
        select(Operation).filter_by(run_id=rid, user_id=uid, key=body.idempotency_key)
    )
    if action in ("resume", "supplement", "reanalyze"):
        from .synthesis_records import verify_run_origin

        verify_run_origin(db, run, uid, latest=action == "reanalyze")
    if action != "reanalyze" or (run.source == "migration" and run.phase in ("blocked", "failed")):
        reauthorize(
            db, user_id=uid, settings=settings, frozen=run.frozen,
            metadata_only=action == "reanalyze",
        )
    if receipt:
        if (
            receipt.action != action
            or receipt.expected_version != body.expected_version
            or receipt.retry_uncertain != body.retry_uncertain
            or (
                isinstance(body, MigrationDecision)
                and receipt.result.get("review", {}).get("reason") != body.reason
            )
        ):
            raise _changed(run)
        result = SynthesisControlResult.model_validate(receipt.result)
        if action == "reanalyze":
            child = db.get(ledger.Run, result.synthesis_run_id)
            if not child or child.project_id != pid or child.previous_id != rid:
                raise ledger.invalid()
            reauthorize(db, user_id=uid, settings=settings, frozen=child.frozen)
        return run, result
    allowed = actions(visible_phase(db, run), review_kind=migration_review_kind(run))
    if (
        run.version != body.expected_version
        or action not in allowed
        or (body.retry_uncertain and action not in ("resume", "supplement", "reanalyze"))
    ):
        raise _changed(run)
    if action == "reanalyze" or (action in ("resume", "supplement") and not run.config):
        ledger.require_new_verification_policy(settings)
    return run, None


def _latest(db, pid):
    row = db.execute(
        select(Build.release_id, Build.storage_backend)
        .join(CurrentRelease, CurrentRelease.release_id == Build.release_id)
        .where(
            Build.project_id == pid, CurrentRelease.project_id == pid, Build.stage == "published"
        )
    ).one_or_none()
    if not row:
        raise ledger.invalid()
    return row


def enqueue(db, run, user_id):
    return submit_job_in_session(
        db,
        SubmitJobInput(
            project_id=run.project_id,
            kind="synthesis",
            dedupe_key=f"{run.run_id}:{run.version}",
            input_version=str(run.version),
            payload=dict(run_id=run.run_id, version=run.version),
        ),
        user_id=user_id,
    )


def _transition(db, run, user_id, action, *, retry_uncertain=False):
    if action in ("resume", "supplement"):
        from .synthesis_records import reconcile

        reconcile(db, run, ack=retry_uncertain)
        if not budget_available(db, run):
            raise _exhausted()
        run.continuation_count = 0
    if run.phase == "queued":
        from .synthesis_worker import active_batch_job, cancel

        if action == "pause" and (jid := active_batch_job(db, run)):
            return SynthesisControlResult(
                synthesis_run_id=run.run_id,
                version=run.version,
                phase="pausing",
                job_id=jid,
                previous_id=run.previous_id,
            )
        cancel(db, run)
    run.version += 1
    run.updated_at = _utc_now()
    job_id = None
    clear_run_blocker(run)
    if action == "keep":
        run.phase = "kept"
    elif action in ("pause", "cancel"):
        run.phase = "paused" if action == "pause" else "cancelled"
    else:
        if action == "supplement":
            reopen_evidence(db, run, user_id)
        run.phase = "queued"
        job_id = enqueue(db, run, user_id).job_id
    return SynthesisControlResult(
        synthesis_run_id=run.run_id,
        version=run.version,
        phase=run.phase,
        job_id=job_id,
        previous_id=run.previous_id,
    )


def control(engine, settings, *, project_id, run_id, user_id, action, body):
    from .synthesis_records import Operation

    factory = create_session_factory(engine)
    args = (settings, project_id, run_id, user_id, action, body)
    # Keep snapshot/index I/O out of the transaction that locks the project for dispatch.
    if action in ("resume", "supplement", "reanalyze"):
        with factory.begin() as db:
            original, replay = _check(db, *args)
            if replay:
                return replay
            if action == "reanalyze":
                release, backend = _latest(db, project_id)
                head = db.get(Project, project_id).git_head or "empty_tree"
            else:
                first = db.scalar(
                    select(ledger.Evidence)
                    .filter_by(run_id=run_id, status="PENDING")
                    .order_by(ledger.Evidence.fingerprint)
                    .limit(1)
                )
        if action == "reanalyze":
            frozen = freeze_sources(
                engine,
                settings,
                user_id=user_id,
                project_id=project_id,
                release_id=release,
                backend=backend,
            )
            if original.source == "migration" and frozen["base_c_commit"] != head:
                frozen["published_c_commit"] = frozen["base_c_commit"]
                frozen["base_c_commit"] = head
            gathered = ledger.gather(
                engine, settings, user_id=user_id, frozen=frozen, target=original.target
            )
        elif first:
            from .evidence_identity import evidence_fingerprint

            source = read_one_source(
                engine,
                settings,
                user_id=user_id,
                frozen=original.frozen,
                target=original.target,
                mention_ids={m["mention_id"] for m in first.mentions},
            )
            if not source or evidence_fingerprint(source[1], source[2]) != first.fingerprint:
                raise ledger.invalid()
    preloaded = None
    if action in ("resume", "supplement", "reanalyze") and engine.dialect.name == "sqlite":
        from semantica_agent.modules.documents.snapshots import capture_preloaded_evidence

        from .synthesis_records import preload_registered_call

        with factory() as pre_db:
            preload_registered_call(pre_db, run=original)
            preloaded = capture_preloaded_evidence(pre_db)
    with factory.begin() as db:
        if db.get_bind().dialect.name == "sqlite":
            from semantica_agent.modules.documents.snapshots import bind_preloaded_evidence

            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            bind_preloaded_evidence(db, preloaded)
        run, replay = _check(db, *args)
        if replay:
            return replay
        metadata = {}
        if migration_review_kind(run):
            metadata["manual_review"] = True
            if isinstance(body, MigrationDecision):
                metadata["review"] = MigrationReviewRecord(
                    decision=body.decision,
                    reason=body.reason,
                    user_id=user_id,
                    version=run.version + 1,
                    created_at=_utc_now(),
                    blocker=run.blocker,
                ).model_dump(mode="json")
        if action == "reanalyze":
            from .synthesis_records import reconcile
            from .synthesis_tasks import register_reanalysis

            reauthorize(db, user_id=user_id, settings=settings, frozen=frozen)
            reconcile(db, run, ack=body.retry_uncertain)
            pinned = ledger.pin_stage2_policy(db, settings)
            previous = run
            previous.version += 1
            previous.updated_at = _utc_now()
            run = ledger.record_discovery(
                db,
                settings,
                gathered,
                user_id=user_id,
                task_id=uuid4().hex,
                frozen=frozen,
                target=previous.target,
                source=previous.source,
                pinned=pinned,
            )
            run.previous_id = previous.run_id
            run.proposal_id = previous.proposal_id
            run.revision = previous.revision
            register_reanalysis(db, run)
            if previous.source == "migration" and previous.phase in ("blocked", "failed"):
                previous.phase = "superseded"
        result = _transition(db, run, user_id, action, retry_uncertain=body.retry_uncertain)
        if action in ("cancel", "keep"):
            from .synthesis_worker import on_terminal

            on_terminal(db, run, settings, user_id, inline_worker=False)
        db.add(
            Operation(
                id=uuid4().hex,
                run_id=run_id,
                user_id=user_id,
                action=action,
                key=body.idempotency_key,
                expected_version=body.expected_version,
                retry_uncertain=body.retry_uncertain,
                result=result.model_dump() | metadata,
            )
        )
        return result
