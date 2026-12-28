"""Background job submission, conditional lease claim/renewal, recovery, and queries."""

import json
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from itertools import batched, groupby
from threading import Event, Thread
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import (
    ARRAY,
    ColumnElement,
    DateTime,
    Engine,
    Integer,
    String,
    and_,
    bindparam,
    case,
    func,
    or_,
    select,
    text,
    true,
    tuple_,
    update,
)
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, defer

from semantica_agent.config import Settings, synthesis_lease_seconds, zone_a_active_horizon_seconds
from semantica_agent.core.envelope import PaginatedData, as_utc, format_utc, project_row
from semantica_agent.core.envelope import utc_now as _utc_now
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import (
    begin_read_snapshot,
    begin_sqlite_write,
    create_session_factory,
    database_session,
)
from semantica_agent.modules.documents.migrator import DualModelMigrationClient
from semantica_agent.modules.jobs.dispatch import register
from semantica_agent.modules.jobs.models import BackgroundJob, JobBusinessEffect

JobState = Literal[
    "pending_dispatch",
    "queued",
    "running",
    "succeeded",
    "failed",
    "needs_reconcile",
]
LeaseTime = datetime | Callable[[], datetime] | None
DispatchMode = Literal["deferred_outbox", "inline_smoke", "broker"]

ACTIVE_STATES = ("pending_dispatch", "queued", "running", "needs_reconcile")


