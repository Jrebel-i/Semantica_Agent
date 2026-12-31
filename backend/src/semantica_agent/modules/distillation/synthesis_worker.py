"""Fence S16 checkpoints and completion with S01 worker leases."""

import logging
import traceback
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

from sqlalchemy import select, update
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import synthesis_lease_seconds
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import (
    ClaimedJob,
    JobExecutionOutcome,
    _safe_json_loads,
    complete_in_session,
)

from . import semantic_pipeline
from .evidence_ledger import Run
from .synthesis_locks import lock_run
from .synthesis_review import set_run_blocker

logger = logging.getLogger(__name__)

_BARRIER_FAILURE = ("SYNTHESIS_BARRIER_FAILED", "聚合出稿失败，请核对后重试")
KIND = "synthesis"
LEASE_LOST = "SYNTHESIS_LEASE_LOST"


def _lost():
    return AppError.conflict(LEASE_LOST, "执行已变更或任务租约已失效")


def _bound(row, payload, run):
    return bool(
        run
        and row.kind == KIND
        and row.idempotent
        and row.user_id
        and row.project_id == run.project_id == run.frozen.get("project_id")
        and run.phase == "queued"
        and type(payload.get("version")) is int
        and payload == dict(run_id=run.run_id, version=run.version)
        and row.input_version == str(run.version)
        and row.dedupe_key == f"{run.run_id}:{run.version}"
    )


def _barrier_key(task_id):
    return "barrier:" + sha256(task_id.encode()).hexdigest()


def _barrier_bound(row, payload, run):
    return bool(
        run
        and row.kind == KIND
        and row.idempotent
        and row.user_id == run.user_id
        and row.project_id == run.project_id == run.frozen.get("project_id")
        and run.source == "migration"
        and run.frozen.get("project_type") == "warehouse"
        and payload == dict(run_id=run.run_id, barrier_task_id=run.task_id)
        and row.dedupe_key in (_barrier_key(run.task_id), f"barrier:{run.run_id}")
    )


def ready(db, row, payload):
    rid = payload.get("run_id")
    if not isinstance(rid, str):
        return False
    run = db.get(Run, rid)
    return _bound(row, payload, run) or _barrier_bound(row, payload, run)


def trigger_task_barrier(db, *, project_id, task_id, user_id, settings, inline_worker=False):
    """Queue once in the terminal transition's project-locked transaction."""
    from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session

    from .synthesis_draft import eligible_runs

    eligible = eligible_runs(db, project_id, task_id)
    if not eligible or eligible[0].frozen.get("project_type") != "warehouse":
        return None
    anchor = eligible[0]
    try:
        return submit_job_in_session(
            db,
            SubmitJobInput(
                project_id=project_id,
                kind=KIND,
                dedupe_key=_barrier_key(task_id),
                payload=dict(run_id=anchor.run_id, barrier_task_id=task_id),
            ),
            user_id=anchor.user_id,
        ).job_id
    except AppError as exc:
        if exc.code != "JOB_ALREADY_ACTIVE":
            raise
        return exc.data["existing_job_id"]


def on_terminal(db, run, settings, user_id, *, inline_worker=True):
    from .synthesis_draft import _TERMINAL_PHASES, materialize

    if run.phase not in _TERMINAL_PHASES:
        return
    if (
        run.source != "migration"
        or run.proposal_id
        or run.frozen.get("project_type") != "warehouse"
    ):
        if inline_worker and run.phase == "merged":
            materialize(db, run, settings=settings, user_id=user_id)
        return
    trigger_task_barrier(
        db,
        project_id=run.project_id,
        task_id=run.task_id,
        user_id=user_id,
        settings=settings,
        inline_worker=False,
    )


def _execute_barrier(engine, settings, job):
    from semantica_agent.modules.documents.snapshots import (
        bind_preloaded_evidence,
        capture_preloaded_evidence,
    )
    from semantica_agent.modules.warehouse.publication import lock_project

    from .synthesis_draft import eligible_runs, materialize

    factory = create_session_factory(engine)
    rid = job.payload["run_id"]
    with factory() as pre:
        if not _barrier_bound(job, job.payload, pre.get(Run, rid)):
            raise _lost()
        lock_run(pre, rid, pid=job.project_id, completing=True, preload_only=True)
        evidence = capture_preloaded_evidence(pre)
    with factory.begin() as db:
        bind_preloaded_evidence(db, evidence)
        lock_project(db, job.project_id)
        anchor = lock_run(db, rid, pid=job.project_id, completing=True, preflight=False)
        if not _barrier_bound(job, job.payload, anchor):
            raise _lost()
        runs = eligible_runs(db, job.project_id, anchor.task_id)
        live = runs[0] if runs else None
        if live and live is not anchor:
            live = lock_run(db, live.run_id, pid=job.project_id, completing=True, preflight=False)
        require_active_lease(db, job, anchor, barrier=True)
        if live:
            materialize(db, live, settings=settings, user_id=live.user_id)
        if not complete_in_session(
            db, job.job_id, job.lease_token, job.attempt, job.payload, _utc_now()
        ):
            raise _lost()
    return JobExecutionOutcome(status="succeeded", result=job.payload)


