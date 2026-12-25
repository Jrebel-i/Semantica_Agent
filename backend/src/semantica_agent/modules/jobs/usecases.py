"""Background job submission, conditional lease claim/renewal, recovery, and queries."""

import json
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from math import ceil
from threading import Event, Thread
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import ColumnElement, Engine, and_, func, or_, select, true, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from semantica_agent.config import Settings, synthesis_lease_seconds, zone_a_active_horizon_seconds
from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents.migrator import DualModelMigrationClient
from semantica_agent.modules.jobs.models import BackgroundJob, JobBusinessEffect

JobState = Literal[
    "pending_dispatch",
    "queued",
    "running",
    "succeeded",
    "failed",
    "needs_reconcile",
]
DispatchMode = Literal["deferred_outbox", "inline_smoke", "broker"]

ACTIVE_STATES = ("pending_dispatch", "queued", "running", "needs_reconcile")


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _safe_json_loads(raw: str | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {"value": parsed}
    except json.JSONDecodeError:
        return None


class SubmitJobInput(BaseModel):
    """Input payload for submitting a persistent background job."""

    project_id: str = Field(
        default="platform",
        pattern=r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}$",
    )
    kind: str = Field(min_length=2, max_length=64, pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{1,63}$")
    dedupe_key: str = Field(min_length=1, max_length=128)
    input_version: str = Field(default="v1", min_length=1, max_length=64)
    idempotent: bool = True
    max_attempts: int = Field(default=3, ge=1, le=10)
    payload: dict[str, Any] = Field(default_factory=dict)
    dispatch_mode: DispatchMode = "deferred_outbox"

    @field_validator("dedupe_key", "input_version", mode="before")
    @classmethod
    def _strip_required(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class JobItem(BaseModel):
    """Serialized summary of a background job."""

    job_id: str
    project_id: str
    kind: str
    dedupe_key: str
    state: JobState
    attempt: int
    max_attempts: int
    idempotent: bool
    user_id: str
    input_version: str
    lease_until_utc: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    business_effect_count: int = 0
    dispatched_at_utc: str | None = None
    created_at_utc: str
    updated_at_utc: str


class JobDetailItem(JobItem):
    """Full job detail including parsed payload and execution result."""

    payload: dict[str, Any]
    result: dict[str, Any] | None = None


class RecoverySummary(BaseModel):
    """Summary returned by scan_and_recover_jobs."""

    dispatched_pending: int
    requeued_expired: int
    marked_needs_reconcile: int
    marked_failed: int
    executed_inline: int = 0
    recovered_job_ids: list[str]
    reconcile_job_ids: list[str]


class RecoverJobsInput(BaseModel):
    """Optional controls for manual recovery invocation."""

    execute_inline: bool = False


@dataclass(frozen=True)
class ClaimedJob:
    """Lease-bound job claim granted to a single worker attempt."""

    job_id: str
    project_id: str
    kind: str
    dedupe_key: str
    user_id: str
    attempt: int
    max_attempts: int
    idempotent: bool
    lease_token: str
    lease_until: datetime
    input_version: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class JobExecutionOutcome:
    """Result produced by a job handler before conditional DB commit."""

    status: Literal["succeeded", "failed", "unknown_external"]
    result: dict[str, Any] | None = None
    effect: dict[str, Any] | None = None
    error_code: str | None = None
    error_message: str | None = None
    retryable: bool = False


JobDispatcher = Callable[[str], bool | None]
BUSINESS_KINDS = {
    "synthesis",
    "evaluation.case",
    "distillation.regenerate",
    "query.execute",
    "feedback.draft",
    "zone_a.migrate",
    "zone_c_commit",
    "s07_build",
}
JobHandler = Callable[[ClaimedJob], JobExecutionOutcome]


def _default_handler(job: ClaimedJob) -> JobExecutionOutcome:
    return JobExecutionOutcome(
        status="succeeded",
        result={
            "handled_kind": job.kind,
            "attempt": job.attempt,
            "input_version": job.input_version,
            "echo": job.payload,
        },
        effect={
            "kind": job.kind,
            "dedupe_key": job.dedupe_key,
            "attempt": job.attempt,
            "input_version": job.input_version,
        },
    )


DEFAULT_HANDLERS: dict[str, JobHandler] = {
    "system.noop": _default_handler,
    "system.health_audit": _default_handler,
}


def _to_job_item(row: BackgroundJob, effect_count: int) -> JobItem:
    return JobItem(
        job_id=row.job_id,
        project_id=row.project_id,
        kind=row.kind,
        dedupe_key=row.dedupe_key,
        state=row.state,  # type: ignore[arg-type]
        attempt=row.attempt,
        max_attempts=row.max_attempts,
        idempotent=row.idempotent,
        user_id=row.user_id,
        input_version=row.input_version,
        lease_until_utc=_format_utc(row.lease_until),
        error_code=row.error_code,
        error_message=row.error_message,
        business_effect_count=effect_count,
        dispatched_at_utc=_format_utc(row.dispatched_at),
        created_at_utc=_format_utc(row.created_at) or "",
        updated_at_utc=_format_utc(row.updated_at) or "",
    )


def submit_job(
    engine: Engine,
    payload: SubmitJobInput,
    *,
    user_id: str = "system",
    now: datetime | None = None,
) -> JobItem:
    """Persist a new background job in pending_dispatch state, enforcing active dedupe."""
    try:
        with create_session_factory(engine).begin() as session:
            return submit_job_in_session(session, payload, user_id=user_id, now=now)
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while submitting background job",
        ) from exc


def submit_job_in_session(
    session: Session,
    payload: SubmitJobInput,
    *,
    user_id: str = "system",
    now: datetime | None = None,
) -> JobItem:
    """Flush the job in the caller's transaction alongside its business record."""
    ts = _utc_now(now)
    record = BackgroundJob(
        job_id=f"job_{uuid4().hex[:12]}",
        project_id=payload.project_id,
        kind=payload.kind,
        dedupe_key=payload.dedupe_key,
        state="pending_dispatch",
        attempt=0,
        max_attempts=payload.max_attempts,
        idempotent=payload.idempotent,
        lease_token=None,
        lease_until=None,
        user_id=user_id,
        input_version=payload.input_version,
        payload_json=json.dumps(payload.payload, ensure_ascii=False),
        result_json=None,
        error_code=None,
        error_message=None,
        dispatched_at=None,
        created_at=ts,
        updated_at=ts,
    )
    conn = session.connection()
    # SQLite legacy mode otherwise releases a first SAVEPOINT as a standalone commit.
    if conn.dialect.name == "sqlite" and not conn.connection.driver_connection.in_transaction:
        conn.exec_driver_sql("BEGIN")
    session.flush()
    try:
        with session.begin_nested():
            session.add(record)
            session.flush()
    except IntegrityError as exc:
        existing_id = session.scalar(
            select(BackgroundJob.job_id).where(
                BackgroundJob.project_id == payload.project_id,
                BackgroundJob.kind == payload.kind,
                BackgroundJob.dedupe_key == payload.dedupe_key,
                BackgroundJob.state.in_(ACTIVE_STATES),
            )
        )
        if not existing_id:
            raise
        raise AppError(
            status_code=409,
            code="JOB_ALREADY_ACTIVE",
            message=f"Active job already exists for dedupe_key '{payload.dedupe_key}'",
            data={"existing_job_id": existing_id},
        ) from exc
    return _to_job_item(record, 0)


def dispatch_pending_job(
    engine: Engine,
    job_id: str,
    dispatcher: JobDispatcher,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> bool:
    """Dispatch only the job_id to broker and conditionally mark pending_dispatch -> queued."""
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        row = session.get(BackgroundJob, job_id)
        if not row or row.state != "pending_dispatch":
            return False
    if row.kind in BUSINESS_KINDS:
        from semantica_agent.modules.jobs.business import ready

        if not ready(engine, row, settings):
            return False

    # Inline workers claim directly from pending; a process crash cannot lose a queued list.
    if dispatcher(job_id) is False:
        return False

    with session_factory() as session:
        session.execute(
            update(BackgroundJob)
            .where(
                BackgroundJob.job_id == job_id,
                BackgroundJob.state == "pending_dispatch",
                BackgroundJob.attempt == row.attempt,
            )
            .values(state="queued", dispatched_at=ts, updated_at=ts)
        )
        session.commit()
        return True


def claim_job(
    engine: Engine,
    job_id: str,
    *,
    lease_seconds: int = 30,
    now: datetime | None = None,
) -> ClaimedJob | None:
    """Atomically claim a queued/pending or expired-lease idempotent job."""
    ts = _utc_now(now)
    lease_until = ts + timedelta(seconds=lease_seconds)
    lease_token = f"lease_{uuid4().hex[:16]}"
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        stmt = (
            update(BackgroundJob)
            .where(
                BackgroundJob.job_id == job_id,
                or_(
                    BackgroundJob.state.in_(("pending_dispatch", "queued")),
                    and_(
                        BackgroundJob.state == "running",
                        BackgroundJob.lease_until <= ts,
                        BackgroundJob.idempotent.is_(True),
                        BackgroundJob.attempt < BackgroundJob.max_attempts,
                    ),
                ),
            )
            .values(
                state="running",
                attempt=BackgroundJob.attempt + 1,
                lease_token=lease_token,
                lease_until=lease_until,
                updated_at=ts,
            )
        )
        res = session.execute(stmt)
        if res.rowcount != 1:
            session.rollback()
            return None
        row = session.scalar(
            select(BackgroundJob).where(
                BackgroundJob.job_id == job_id,
                BackgroundJob.lease_token == lease_token,
            )
        )
        session.commit()
        if row is None:
            return None
        return ClaimedJob(
            job_id=row.job_id,
            project_id=row.project_id,
            kind=row.kind,
            dedupe_key=row.dedupe_key,
            user_id=row.user_id,
            attempt=row.attempt,
            max_attempts=row.max_attempts,
            idempotent=row.idempotent,
            lease_token=lease_token,
            lease_until=lease_until,
            input_version=row.input_version,
            payload=_safe_json_loads(row.payload_json) or {},
        )


def renew_job_lease(
    engine: Engine,
    job_id: str,
    *,
    lease_token: str,
    attempt: int,
    lease_seconds: int = 30,
    now: datetime | None = None,
) -> bool:
    """Extend lease_until only if the caller still owns the current active lease."""
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        if session.get_bind().dialect.name == "sqlite":
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        row = session.get(BackgroundJob, job_id, with_for_update=True, populate_existing=True)
        ts = _utc_now(now)
        if (
            row is None
            or row.state != "running"
            or row.lease_token != lease_token
            or row.attempt != attempt
            or row.lease_until is None
            or _utc_now(row.lease_until) <= ts
        ):
            return False
        prior_until = _utc_now(row.lease_until)
        new_until = ts + timedelta(seconds=lease_seconds)
        res = session.execute(
            update(BackgroundJob)
            .where(
                BackgroundJob.job_id == job_id,
                BackgroundJob.state == "running",
                BackgroundJob.lease_token == lease_token,
                BackgroundJob.attempt == attempt,
                BackgroundJob.lease_until > ts,
            )
            .values(lease_until=new_until, updated_at=ts)
            .execution_options(synchronize_session=False)
        )
        if res.rowcount != 1 or _utc_now(now) >= prior_until:
            session.rollback()
            return False
        session.commit()
        return True


@contextmanager
def job_heartbeat(engine: Engine, job: ClaimedJob, seconds: int):
    stop = Event()

    def renew():
        while not stop.wait(seconds / 3):
            try:
                if not renew_job_lease(
                    engine,
                    job.job_id,
                    lease_token=job.lease_token,
                    attempt=job.attempt,
                    lease_seconds=seconds,
                ):
                    return
            except SQLAlchemyError:
                # The next conditional write still requires a live lease.
                return

    thread = Thread(target=renew, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join()


def complete_job(
    engine: Engine,
    job_id: str,
    *,
    lease_token: str,
    attempt: int,
    result_payload: dict[str, Any],
    effect_payload: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> bool:
    """Atomically finalize job and commit business effect only if lease is still valid."""
    ts = _utc_now(now)
    with create_session_factory(engine).begin() as session:
        return complete_in_session(
            session, job_id, lease_token, attempt, result_payload, ts, effect_payload
        )


def complete_in_session(
    session, job_id, lease_token, attempt, result_payload, ts, effect_payload=None
):
    """Finish inside the transaction holding the authoritative business effect."""
    res = session.execute(
        update(BackgroundJob)
        .where(
            BackgroundJob.job_id == job_id,
            BackgroundJob.state == "running",
            BackgroundJob.lease_token == lease_token,
            BackgroundJob.attempt == attempt,
            BackgroundJob.lease_until > ts,
        )
        .values(
            state="succeeded",
            lease_token=None,
            lease_until=None,
            result_json=json.dumps(result_payload, ensure_ascii=False),
            error_code=None,
            error_message=None,
            updated_at=ts,
        )
    )
    if res.rowcount != 1:
        return False

    if effect_payload is not None:
        row = session.scalar(select(BackgroundJob).where(BackgroundJob.job_id == job_id))
        assert row is not None
        session.add(
            JobBusinessEffect(
                effect_id=f"eff_{uuid4().hex[:12]}",
                job_id=row.job_id,
                project_id=row.project_id,
                kind=row.kind,
                dedupe_key=row.dedupe_key,
                outcome_json=json.dumps(effect_payload, ensure_ascii=False),
                committed_at=ts,
            )
        )
    return True


def fail_job(
    engine: Engine,
    job_id: str,
    *,
    lease_token: str,
    attempt: int,
    error_code: str,
    error_message: str,
    unknown_external_outcome: bool = False,
    retryable: bool = False,
    now: datetime | None = None,
) -> bool:
    """Transition an active job lease to needs_reconcile, pending_dispatch, or failed."""
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        row = session.scalar(
            select(BackgroundJob).where(
                BackgroundJob.job_id == job_id,
                BackgroundJob.state == "running",
                BackgroundJob.lease_token == lease_token,
                BackgroundJob.attempt == attempt,
            )
        )
        if row is None:
            return False

        if unknown_external_outcome:
            next_state = "needs_reconcile"
            final_code = error_code or "EXTERNAL_SUBMIT_UNKNOWN"
        elif retryable and row.idempotent and attempt < row.max_attempts:
            next_state = "pending_dispatch"
            final_code = error_code
        else:
            next_state = "failed"
            final_code = error_code

        res = session.execute(
            update(BackgroundJob)
            .where(
                BackgroundJob.job_id == job_id,
                BackgroundJob.state == "running",
                BackgroundJob.lease_token == lease_token,
                BackgroundJob.attempt == attempt,
            )
            .values(
                state=next_state,
                lease_token=None,
                lease_until=None,
                error_code=final_code,
                error_message=error_message,
                updated_at=ts,
            )
        )
        session.commit()
        return res.rowcount == 1


def run_claimed_job(
    engine: Engine,
    job_id: str,
    *,
    handlers: dict[str, JobHandler] | None = None,
    settings: Settings | None = None,
    migration_client: DualModelMigrationClient | None = None,
    lease_seconds: int = 30,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> str:
    """Claim a job, execute its handler, and record outcome without stale overwrite."""
    from semantica_agent.modules.jobs import business

    registry = {**DEFAULT_HANDLERS, **(handlers or {})}
    factory = create_session_factory(engine)
    with factory() as session:
        row = session.get(BackgroundJob, job_id)
    if not row or row.state not in {"pending_dispatch", "queued", "running"}:
        return "not_claimed"
    if row.kind in BUSINESS_KINDS and row.kind not in registry:
        if not business.ready(engine, row, settings):
            if row.state == "queued":
                with factory.begin() as session:
                    session.execute(
                        update(BackgroundJob)
                        .where(
                            BackgroundJob.job_id == job_id,
                            BackgroundJob.state == "queued",
                            BackgroundJob.attempt == row.attempt,
                        )
                        .values(state="pending_dispatch", dispatched_at=None, updated_at=now_fn())
                    )
            return "not_claimed"
        assert settings is not None
        registry[row.kind] = lambda job: business.execute(engine, settings, job, migration_client)

    if row.kind == "synthesis":
        timeout = settings.zone_a_migration_timeout_seconds if settings else 0
        lease_seconds = max(lease_seconds, synthesis_lease_seconds(timeout))
    if row.kind in ("distillation.regenerate", "query.execute", "feedback.draft"):
        lease_seconds = max(lease_seconds, 120)
    if row.kind == "evaluation.case":
        lease_seconds = max(lease_seconds, 360)
    if row.kind == "zone_a.migrate" and settings is not None:
        horizon = zone_a_active_horizon_seconds(settings.zone_a_migration_timeout_seconds)
        lease_seconds = max(lease_seconds, horizon)
    claimed = claim_job(engine, job_id, lease_seconds=lease_seconds, now=now_fn())
    if claimed is None:
        return "not_claimed"

    handler = registry.get(claimed.kind)
    if handler is None:
        fail_job(
            engine,
            claimed.job_id,
            lease_token=claimed.lease_token,
            attempt=claimed.attempt,
            error_code="UNKNOWN_JOB_KIND",
            error_message=f"No handler registered for job kind '{claimed.kind}'",
            now=now_fn(),
        )
        return "failed"

    if claimed.kind in ("zone_a.migrate", "synthesis"):
        # Generation and verification can each outlive the original claim.
        with job_heartbeat(engine, claimed, lease_seconds):
            outcome = handler(claimed)
    else:
        outcome = handler(claimed)
    finish_now = now_fn()
    if outcome.status == "succeeded":
        committed = complete_job(
            engine,
            claimed.job_id,
            lease_token=claimed.lease_token,
            attempt=claimed.attempt,
            result_payload=outcome.result or {},
            effect_payload=outcome.effect,
            now=finish_now,
        )
        # Git commits and build publications finalize their outbox rows atomically.
        if not committed and claimed.kind in {
            "distillation.regenerate",
            "synthesis",
            "zone_c_commit",
            "s07_build",
            "feedback.draft",
            "evaluation.case",
        }:
            with create_session_factory(engine)() as db:
                detail = db.get(BackgroundJob, claimed.job_id)
                committed = bool(
                    detail and detail.state == "succeeded" and detail.attempt == claimed.attempt
                )
        return "succeeded" if committed else "stale_lease_rejected"

    if outcome.status == "unknown_external":
        fail_job(
            engine,
            claimed.job_id,
            lease_token=claimed.lease_token,
            attempt=claimed.attempt,
            error_code=outcome.error_code or "EXTERNAL_SUBMIT_UNKNOWN",
            error_message=outcome.error_message
            or "External submission outcome is unknown; automatic retry disabled",
            unknown_external_outcome=True,
            now=finish_now,
        )
        return "needs_reconcile"

    if outcome.error_code in (
        "SYNTHESIS_LEASE_LOST",
        "REGENERATION_LEASE_LOST",
        "QUERY_LEASE_LOST",
        "BUILD_LEASE_LOST",
    ):
        return "stale_lease_rejected"
    fail_job(
        engine,
        claimed.job_id,
        lease_token=claimed.lease_token,
        attempt=claimed.attempt,
        error_code=outcome.error_code or "JOB_EXECUTION_FAILED",
        error_message=outcome.error_message or "Background job execution failed",
        retryable=outcome.retryable,
        now=finish_now,
    )
    return "failed"


def scan_and_recover_jobs(
    engine: Engine,
    dispatcher: JobDispatcher,
    *,
    settings: Settings | None = None,
    include_business: bool = True,
    job_filter: ColumnElement[bool] | None = None,
    now: datetime | None = None,
) -> RecoverySummary:
    """Recover pending_dispatch and expired running jobs without re-sending unknown ones."""
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    dispatched_pending = 0
    requeued_expired = 0
    marked_needs_reconcile = 0
    marked_failed = 0
    recovered_ids: list[str] = []
    reconcile_ids: list[str] = []

    allowed = true() if include_business else BackgroundJob.kind.not_in(BUSINESS_KINDS)
    if job_filter is not None:
        allowed = and_(allowed, job_filter)
    with session_factory() as session:
        pending_ids = session.scalars(
            select(BackgroundJob.job_id).where(allowed, BackgroundJob.state == "pending_dispatch")
        ).all()
        expired_rows = session.scalars(
            select(BackgroundJob).where(
                allowed,
                BackgroundJob.state == "running",
                BackgroundJob.lease_until <= ts,
            )
        ).all()

    for job_id in pending_ids:
        if dispatch_pending_job(engine, job_id, dispatcher, now=ts, settings=settings):
            dispatched_pending += 1
            recovered_ids.append(job_id)

    for row in expired_rows:
        if not row.idempotent:
            with session_factory() as session:
                res = session.execute(
                    update(BackgroundJob)
                    .where(
                        BackgroundJob.job_id == row.job_id,
                        BackgroundJob.state == "running",
                        BackgroundJob.attempt == row.attempt,
                        BackgroundJob.lease_until <= ts,
                    )
                    .values(
                        state="needs_reconcile",
                        lease_token=None,
                        lease_until=None,
                        error_code="EXTERNAL_SUBMIT_UNKNOWN",
                        error_message=(
                            "Non-idempotent job lease expired; manual reconciliation required"
                        ),
                        updated_at=ts,
                    )
                )
                session.commit()
                if res.rowcount == 1:
                    marked_needs_reconcile += 1
                    reconcile_ids.append(row.job_id)
            continue

        if row.attempt < row.max_attempts:
            with session_factory() as session:
                res = session.execute(
                    update(BackgroundJob)
                    .where(
                        BackgroundJob.job_id == row.job_id,
                        BackgroundJob.state == "running",
                        BackgroundJob.attempt == row.attempt,
                        BackgroundJob.lease_until <= ts,
                    )
                    .values(
                        state="pending_dispatch",
                        dispatched_at=None,
                        lease_token=None,
                        lease_until=None,
                        updated_at=ts,
                    )
                )
                session.commit()
                if res.rowcount != 1:
                    continue
            if dispatch_pending_job(engine, row.job_id, dispatcher, now=ts, settings=settings):
                requeued_expired += 1
                recovered_ids.append(row.job_id)
            continue

        with session_factory() as session:
            terminal_run = None
            if row.kind == "synthesis":
                from semantica_agent.modules.distillation.synthesis_worker import (
                    exhausted,
                    on_terminal,
                )

                # Run before job, as in the interactive pause and worker paths.
                terminal_run = exhausted(session, row, ts, settings=settings)
            res = session.execute(
                update(BackgroundJob)
                .where(
                    BackgroundJob.job_id == row.job_id,
                    BackgroundJob.state == "running",
                    BackgroundJob.attempt == row.attempt,
                    BackgroundJob.lease_until <= ts,
                )
                .values(
                    state="failed",
                    lease_token=None,
                    lease_until=None,
                    error_code="MAX_ATTEMPTS_EXCEEDED",
                    error_message="Exceeded maximum retry attempts after lease expiration",
                    updated_at=ts,
                )
            )
            if res.rowcount != 1:
                session.rollback()
                continue
            if terminal_run is not None:
                on_terminal(
                    session, terminal_run, settings, terminal_run.user_id, inline_worker=False
                )
            if row.kind == "query.execute":
                from semantica_agent.modules.query.execution import Execution, audit

                execution = session.scalar(
                    select(Execution).where(Execution.job_id == row.job_id).with_for_update()
                )
                if execution and execution.status in ("queued", "submitting", "polling"):
                    execution.status = "unknown" if execution.status == "submitting" else "failed"
                    execution.error_code = (
                        "QUERY_SUBMIT_UNKNOWN"
                        if execution.status == "unknown"
                        else "QUERY_RECOVERY_EXHAUSTED"
                    )
                    execution.updated_at = ts
                    audit(session, execution, "fail", execution.status)
            if row.kind == "feedback.draft":
                from semantica_agent.modules.distillation.feedback import Feedback

                session.execute(
                    update(Feedback)
                    .where(Feedback.job_id == row.job_id, Feedback.status == "open")
                    .values(status="SOURCE_UNAVAILABLE")
                )
            session.commit()
            marked_failed += 1

    return RecoverySummary(
        dispatched_pending=dispatched_pending,
        requeued_expired=requeued_expired,
        marked_needs_reconcile=marked_needs_reconcile,
        marked_failed=marked_failed,
        recovered_job_ids=recovered_ids,
        reconcile_job_ids=reconcile_ids,
    )


def _effect_counts_for_jobs(session_factory: Any, job_ids: list[str]) -> dict[str, int]:
    if not job_ids:
        return {}
    with session_factory() as session:
        rows = session.execute(
            select(JobBusinessEffect.job_id, func.count(JobBusinessEffect.effect_id))
            .where(JobBusinessEffect.job_id.in_(job_ids))
            .group_by(JobBusinessEffect.job_id)
        ).all()
    return {str(job_id): int(cnt) for job_id, cnt in rows}


def list_jobs(
    engine: Engine,
    *,
    project_id: str | None = None,
    state: JobState | None = None,
    kind: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> PaginatedData[JobItem]:
    """List background jobs with server-side pagination and business effect counts."""
    filters = [BackgroundJob.kind.not_in(("query.execute", "evaluation.case", "synthesis"))]
    if project_id:
        filters.append(BackgroundJob.project_id == project_id)
    if state:
        filters.append(BackgroundJob.state == state)
    if kind and kind.strip():
        filters.append(BackgroundJob.kind == kind.strip())

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            count_stmt = select(func.count()).select_from(BackgroundJob)
            if filters:
                count_stmt = count_stmt.where(*filters)
            total = int(session.scalar(count_stmt) or 0)

            rows_stmt = select(BackgroundJob)
            if filters:
                rows_stmt = rows_stmt.where(*filters)
            rows_stmt = (
                rows_stmt.order_by(BackgroundJob.created_at.desc(), BackgroundJob.job_id.desc())
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
            rows = session.scalars(rows_stmt).all()
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while listing background jobs",
        ) from exc

    counts = _effect_counts_for_jobs(session_factory, [row.job_id for row in rows])
    total_pages = ceil(total / page_size) if total > 0 else 0
    return PaginatedData(
        items=[_to_job_item(row, counts.get(row.job_id, 0)) for row in rows],
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
    )


def get_job_detail(
    engine: Engine,
    job_id: str,
    *,
    project_id: str | None = None,
) -> JobDetailItem:
    """Query progress and persisted payload/result for a job_id."""
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            row = session.scalar(select(BackgroundJob).where(BackgroundJob.job_id == job_id))
            if row is None or row.kind in ("query.execute", "evaluation.case", "synthesis"):
                raise AppError(
                    status_code=404,
                    code="NOT_FOUND",
                    message=f"Background job '{job_id}' not found",
                )
            if project_id and row.project_id != project_id:
                raise AppError(
                    status_code=403,
                    code="IAM_PERMISSION_DENIED",
                    message="Job does not belong to the requested project scope",
                )
            effect_count = int(
                session.scalar(
                    select(func.count())
                    .select_from(JobBusinessEffect)
                    .where(JobBusinessEffect.job_id == row.job_id)
                )
                or 0
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while querying background job",
        ) from exc

    base = _to_job_item(row, effect_count)
    return JobDetailItem(
        **base.model_dump(),
        payload=_safe_json_loads(row.payload_json) or {},
        result=_safe_json_loads(row.result_json),
    )