def _format_utc(dt: datetime | None) -> str | None:
    return None if dt is None else format_utc(dt)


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
    heartbeat_failed: Event = field(default_factory=Event, compare=False, repr=False)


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
    "evolution.auto_alignment",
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
    return project_row(
        JobItem,
        row,
        lease_until_utc=_format_utc(row.lease_until),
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
    with (
        database_session(
            engine, "Database dependency unavailable while submitting background job"
        ) as session,
        session.begin(),
    ):
        return submit_job_in_session(session, payload, user_id=user_id, now=now)


def submit_job_in_session(
    session: Session,
    payload: SubmitJobInput,
    *,
    user_id: str = "system",
    now: datetime | None = None,
) -> JobItem:
    """Flush the job in the caller's transaction alongside its business record."""
    return submit_jobs_in_session(session, [payload], user_id=user_id, now=now)[0]


def submit_jobs_in_session(
    session: Session,
    payloads: list[SubmitJobInput],
    *,
    user_id: str = "system",
    now: datetime | None = None,
) -> list[JobItem]:
    """Stage one atomic outbox batch and return jobs in input order."""
    records = {}
    for payload in payloads:
        key = (payload.project_id, payload.kind, payload.dedupe_key)
        if key in records:
            raise AppError.conflict("JOB_ALREADY_ACTIVE", "Duplicate job in batch")
        ts = _utc_now(now)
        records[key] = BackgroundJob(
            job_id=f"job_{uuid4().hex[:12]}",
            project_id=payload.project_id,
            kind=payload.kind,
            dedupe_key=payload.dedupe_key,
            state="pending_dispatch",
            max_attempts=payload.max_attempts,
            idempotent=payload.idempotent,
            user_id=user_id,
            input_version=payload.input_version,
            payload_json=json.dumps(payload.payload, ensure_ascii=False),
            created_at=ts,
            updated_at=ts,
        )
    if not records:
        return []
    session.flush()
    try:
        with session.begin_nested():
            # Competing batches acquire unique keys in the same order.
            session.add_all(records[key] for key in sorted(records))
            session.flush()
    except IntegrityError as exc:
        job = BackgroundJob
        active = session.execute(
            select(job.job_id, job.dedupe_key)
            .where(
                tuple_(job.project_id, job.kind, job.dedupe_key).in_(records),
                job.state.in_(ACTIVE_STATES),
            )
            .limit(1)
        ).first()
        if not active:
            raise
        raise AppError.conflict(
            "JOB_ALREADY_ACTIVE",
            f"Active job already exists for dedupe_key '{active.dedupe_key}'",
            data={"existing_job_id": active.job_id},
        ) from exc
    for record in records.values():
        # /system/jobs owns its explicit deferred, inline and broker modes.
        if record.kind in BUSINESS_KINDS:
            register(session, record.job_id, record.project_id, record.kind)
    return [_to_job_item(record, 0) for record in records.values()]


def dispatch_pending_job(
    engine: Engine,
    job_id: str,
    dispatcher: JobDispatcher,
    *,
    settings: Settings | None = None,
    now: datetime | None = None,
) -> bool:
    """Reserve a pending job before sending its ID to the broker."""
    with create_session_factory(engine)() as session:
        row = session.get(BackgroundJob, job_id)
        if not row or row.state != "pending_dispatch":
            return False
    return _dispatch_pending(engine, row, dispatcher, settings, now)


def _dispatch_pending(
    engine: Engine,
    row: BackgroundJob,
    dispatcher: JobDispatcher,
    settings: Settings | None,
    now: datetime | None,
    *,
    defer_verify: list[tuple[str, int, datetime]] | None = None,
) -> bool:
    if row.kind in BUSINESS_KINDS:
        from semantica_agent.modules.jobs.business import ready

        if not ready(engine, row, settings):
            return False

    dispatch_token = f"disp_{uuid4().hex[:16]}"
    factory = create_session_factory(engine)
    attempt = update(BackgroundJob).filter_by(job_id=row.job_id, attempt=row.attempt)
    with factory.begin() as session:
        if engine.dialect.name == "postgresql":
            # Acquire the PostgreSQL row lock before sampling time so lock wait never
            # consumes the queued delivery timeout window (and without emitting a SELECT).
            locked = session.execute(
                attempt.filter_by(state="pending_dispatch").values(lease_token=dispatch_token)
            )
            if locked.rowcount != 1:
                return False
            ts = _utc_now(now)
            reserve = attempt.filter_by(
                state="pending_dispatch", lease_token=dispatch_token
            ).values(
                state="queued",
                dispatched_at=ts,
                lease_until=None,
                updated_at=ts,
            )
            if session.execute(reserve).rowcount != 1:
                return False
        else:
            begin_sqlite_write(session)
            ts = _utc_now(now)
            reserve = attempt.filter_by(state="pending_dispatch").values(
                state="queued",
                dispatched_at=ts,
                lease_token=dispatch_token,
                lease_until=None,
                updated_at=ts,
            )
            if session.execute(reserve).rowcount != 1:
                return False

    # Commit before I/O. A crash here is recovered by the queued timeout. A late
    # refusal must never undo a worker claim or a subsequent delivery, and a slow
    # delivery whose reservation was already reclaimed must not claim success.
    accepted = False
    rollback_token = "redeliver" if row.kind not in BUSINESS_KINDS else None
    try:
        accepted = dispatcher(row.job_id) is not False
    finally:
        if not accepted:
            with factory.begin() as session:
                session.execute(
                    attempt.filter_by(
                        state="queued", dispatched_at=ts, lease_token=dispatch_token
                    ).values(
                        state="pending_dispatch",
                        dispatched_at=None,
                        lease_token=rollback_token,
                        lease_until=None,
                        updated_at=_utc_now(now),
                    )
                )
    if not accepted:
        return False
    with factory.begin() as session:
        clear = session.execute(
            attempt.filter_by(state="queued", dispatched_at=ts, lease_token=dispatch_token).values(
                lease_token=None, lease_until=None
            )
        )
        if clear.rowcount == 1:
            return True
        if defer_verify is not None:
            defer_verify.append((row.job_id, row.attempt, ts))
            return False
        current = session.get(BackgroundJob, row.job_id)
        return bool(
            current is not None
            and current.attempt > row.attempt
            and current.dispatched_at is not None
            and as_utc(current.dispatched_at) == ts
        )


def _verify_claimed_dispatches(
    session_factory, unconfirmed: list[tuple[str, int, datetime]]
) -> list[str]:
    """Batch-verify dispatches whose marker was already replaced by a fast worker claim."""
    if not unconfirmed:
        return []
    wanted = {
        jid: (expected_attempt, reserved_ts) for jid, expected_attempt, reserved_ts in unconfirmed
    }
    with session_factory() as session:
        rows = session.execute(
            select(BackgroundJob.job_id, BackgroundJob.attempt, BackgroundJob.dispatched_at).where(
                BackgroundJob.job_id.in_(list(wanted))
            )
        ).all()
    by_id = {jid: (att, d_at) for jid, att, d_at in rows}
    confirmed: list[str] = []
    for jid, expected_attempt, reserved_ts in unconfirmed:
        found = by_id.get(jid)
        if (
            found is not None
            and found[0] > expected_attempt
            and found[1] is not None
            and as_utc(found[1]) == reserved_ts
        ):
            confirmed.append(jid)
    return confirmed


def claim_job(
    engine: Engine,
    job_id: str,
    *,
    lease_seconds: int = 30,
    now: LeaseTime = None,
) -> ClaimedJob | None:
    """Atomically claim a queued/pending or expired-lease idempotent job."""
    lease_token = f"lease_{uuid4().hex[:16]}"
    with create_session_factory(engine).begin() as session:
        _, ts = lock_job(session, job_id, now)
        lease_until = ts + timedelta(seconds=lease_seconds)
        stmt = (
            update(BackgroundJob)
            .where(
                BackgroundJob.job_id == job_id,
                or_(
                    and_(
                        BackgroundJob.state.in_(("pending_dispatch", "queued")),
                        BackgroundJob.attempt < BackgroundJob.max_attempts,
                    ),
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
        if engine.dialect.update_returning:
            row = session.scalar(stmt.returning(BackgroundJob))
        elif session.execute(stmt).rowcount == 1:
            # Older SQLite releases lack UPDATE ... RETURNING.
            row = session.get(BackgroundJob, job_id)
        else:
            return None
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


def lock_job(session: Session, job_id: str, now: LeaseTime = None):
    """Acquire the writer lock before sampling time. A lock wait may outlive the lease."""
    begin_sqlite_write(session)
    deadline = session.scalar(
        select(BackgroundJob.lease_until).where(BackgroundJob.job_id == job_id).with_for_update()
    )
    return deadline, _utc_now(now() if callable(now) else now)


def live_attempt(job_id: str, lease_token: str, attempt: int, ts: datetime):
    """A worker may only modify its own running attempt before the lease deadline."""
    return and_(
        BackgroundJob.job_id == job_id,
        BackgroundJob.state == "running",
        BackgroundJob.lease_token == lease_token,
        BackgroundJob.attempt == attempt,
        BackgroundJob.lease_until > ts,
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
        deadline, ts = lock_job(session, job_id, now)
        if deadline is None:
            return False
        prior_until = _utc_now(deadline)
        new_until = max(prior_until, ts + timedelta(seconds=lease_seconds))
        res = session.execute(
            update(BackgroundJob)
            .where(live_attempt(job_id, lease_token, attempt, ts))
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
                    job.heartbeat_failed.set()
                    return
            except SQLAlchemyError:
                job.heartbeat_failed.set()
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
    now: LeaseTime = None,
) -> bool:
    """Atomically finalize job and commit business effect only if lease is still valid."""
    with create_session_factory(engine).begin() as session:
        _, ts = lock_job(session, job_id, now)
        return complete_in_session(
            session, job_id, lease_token, attempt, result_payload, ts, effect_payload
        )


def complete_in_session(
    session, job_id, lease_token, attempt, result_payload, ts, effect_payload=None
):
    """Finish inside the transaction holding the authoritative business effect."""
    res = session.execute(
        update(BackgroundJob)
        .where(live_attempt(job_id, lease_token, attempt, ts))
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
        row = session.get(BackgroundJob, job_id)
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


def require_commit_deadline(
    deadline: datetime | None, now: LeaseTime = None, *, heartbeat_failed: Event | None = None
) -> None:
    """Recheck both local heartbeat and locked deadline after clearing the stored lease."""
    if (
        deadline is None
        or _utc_now(now() if callable(now) else now) >= as_utc(deadline)
        or (heartbeat_failed is not None and heartbeat_failed.is_set())
    ):
        raise AppError.conflict("COMMIT_LEASE_LOST", "提交任务租约已失效")


def fail_job(
    engine: Engine,
    job_id: str,
    *,
    lease_token: str,
    attempt: int,
    error_code: str,
    error_message: str,
    unknown_external_outcome: bool = False,
    commit_job: ClaimedJob | None = None,
    retryable: bool = False,
    now: LeaseTime = None,
) -> bool:
    """Transition an active job lease to needs_reconcile, pending_dispatch, or failed."""
    next_state = "failed"
    if unknown_external_outcome:
        next_state = "needs_reconcile"
        error_code = error_code or "EXTERNAL_SUBMIT_UNKNOWN"
    elif retryable:
        can_retry = and_(BackgroundJob.idempotent.is_(True), BackgroundJob.max_attempts > attempt)
        next_state = case((can_retry, "pending_dispatch"), else_="failed")
    with create_session_factory(engine).begin() as session:
        deadline, ts = lock_job(session, job_id, now)
        res = session.execute(
            update(BackgroundJob)
            .where(live_attempt(job_id, lease_token, attempt, ts))
            .values(
                state=next_state,
                lease_token=None,
                lease_until=None,
                error_code=error_code,
                error_message=error_message,
                updated_at=ts,
            )
        )
        if res.rowcount == 1 and commit_job is not None:
            from semantica_agent.modules.jobs.business import sync_commit_failure

            if unknown_external_outcome or not (
                retryable and commit_job.idempotent and attempt < commit_job.max_attempts
            ):
                sync_commit_failure(
                    session,
                    commit_job,
                    "needs_reconcile" if unknown_external_outcome else "failed",
                    error_code,
                    error_message,
                    ts,
                )
            session.flush()
            require_commit_deadline(deadline, now, heartbeat_failed=commit_job.heartbeat_failed)
        return res.rowcount == 1


def _record_failure(*args, **kwargs):
    try:
        return fail_job(*args, **kwargs)
    except AppError as exc:
        if exc.code != "COMMIT_LEASE_LOST":
            raise
        return False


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
                            BackgroundJob.dispatched_at == row.dispatched_at,
                        )
                        .values(state="pending_dispatch", dispatched_at=None, updated_at=now_fn())
                    )
            return "not_claimed"
        assert settings is not None
        registry[row.kind] = lambda job: business.execute(engine, settings, job, migration_client)

    if row.kind == "synthesis":
        timeout = settings.zone_a_migration_timeout_seconds if settings else 0
        lease_seconds = max(lease_seconds, synthesis_lease_seconds(timeout))
    if row.kind in (
        "distillation.regenerate",
        "query.execute",
        "feedback.draft",
        "evolution.auto_alignment",
    ):
        lease_seconds = max(lease_seconds, 120)
    if row.kind == "evaluation.case":
        lease_seconds = max(lease_seconds, 360)
    if row.kind == "zone_a.migrate" and settings is not None:
        horizon = zone_a_active_horizon_seconds(settings.zone_a_migration_timeout_seconds)
        lease_seconds = max(lease_seconds, horizon)
    claimed = claim_job(engine, job_id, lease_seconds=lease_seconds, now=now_fn)
    if claimed is None:
        return "not_claimed"

    handler = registry.get(claimed.kind)
    if handler is None:
        recorded = fail_job(
            engine,
            claimed.job_id,
            lease_token=claimed.lease_token,
            attempt=claimed.attempt,
            error_code="UNKNOWN_JOB_KIND",
            error_message=f"No handler registered for job kind '{claimed.kind}'",
            now=now_fn,
        )
        return "failed" if recorded else "stale_lease_rejected"

    if claimed.kind in ("zone_a.migrate", "synthesis", "zone_c_commit", "evolution.auto_alignment"):
        # Generation and verification can each outlive the original claim.
        with job_heartbeat(engine, claimed, lease_seconds):
            outcome = handler(claimed)
    else:
        outcome = handler(claimed)
    commit_job = claimed if claimed.kind == "zone_c_commit" else None
    if outcome.status == "succeeded":
        # A heartbeat racing an already committed CAS can fail. Only accept the
        # existing result in that case, never start another completion write.
        committed = False
        if not commit_job or not commit_job.heartbeat_failed.is_set():
            committed = complete_job(
                engine,
                claimed.job_id,
                lease_token=claimed.lease_token,
                attempt=claimed.attempt,
                result_payload=outcome.result or {},
                effect_payload=outcome.effect,
                now=now_fn,
            )
        # Git commits and build publications finalize their outbox rows atomically.
        if not committed and claimed.kind in {
            "evolution.auto_alignment",
            "distillation.regenerate",
            "synthesis",
            "zone_c_commit",
            "s07_build",
            "feedback.draft",
            "evaluation.case",
        }:
            with factory() as db:
                detail = db.get(BackgroundJob, claimed.job_id)
                committed = bool(
                    detail and detail.state == "succeeded" and detail.attempt == claimed.attempt
                )
        return "succeeded" if committed else "stale_lease_rejected"

    if commit_job and outcome.error_code in ("BASE_COMMIT_STALE", "COMMIT_RECONCILE_MISMATCH"):
        # Conflict and mismatch are recorded together with the revision under the project lock.
        with factory() as db:
            detail = db.get(BackgroundJob, claimed.job_id)
            if (
                detail
                and detail.attempt == claimed.attempt
                and detail.state in ("failed", "needs_reconcile")
                and detail.error_code == outcome.error_code
            ):
                return detail.state
    if commit_job and commit_job.heartbeat_failed.is_set():
        return "stale_lease_rejected"
    if outcome.status == "unknown_external":
        recorded = _record_failure(
            engine,
            claimed.job_id,
            lease_token=claimed.lease_token,
            attempt=claimed.attempt,
            error_code=outcome.error_code or "EXTERNAL_SUBMIT_UNKNOWN",
            error_message=outcome.error_message
            or "External submission outcome is unknown; automatic retry disabled",
            unknown_external_outcome=True,
            commit_job=commit_job,
            now=now_fn,
        )
        return "needs_reconcile" if recorded else "stale_lease_rejected"

    if outcome.error_code in (
        "COMMIT_LEASE_LOST",
        "SYNTHESIS_LEASE_LOST",
        "REGENERATION_LEASE_LOST",
        "QUERY_LEASE_LOST",
        "AUTO_ALIGNMENT_LEASE_LOST",
        "BUILD_LEASE_LOST",
    ):
        return "stale_lease_rejected"
    recorded = _record_failure(
        engine,
        claimed.job_id,
        lease_token=claimed.lease_token,
        attempt=claimed.attempt,
        error_code=outcome.error_code or "JOB_EXECUTION_FAILED",
        error_message=outcome.error_message or "Background job execution failed",
        retryable=outcome.retryable,
        commit_job=commit_job,
        now=now_fn,
    )
    if not recorded and claimed.kind == "synthesis":
        # Synthesis stores its blocker and failure (or barrier retry) atomically.
        with factory() as db:
            detail = db.get(BackgroundJob, claimed.job_id)
            recorded = bool(
                detail
                and detail.attempt == claimed.attempt
                and detail.state in ("failed", "pending_dispatch")
                and detail.error_code == outcome.error_code
            )
    return "failed" if recorded else "stale_lease_rejected"


def _scanned_attempts(keys: list[tuple[str, int]], postgres: bool):
    """Keep IDs paired with their original attempts, even after callbacks or a lock wait."""
    if postgres:
        # Two bound arrays avoid hundreds of OR predicates in the PostgreSQL planner.
        return text(
            "(background_jobs.job_id, background_jobs.attempt) IN (SELECT * FROM "
            "unnest(CAST(:scanned_ids AS varchar[]), CAST(:scanned_attempts AS int[])))"
        ).bindparams(scanned_ids=[key for key, _ in keys], scanned_attempts=[n for _, n in keys])
    return tuple_(BackgroundJob.job_id, BackgroundJob.attempt).in_(keys)


def _scanned_pending_generations(keys: list[tuple[str, int, datetime]], postgres: bool):
    """Keep scanned job IDs paired with their attempt and updated_at generation."""
    if postgres:
        return text(
            "(background_jobs.job_id, background_jobs.attempt, background_jobs.updated_at) "
            "IN (SELECT * FROM unnest(:scanned_ids, :scanned_attempts, :scanned_updated_at))"
        ).bindparams(
            bindparam("scanned_ids", value=[jid for jid, _, _ in keys], type_=ARRAY(String)),
            bindparam(
                "scanned_attempts",
                value=[attempt for _, attempt, _ in keys],
                type_=ARRAY(Integer),
            ),
            bindparam(
                "scanned_updated_at",
                value=[as_utc(updated_at) for _, _, updated_at in keys],
                type_=ARRAY(DateTime(timezone=True)),
            ),
        )
    return tuple_(BackgroundJob.job_id, BackgroundJob.attempt, BackgroundJob.updated_at).in_(keys)


def _reconcile_unknown(engine: Engine, reset, rows) -> list[str]:
    session_factory = create_session_factory(engine)
    reconcile_ids = []
    reconcile = reset.where(BackgroundJob.idempotent.is_(False)).values(
        state="needs_reconcile",
        error_code="EXTERNAL_SUBMIT_UNKNOWN",
        error_message="Non-idempotent job lease expired; manual reconciliation required",
    )
    postgres = engine.dialect.name == "postgresql"
    for group in batched(rows, 4096 if postgres else 400):
        keys = [(r.job_id, r.attempt) for r in group]
        with session_factory.begin() as db:
            if engine.dialect.update_returning:
                statement = reconcile.where(_scanned_attempts(keys, postgres)).returning(
                    BackgroundJob.job_id
                )
                changed = set(db.scalars(statement))
                reconcile_ids.extend(jid for jid, _ in keys if jid in changed)
            else:
                for jid, attempt in keys:
                    stmt = reconcile.filter_by(job_id=jid, attempt=attempt)
                    if db.execute(stmt).rowcount == 1:
                        reconcile_ids.append(jid)
    return reconcile_ids


def scan_and_recover_jobs(
    engine: Engine,
    dispatcher: JobDispatcher,
    *,
    settings: Settings | None = None,
    include_business: bool = True,
    job_filter: ColumnElement[bool] | None = None,
    now: datetime | None = None,
    queued_timeout_seconds: int = 300,
    limit: int = 100,
) -> RecoverySummary:
    """Recover one bounded batch. Only worker claims consume execution attempts."""
    if limit < 1 or queued_timeout_seconds < 1:
        raise ValueError("Recovery limit and queued timeout must be positive")
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    dispatched_pending = 0
    requeued_expired = 0
    marked_failed = 0
    recovered_ids: list[str] = []
    reconcile_ids: list[str] = []

    allowed = true() if include_business else BackgroundJob.kind.not_in(BUSINESS_KINDS)
    if job_filter is not None:
        allowed = and_(allowed, job_filter)
    expired = and_(allowed, BackgroundJob.state == "running", BackgroundJob.lease_until <= ts)
    # Unbound build events (including queued merged_into records) belong to
    # builds.events.drain. They must neither consume batch slots nor be reset.
    if include_business:
        from semantica_agent.modules.builds.models import Build

        allowed = and_(
            allowed,
            or_(BackgroundJob.kind != "s07_build", BackgroundJob.job_id.in_(select(Build.job_id))),
        )
    pending = and_(allowed, BackgroundJob.state == "pending_dispatch")
    if include_business and settings is None:
        pending = and_(pending, BackgroundJob.kind.not_in(BUSINESS_KINDS))
    stale_queue = and_(
        allowed,
        BackgroundJob.state == "queued",
        BackgroundJob.dispatched_at <= ts - timedelta(seconds=queued_timeout_seconds),
    )
    # Prioritize expired running leases and stale queued deliveries so pending_dispatch
    # bursts (ready or unready) can never starve recovery or hold project locks indefinitely.
    with session_factory() as session:
        expired_rows = list(
            session.scalars(
                select(BackgroundJob)
                .options(defer(BackgroundJob.result_json))
                .where(or_(expired, stale_queue))
                .order_by(BackgroundJob.updated_at, BackgroundJob.job_id)
                .limit(limit)
            )
        )

    pending_budget = limit - len(expired_rows)
    pending_rows: list[BackgroundJob] = []
    if pending_budget > 0:
        cursor: tuple[datetime, str] | None = None
        scanned = 0
        skipped_unready: list[tuple[str, int, datetime]] = []
        last_scanned_ts = ts
        max_scan = max(pending_budget * 20, 2000)

        def _pending_ready(row: BackgroundJob) -> bool:
            if row.kind not in BUSINESS_KINDS:
                return True
            from semantica_agent.modules.jobs.business import ready

            return ready(engine, row, settings)

        while len(pending_rows) < pending_budget and scanned < max_scan:
            page_size = min(200, max_scan - scanned)
            page_stmt = (
                select(BackgroundJob)
                .options(defer(BackgroundJob.result_json))
                .where(pending)
                .order_by(BackgroundJob.updated_at, BackgroundJob.job_id)
                .limit(page_size)
            )
            if cursor is not None:
                c_ts, c_id = cursor
                page_stmt = page_stmt.where(
                    or_(
                        BackgroundJob.updated_at > c_ts,
                        and_(BackgroundJob.updated_at == c_ts, BackgroundJob.job_id > c_id),
                    )
                )
            with session_factory() as session:
                page = list(session.scalars(page_stmt))
            if not page:
                break
            scanned += len(page)
            for row in page:
                if _pending_ready(row):
                    pending_rows.append(row)
                    if len(pending_rows) >= pending_budget:
                        break
                else:
                    skipped_unready.append((row.job_id, row.attempt, row.updated_at))
            last_scanned_ts = max(last_scanned_ts, as_utc(page[-1].updated_at))
            cursor = (page[-1].updated_at, page[-1].job_id)
            if len(page) < page_size:
                break

        # Persist cross-process rotation only when unready rows hit max_scan, so separate
        # periodic CronJob processes advance past >max_scan unready rows on the next tick.
        if skipped_unready and len(pending_rows) < pending_budget and scanned >= max_scan:
            rotated_ts = last_scanned_ts + timedelta(milliseconds=1)
            postgres = engine.dialect.name == "postgresql"
            with session_factory.begin() as session:
                for chunk in batched(skipped_unready, 4096 if postgres else 300):
                    keys = list(chunk)
                    session.execute(
                        update(BackgroundJob)
                        .where(
                            BackgroundJob.state == "pending_dispatch",
                            _scanned_pending_generations(keys, postgres),
                        )
                        .values(updated_at=rotated_ts)
                        .execution_options(synchronize_session=False)
                    )

    clear_lease = (
        update(BackgroundJob)
        .values(lease_token=None, lease_until=None, updated_at=ts)
        .execution_options(synchronize_session=False)
    )
    reset = clear_lease.where(expired)

    def unknown_outcome(row: BackgroundJob) -> bool:
        return row.state == "running" and not row.idempotent

    def finalize_exhausted_row(row: BackgroundJob) -> None:
        nonlocal marked_failed
        queued = row.state == "queued"
        if queued:
            transition = clear_lease.where(stale_queue).filter_by(
                job_id=row.job_id,
                attempt=row.attempt,
                dispatched_at=row.dispatched_at,
                idempotent=row.idempotent,
            )
            # An unclaimed message cannot have produced a worker effect.
            if not row.idempotent and row.attempt > 0:
                reconcile_ids.extend(_reconcile_unknown(engine, transition, [row]))
                return
        else:
            transition = reset.filter_by(job_id=row.job_id, attempt=row.attempt, idempotent=True)
        is_budget_job = (
            not queued
            and row.kind in ("feedback.draft", "distillation.regenerate")
            and bool(row.project_id)
        )
        with session_factory() as session:
            if is_budget_job:
                from semantica_agent.modules.projects.models import Project

                session.execute(
                    select(Project.project_id)
                    .where(Project.project_id == row.project_id)
                    .with_for_update()
                ).scalar_one_or_none()
            if row.kind == "zone_c_commit":
                from semantica_agent.modules.jobs.business import sync_commit_failure

                code = "COMMIT_OUTCOME_UNKNOWN"
                message = "Commit lease expired before Git outcome was recorded"
                res = session.execute(
                    transition.values(
                        state="needs_reconcile", error_code=code, error_message=message
                    )
                )
                if res.rowcount == 1:
                    sync_commit_failure(session, row, "needs_reconcile", code, message, ts)
                    session.commit()
                    reconcile_ids.append(row.job_id)
                return
            terminal_run = None
            if row.kind == "synthesis":
                from semantica_agent.modules.distillation.synthesis_worker import (
                    exhausted,
                    on_terminal,
                )

                # Run before job, as in the interactive pause and worker paths.
                terminal_run = exhausted(session, row, ts, settings=settings)
            res = session.execute(
                transition.values(
                    state="failed",
                    error_code="MAX_ATTEMPTS_EXCEEDED",
                    error_message="Exceeded maximum retry attempts after delivery timeout"
                    if queued
                    else "Exceeded maximum retry attempts after lease expiration",
                )
            )
            if res.rowcount != 1:
                session.rollback()
                return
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
            if is_budget_job:
                from semantica_agent.modules.distillation.evolution_policy import (
                    reconcile_reclaimed_job_budget,
                )

                reconcile_reclaimed_job_budget(
                    session, row.project_id, job_id=row.job_id, attempt=row.attempt
                )
            session.commit()
            marked_failed += 1

    def deliver(jid: str) -> bool | None:
        try:
            return dispatcher(jid)
        except Exception:
            # A broker outage must not strand unknown external outcomes OR exhausted
            # terminal transitions (which require zero broker I/O). Do not send anything
            # else; conditional writes safely skip prior winners.
            _reconcile_unknown(engine, reset, filter(unknown_outcome, expired_rows))
            for row in expired_rows:
                if not unknown_outcome(row) and (
                    row.attempt >= row.max_attempts
                    or (row.state == "queued" and not row.idempotent and row.attempt > 0)
                ):
                    finalize_exhausted_row(row)
            raise

    pending_unconfirmed: list[tuple[str, int, datetime]] = []
    for row in pending_rows:
        if _dispatch_pending(engine, row, deliver, settings, now, defer_verify=pending_unconfirmed):
            dispatched_pending += 1
            recovered_ids.append(row.job_id)
    for jid in _verify_claimed_dispatches(session_factory, pending_unconfirmed):
        dispatched_pending += 1
        recovered_ids.append(jid)

    # Preserve scan order around callbacks. Only adjacent non-idempotent jobs can
    # be reconciled together without crossing a dispatch or terminal side effect.
    expired_unconfirmed: list[tuple[str, int, datetime]] = []
    for unknown, rows in groupby(expired_rows, key=unknown_outcome):
        if unknown:
            reconcile_ids.extend(_reconcile_unknown(engine, reset, rows))
            continue

        for row in rows:
            queued = row.state == "queued"
            if queued:
                transition = clear_lease.where(stale_queue).filter_by(
                    job_id=row.job_id,
                    attempt=row.attempt,
                    dispatched_at=row.dispatched_at,
                    idempotent=row.idempotent,
                )
                # An unclaimed message cannot have produced a worker effect.
                if not row.idempotent and row.attempt > 0:
                    reconcile_ids.extend(_reconcile_unknown(engine, transition, [row]))
                    continue
            else:
                transition = reset.filter_by(
                    job_id=row.job_id, attempt=row.attempt, idempotent=True
                )
            is_budget_job = (
                not queued
                and row.kind in ("feedback.draft", "distillation.regenerate")
                and bool(row.project_id)
            )
            if row.attempt < row.max_attempts:
                with session_factory.begin() as session:
                    if is_budget_job:
                        from semantica_agent.modules.projects.models import Project

                        session.execute(
                            select(Project.project_id)
                            .where(Project.project_id == row.project_id)
                            .with_for_update()
                        ).scalar_one_or_none()
                    reset_values: dict[str, Any] = {
                        "state": "pending_dispatch",
                        "dispatched_at": None,
                    }
                    if queued and row.kind not in BUSINESS_KINDS:
                        # Mark reclaimed non-business deliveries so periodic recovery still
                        # picks them up even if redelivery crashes or fails on broker outage.
                        reset_values["lease_token"] = "redeliver"
                    res = session.execute(transition.values(**reset_values))
                    if res.rowcount != 1:
                        continue
                    if is_budget_job:
                        from semantica_agent.modules.distillation.evolution_policy import (
                            reconcile_reclaimed_job_budget,
                        )

                        reconcile_reclaimed_job_budget(
                            session, row.project_id, job_id=row.job_id, attempt=row.attempt
                        )
                if _dispatch_pending(
                    engine, row, deliver, settings, now, defer_verify=expired_unconfirmed
                ):
                    requeued_expired += 1
                    recovered_ids.append(row.job_id)
                continue

            finalize_exhausted_row(row)
    for jid in _verify_claimed_dispatches(session_factory, expired_unconfirmed):
        requeued_expired += 1
        recovered_ids.append(jid)

    return RecoverySummary(
        dispatched_pending=dispatched_pending,
        requeued_expired=requeued_expired,
        marked_needs_reconcile=len(reconcile_ids),
        marked_failed=marked_failed,
        recovered_job_ids=recovered_ids,
        reconcile_job_ids=reconcile_ids,
    )


_PRIVATE_KINDS = ("query.execute", "evaluation.case", "synthesis")


def _jobs_with_effects():
    # The UNIQUE foreign key guarantees at most one outcome for each job.
    return select(BackgroundJob, JobBusinessEffect.job_id).outerjoin(JobBusinessEffect)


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
    filters = [BackgroundJob.kind.not_in(_PRIVATE_KINDS)]
    if project_id:
        filters.append(BackgroundJob.project_id == project_id)
    if state:
        filters.append(BackgroundJob.state == state)
    if kind and kind.strip():
        filters.append(BackgroundJob.kind == kind.strip())

    offset = (page - 1) * page_size
    with database_session(
        engine, "Database dependency unavailable while listing background jobs"
    ) as session:
        begin_read_snapshot(session)
        total = session.scalar(select(func.count()).select_from(BackgroundJob).where(*filters))
        query = (
            _jobs_with_effects()
            .options(defer(BackgroundJob.payload_json), defer(BackgroundJob.result_json))
            .where(*filters)
            .order_by(BackgroundJob.created_at.desc(), BackgroundJob.job_id.desc())
            .offset(offset)
            .limit(page_size)
        )
        rows = session.execute(query).all() if offset < total else []
    items = [_to_job_item(row, int(effect is not None)) for row, effect in rows]
    return PaginatedData.page_of(items, total, page, page_size)


def get_job_detail(
    engine: Engine,
    job_id: str,
    *,
    project_id: str | None = None,
) -> JobDetailItem:
    """Query progress and persisted payload/result for a job_id."""
    with database_session(
        engine, "Database dependency unavailable while querying background job"
    ) as session:
        result = session.execute(
            _jobs_with_effects().where(
                BackgroundJob.job_id == job_id, BackgroundJob.kind.not_in(_PRIVATE_KINDS)
            )
        ).one_or_none()
    if result is None:
        raise AppError.not_found("NOT_FOUND", f"Background job '{job_id}' not found")
    row, effect = result
    if project_id and row.project_id != project_id:
        raise AppError.forbidden(
            "IAM_PERMISSION_DENIED", "Job does not belong to the requested project scope"
        )
    base = _to_job_item(row, int(effect is not None))
    return JobDetailItem(
        **base.model_dump(),
        payload=_safe_json_loads(row.payload_json) or {},
        result=_safe_json_loads(row.result_json),
    )