def require_active_lease(db, job, run, *, barrier=False):
    bound = _barrier_bound if barrier else _bound
    row = db.get(BackgroundJob, job.job_id, with_for_update=True, populate_existing=True)
    now = _utc_now()
    if (
        not row
        or not bound(row, _safe_json_loads(row.payload_json) or {}, run)
        or row.user_id != job.user_id
        or row.state != "running"
        or row.attempt != job.attempt
        or row.lease_token != job.lease_token
        or row.lease_until is None
        or _as_utc(row.lease_until) <= now
    ):
        raise _lost()
    return row, now


def _guard_identity(db, job):
    return (
        db.get_transaction(),
        job.job_id,
        job.attempt,
        job.lease_token,
        job.payload["run_id"],
        job.payload["version"],
    )


def _lease_seconds(settings=None) -> int:
    return synthesis_lease_seconds(settings.zone_a_migration_timeout_seconds if settings else 0)


def guard(db, job: ClaimedJob, run: Run, *, lease_seconds: int = 120) -> None:
    """Always lock run before job. A detached caller's run is not a lease."""
    if not _bound(job, job.payload, run):
        raise _lost()
    stmt = select(Run.run_id).where(
        Run.run_id == run.run_id,
        Run.project_id == job.project_id,
        Run.phase == "queued",
        Run.version == job.payload["version"],
    )
    if db.info.get("synthesis_locked") != (db.get_transaction(), run.run_id):
        stmt = stmt.with_for_update()
    live = db.scalar(stmt)
    if live is None:
        raise _lost()
    row, now = require_active_lease(db, job, run)
    prior_until = _as_utc(row.lease_until)
    new_until = max(prior_until, now + timedelta(seconds=max(120, lease_seconds)))
    renewed = db.execute(
        update(BackgroundJob)
        .where(
            BackgroundJob.job_id == job.job_id,
            BackgroundJob.state == "running",
            BackgroundJob.lease_token == job.lease_token,
            BackgroundJob.attempt == job.attempt,
            BackgroundJob.lease_until > now,
        )
        .values(
            lease_until=new_until,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    )
    if renewed.rowcount != 1 or _utc_now() >= prior_until:
        raise _lost()
    db.expire(row)
    db.info["synthesis_guard"] = _guard_identity(db, job)
    db.info["synthesis_lease_until"] = (db.get_transaction(), job.job_id, new_until)


def check_guard_lease(db, job: ClaimedJob) -> None:
    entry = db.info.get("synthesis_lease_until")
    if (
        not entry
        or entry[0] is not db.get_transaction()
        or entry[1] != job.job_id
        or _utc_now() >= entry[2]
    ):
        raise _lost()


def finish(db, job: ClaimedJob, run: Run, *, continued: bool = False) -> None:
    """Commit the job together with the business outcome, after guard."""
    if (
        run.run_id != job.payload.get("run_id")
        or run.project_id != job.project_id
        or run.phase not in (("queued",) if continued else ("merged", "blocked", "paused"))
        or db.info.get("synthesis_guard") != _guard_identity(db, job)
        or run.version <= job.payload["version"]
    ):
        raise _lost()
    db.flush()
    if not complete_in_session(
        db,
        job.job_id,
        job.lease_token,
        job.attempt,
        {
            "run_id": run.run_id,
            "phase": run.phase,
            "version": run.version,
            **({"continued": True} if continued else {}),
        },
        _utc_now(),
    ):
        raise _lost()
    check_guard_lease(db, job)


def cancel(db, run: Run) -> None:
    """The caller holds the run lock and advances its version in this transaction."""
    db.execute(
        update(BackgroundJob)
        .where(
            BackgroundJob.project_id == run.project_id,
            BackgroundJob.kind == KIND,
            BackgroundJob.dedupe_key == f"{run.run_id}:{run.version}",
            BackgroundJob.state.in_(("pending_dispatch", "queued", "running")),
        )
        .values(
            state="failed",
            lease_token=None,
            lease_until=None,
            error_code="SYNTHESIS_CANCELLED",
            error_message="执行已停止",
            updated_at=_utc_now(),
        )
    )


def _block(run, code, reason, now):
    kind = {
        "SYNTHESIS_UNAVAILABLE": "stale",
        "TOPIC_REBIND_REQUIRED": "stale",
        "MODEL_WINDOW_UNKNOWN": "budget",
    }.get(code, "technical")
    set_run_blocker(run, kind=kind, code=code, message=reason)
    run.version += 1
    run.updated_at = now


def exhausted(db, row, now, settings=None):
    """The scanner commits this change only if the same failed generation still owns the job."""
    payload = _safe_json_loads(row.payload_json) or {}
    rid = payload.get("run_id")
    if isinstance(rid, str):
        run = lock_run(db, rid, pid=row.project_id, preflight=False)
        if _barrier_bound(row, payload, run):
            return None
        if _bound(row, payload, run):
            _block(run, "MAX_ATTEMPTS_EXCEEDED", "任务重试次数已用尽，请核对检查点后续扫", now)
            return run


def _failed(db, job, code, message, settings=None):
    run = lock_run(db, job.payload["run_id"], pid=job.project_id, preflight=False)
    if _barrier_bound(job, job.payload, run):
        row, now = require_active_lease(db, job, run, barrier=True)
        row.state = "failed" if row.attempt >= row.max_attempts else "pending_dispatch"
        row.lease_token = row.lease_until = row.dispatched_at = None
        row.error_code, row.error_message, row.updated_at = code, message, now
        return JobExecutionOutcome(status="failed", error_code=code, error_message=message)
    guard(db, job, run, lease_seconds=_lease_seconds(settings))
    now = _utc_now()
    row = db.get(BackgroundJob, job.job_id)
    _block(run, code, message, now)
    on_terminal(db, run, settings, run.user_id)
    row.state = "failed"
    row.lease_token = row.lease_until = None
    row.error_code = code
    row.error_message = message
    row.updated_at = now
    return JobExecutionOutcome(status="failed", error_code=code, error_message=message)


_FORMAT_ERROR = "候选文件未通过格式校验，请核对后重新分析"
_SAFE_ERRORS = {
    "SYNTHESIS_USAGE_UNCERTAIN": "有请求结果未确认，请先核对网关用量，重试可能重复计费",
    "SEMANTIC_SCHEMA_VIOLATION": "候选语义模型未通过结构校验，请核对规则、公式与资产归属",
    "SEMANTIC_INVALID_YAML": "候选文件格式无效，请核对后重新分析",
    "SEMANTIC_INVALID_MARKDOWN": "候选专题格式无效，请核对正文及段落绑定",
    "SEMANTIC_INVALID_PATH": _FORMAT_ERROR,
    "SEMANTIC_INVALID_OPERATION": _FORMAT_ERROR,
    "SEMANTIC_DUPLICATE_KEY": _FORMAT_ERROR,
    "SEMANTIC_MULTI_DOC_NOT_ALLOWED": _FORMAT_ERROR,
    "TOPIC_REBIND_REQUIRED": "专题段落或来源已变化，请重新绑定证据",
    "SYNTHESIS_UNRESOLVED": "来源、规则或候选归属尚未核实",
    "MODEL_POLICY_INVALID": "平台模型核验策略不可用，请核对后台模型配置",
    "MODEL_WINDOW_UNKNOWN": "后台模型缺少可用预算，请核对部署配置",
}


def _classify_app_error(exc: AppError) -> tuple[str, str]:
    if exc.code == LEASE_LOST:
        raise exc
    if exc.code in _SAFE_ERRORS:
        return exc.code, _SAFE_ERRORS[exc.code]
    if exc.status_code in (401, 403) or exc.code in (
        "A_EVIDENCE_STALE",
        "FROZEN_SOURCE_UNAVAILABLE",
        "BASE_COMMIT_STALE",
        "MAPPING_VERSION_STALE",
    ):
        return "SYNTHESIS_UNAVAILABLE", "当前权限或冻结版本不可用，请核对后重试"
    if exc.status_code == 422:
        return "SYNTHESIS_VALIDATION_FAILED", "候选内容校验失败，请核对后重新分析"
    return "SYNTHESIS_FAILED", "分析未完成，请核对已保存的进度后重试"


def _run(engine, settings, job, factory):
    rid = job.payload["run_id"]
    with factory.begin() as db:
        run = lock_run(db, rid, pid=job.project_id, preflight=False)
        guard(db, job, run, lease_seconds=_lease_seconds(settings))
    try:
        run = semantic_pipeline.analyze(engine, settings, rid, job=job)
    except Paused:
        return JobExecutionOutcome(status="succeeded", result={"phase": "paused"})
    except TimeoutError:
        code, reason = "SYNTHESIS_TIMEOUT", "任务超时，请核对已保存的进度和用量"
    except AppError as exc:
        code, reason = _classify_app_error(exc)
    except Exception:
        code, reason = "SYNTHESIS_FAILED", "分析未完成，请核对已保存的进度后重试"
    else:
        if run.phase == "queued":
            return JobExecutionOutcome(
                status="succeeded", result={"phase": "queued", "continued": True}
            )
        return JobExecutionOutcome(status="succeeded", result={"phase": run.phase})
    with factory.begin() as db:
        return _failed(db, job, code, reason, settings=settings)


def execute(engine, settings, job: ClaimedJob) -> JobExecutionOutcome:
    try:
        if "barrier_task_id" in job.payload:
            try:
                return _execute_barrier(engine, settings, job)
            except AppError as exc:
                code, reason = _classify_app_error(exc)
                logger.warning(
                    "synthesis barrier failed job_id=%s project_id=%s task_id=%s "
                    "error_code=%s source_code=%s",
                    job.job_id,
                    job.project_id,
                    job.payload.get("barrier_task_id"),
                    code,
                    exc.code,
                )
            except Exception as exc:
                tb = traceback.extract_tb(exc.__traceback__)
                frame = (
                    f"{Path(tb[-1].filename).name}:{tb[-1].lineno}:{tb[-1].name}"
                    if tb
                    else "unknown"
                )
                logger.error(
                    "synthesis barrier failed job_id=%s project_id=%s task_id=%s "
                    "error_code=%s exc_type=%s location=%s",
                    job.job_id,
                    job.project_id,
                    job.payload.get("barrier_task_id"),
                    _BARRIER_FAILURE[0],
                    type(exc).__name__,
                    frame,
                )
                code, reason = _BARRIER_FAILURE
            with create_session_factory(engine).begin() as db:
                return _failed(db, job, code, reason, settings)
        return _run(engine, settings, job, create_session_factory(engine))
    except (AppError, SQLAlchemyError):
        return JobExecutionOutcome(status="failed", error_code=LEASE_LOST)


class Paused(Exception):
    """The active batch and pause have been committed together."""


def active_batch_job(db, run):
    """Defer while the live worker owes a request checkpoint or a budget failure outcome."""
    from .synthesis_records import BatchRecord, budget_failure_kind

    job = db.scalar(
        select(BackgroundJob)
        .filter_by(
            project_id=run.project_id,
            kind=KIND,
            dedupe_key=f"{run.run_id}:{run.version}",
            state="running",
        )
        .with_for_update()
    )
    if not job or not job.lease_until or _as_utc(job.lease_until) <= _utc_now():
        return None
    attempts = db.scalars(select(BatchRecord.attempts).filter_by(run_id=run.run_id, state="sent"))
    for entries in attempts:
        current = entries[-1]
        if (current["job"], current["generation"], current["version"]) == (
            job.job_id,
            job.attempt,
            run.version,
        ):
            return job.job_id
    if budget_failure_kind(db, run) is not None:
        return job.job_id
    return None


def pause_requested(db, run):
    from .synthesis_records import Operation

    return (
        db.scalar(
            select(Operation.id)
            .filter_by(run_id=run.run_id, action="pause", expected_version=run.version)
            .limit(1)
        )
        is not None
    )


def check_next_batch(db, job, run):
    if job and pause_requested(db, run):
        from .synthesis_records import uncertain

        raise uncertain()


def pause_at_checkpoint(db, job, run):
    """The same transaction publishes the verified checkpoint and stops this lease."""
    from .synthesis_records import budget_failure_kind, has_sent_batches

    if not job or not pause_requested(db, run):
        return False
    db.flush()
    if has_sent_batches(db, run.run_id) or budget_failure_kind(db, run) is not None:
        return False
    guard(db, job, run)
    run.phase = "paused"
    run.version += 1
    run.updated_at = _utc_now()
    finish(db, job, run)
    return True
