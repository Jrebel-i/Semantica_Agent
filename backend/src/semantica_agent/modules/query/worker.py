"""Lease-bound single submission and resumable polling of confirmed personal queries."""

import time
from contextlib import ExitStack, contextmanager
from datetime import timedelta
from types import SimpleNamespace

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import DTB_DATA_SOURCES
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import JobExecutionOutcome
from semantica_agent.modules.warehouse.gateway import (
    AGENT_KEY_PATTERN,
    DtbGatewayError,
    HttpDtbGatewayClient,
    PollQueryResult,
)

from . import plans
from .execution import Execution, active_plan, audit, personal
from .sample_gateway import submitted_key


class _LeaseLost(Exception):
    pass


def _lock_plan(db, key, job, lock):
    from semantica_agent.modules.iam.models import AuthSession, IamUser
    from semantica_agent.modules.mcp.models import McpSession
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.workspace.models import McpServiceAccount

    p = plans.QueryPlan
    ids = db.execute(
        select(
            Execution.project_id,
            Execution.slot,
            p.mcp_session,
            p.cli_request["login_id"].as_string(),
        )
        .join(p, p.slot == Execution.slot)
        .where(Execution.query_exec_id == key, Execution.job_id == job.job_id)
    ).one_or_none()
    if not ids or ids.project_id != job.project_id:
        raise _LeaseLost
    pid, slot, sid, login_id = ids
    lock(Project, pid)
    # Match IAM disable-user lock order (IamUser -> AuthSession) globally.
    lock(IamUser, job.user_id)
    if login_id:
        lock(AuthSession, login_id)
    if sid and (ctx := lock(McpSession, sid)):
        lock(McpServiceAccount, ctx.sa_id)
    plan = lock(p, slot)
    if not plan or (
        plan.project_id,
        plan.mcp_session,
        (plan.cli_request or {}).get("login_id"),
    ) != (pid, sid, login_id):
        raise _LeaseLost
    return slot


@contextmanager
def _locked(engine, job):
    with create_session_factory(engine).begin() as db:

        def lock(model, identity):
            return db.get(model, identity, with_for_update=True, populate_existing=True)

        key = job.payload["query_exec_id"]
        if engine.dialect.name == "sqlite":
            # BEGIN IMMEDIATE serializes all writers, including recovery of an orphaned intent.
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            slot = db.scalar(select(Execution.slot).where(Execution.query_exec_id == key))
        else:
            slot = _lock_plan(db, key, job, lock)
        # Recovery updates the job before locking its execution. A stale worker must
        # stop here without ever contending for the execution row.
        lease = lock(BackgroundJob, job.job_id)
        if (
            not lease
            or lease.state != "running"
            or (lease.lease_token, lease.attempt) != (job.lease_token, job.attempt)
            or not lease.lease_until
            or _as_utc(lease.lease_until) <= _utc_now()
        ):
            raise _LeaseLost
        row = lock(Execution, key)
        if (
            not row
            or row.slot != slot
            or (row.job_id, row.project_id, row.user_id, row.version)
            != (
                job.job_id,
                job.project_id,
                job.user_id,
                job.dedupe_key,
            )
        ):
            raise _LeaseLost
        yield db, row
        if _as_utc(lease.lease_until) <= _utc_now():
            raise _LeaseLost


def _finish(db, row, status, code=None):
    row.status = status
    row.updated_at = _utc_now()
    row.error_code = code
    from ..distillation.interaction_traces import record_web_execution

    if row.release_id and (plan := db.get(plans.QueryPlan, row.slot)):
        record_web_execution(db, plan, row)
    if status == "completed":
        audit(db, row, "complete", "succeeded")
    else:
        try:
            with db.begin_nested():
                audit(db, row, "fail", status)
        except (AppError, RuntimeError, SQLAlchemyError):
            # A failed audit can never authorize a request. Keep the failed or
            # unknown execution visible even when the audit store itself is down.
            row.error_code = "QUERY_AUDIT_FAILED"
    return _outcome(row)


def _outcome(row):
    if row.status == "completed":
        return JobExecutionOutcome(status="succeeded", result={"query_exec_id": row.query_exec_id})
    return JobExecutionOutcome(
        status="unknown_external" if row.status == "unknown" else "failed",
        error_code=row.error_code,
    )


def _credential(state, row):
    key, marker = personal(state.engine, state.settings, row.user_id)
    if marker != row.credential_digest or not AGENT_KEY_PATTERN.fullmatch(key):
        raise plans.stale()
    return key


def _remaining(state, job):
    now = time.monotonic()
    if state.deadline <= now:
        raise AppError(status_code=504, code="DTB_QUERY_TIMEOUT", message="查询超时")
    # Leave a commit window to persist an ID or yield to the next polling attempt.
    lease = (_as_utc(job.lease_until) - _utc_now()).total_seconds() - 5
    if lease <= 0:
        raise DtbGatewayError(
            category="poll_transient", code="QUERY_LEASE_END", message="Lease ending"
        )
    return min(lease, state.deadline - now)


def _bounded(client, seconds):
    return client.with_timeout(seconds) if hasattr(client, "with_timeout") else client


def _lock_grants(db, row):
    """Project, IamUser, sessions, SA and plan are already locked by _locked."""
    from semantica_agent.modules.builds.models import CurrentRelease
    from semantica_agent.modules.credentials.models import Credential
    from semantica_agent.modules.credentials.usecases import PURPOSE_USER_DTB_DEV_KEY
    from semantica_agent.modules.iam.models import IamRole, IamUser
    from semantica_agent.modules.projects.models import ProjectMember

    db.get(CurrentRelease, row.project_id, with_for_update=True)
    user = db.get(IamUser, row.user_id, populate_existing=True)
    if not user:
        raise plans.stale()
    member = db.get(ProjectMember, (row.project_id, row.user_id), with_for_update=True)
    roles = {user.role_id}
    if member:
        roles.add(member.role_id)
    for role in sorted(roles):
        db.get(IamRole, role, with_for_update={"read": True})
    db.scalar(
        select(Credential.credential_id)
        .where(
            Credential.owner_id == row.user_id,
            Credential.owner_type == "user",
            Credential.purpose == PURPOSE_USER_DTB_DEV_KEY,
        )
        .with_for_update(read=True)
    )


def _submit(state, job, client, plan):
    _remaining(state, job)
    plans.recheck(state, plan)
    with _locked(state.engine, job) as (db, row):
        if row.status != "queued" or row.query_key:
            raise _LeaseLost
        plans.verify_submission(db, state.settings, active_plan(db, row, state.settings))
        _credential(state, row)
        sql = row.validation["sql"]
        source = DTB_DATA_SOURCES[row.validation["dialect"].lower()]
        _remaining(state, job)
        row.status = "submitting"
        row.updated_at = _utc_now()
        audit(db, row, "submit", "authorized")
    # Client setup may block. Do it outside the transaction before the final fence.
    try:
        client = _bounded(client, _remaining(state, job))
    except (AppError, DtbGatewayError) as exc:
        with _locked(state.engine, job) as (db, row):
            return _finish(db, row, "failed", exc.code)
    # The transport enters while the grant is locked. Its dispatch callback closes
    # this read transaction synchronously, before opening the HTTP connection.
    with ExitStack() as boundary:
        db, row = boundary.enter_context(_locked(state.engine, job))
        if row.status != "submitting" or row.query_key:
            raise _LeaseLost
        try:
            _lock_grants(db, row)
            plans.verify_submission(db, state.settings, active_plan(db, row, state.settings))
            key = _credential(state, row)
            _remaining(state, job)
        except (AppError, DtbGatewayError) as exc:
            return _finish(db, row, "failed", exc.code)
        result = client.submit_personal_query(
            agent_key=key,
            sql=sql,
            env_id=state.settings.dtb_gateway_env,
            data_source=source,
            default_limit=0,
            on_dispatch=boundary.close,
        )
    query_key = submitted_key(result)
    with _locked(state.engine, job) as (db, row):
        if row.status != "submitting":
            raise _LeaseLost
        row.query_key = query_key
        row.status = "polling"
        row.updated_at = _utc_now()
        try:
            _authorize_poll(state, db, row)
        except AppError as exc:
            return _finish(db, row, "failed", exc.code)


def _authorize_poll(state, db, row):
    _lock_grants(db, row)
    plan = active_plan(db, row, state.settings, polling=True)
    plans.verify_submission(db, state.settings, plan)
    return _credential(state, row)


def _collect(state, job, client, result, query_key):
    from . import result_store
    from .result_input import needs_attachment, verified_rows

    def check(db, row):
        if row.status != "polling" or row.query_key != query_key:
            raise _LeaseLost
        return _authorize_poll(state, db, row)

    from uuid import uuid4

    from .execution import ResultCleanup

    execution_id = job.payload["query_exec_id"]
    token = uuid4().hex
    # If the worker dies, the dispatcher can still reclaim its private generation.
    with _locked(state.engine, job) as (db, row):
        check(db, row)
        db.add(
            ResultCleanup(
                token=token,
                query_exec_id=execution_id,
                due=_as_utc(job.lease_until) + timedelta(minutes=5),
            )
        )
    try:
        artifact = None
        manifest = None
        if needs_attachment(result):
            with _locked(state.engine, job) as (db, row):
                key = check(db, row)
                audit(db, row, "download", "authorized")
            downloader = _bounded(client, _remaining(state, job))
            if hasattr(downloader, "stream_personal_csv"):
                from tempfile import TemporaryFile

                from .result_stream import publish_spool

                with TemporaryFile() as spool:
                    downloader.stream_personal_csv(
                        agent_key=key,
                        query_key=query_key,
                        sink=spool,
                        check_time=lambda: _remaining(state, job),
                    )
                    manifest = publish_spool(state.settings, execution_id, result, spool, token)
            else:
                artifact = downloader.download_query_artifact(
                    agent_key=key, query_key=query_key, fmt="csv"
                )
        if manifest is None:
            columns, rows = verified_rows(result, artifact)
            _remaining(state, job)
            manifest = result_store.publish(state.settings, execution_id, columns, rows, token)
    except (ValueError, TypeError, OverflowError, KeyError) as exc:
        raise result_store.invalid() from exc
    except OSError as exc:
        raise AppError.unavailable("QUERY_RESULT_STORAGE_FAILED", "无法完整保存结果") from exc
    _remaining(state, job)
    with _locked(state.engine, job) as (db, row):
        check(db, row)
        reservation = db.get(ResultCleanup, token, with_for_update=True)
        if not reservation:
            raise _LeaseLost
        db.delete(reservation)
        row.row_count = manifest["rows"]
        row.result_manifest = manifest
        row.result_expires_at = _utc_now() + timedelta(
            seconds=state.settings.query_result_ttl_seconds
        )
        return _finish(db, row, "completed")


def _poll(state, job, client):
    while True:
        with _locked(state.engine, job) as (db, row):
            if row.status != "polling" or not row.query_key:
                raise _LeaseLost
            key = _authorize_poll(state, db, row)
            query_key = row.query_key
        result = _bounded(client, _remaining(state, job)).poll_query_result(
            agent_key=key, query_key=query_key
        )
        remaining = _remaining(state, job)
        if not isinstance(result, PollQueryResult):
            raise ValueError
        if result.completed:
            if (
                not result.progress >= 1
                or result.total_count is not None
                and (type(result.total_count) is not int or not 0 <= result.total_count < 2**63)
            ):
                raise ValueError
            return _collect(state, job, client, result, query_key)
        time.sleep(min(remaining, max(0.05, state.settings.dtb_pull_poll_interval_seconds)))


def _run(state, job):
    with _locked(state.engine, job) as (db, row):
        if row.status == "submitting":
            return _finish(db, row, "unknown", "QUERY_SUBMIT_UNKNOWN")
        if row.status not in {"queued", "polling"}:
            return _outcome(row)
        plan = active_plan(db, row, state.settings) if row.status == "queued" else None
    age = max(0, (_utc_now() - _as_utc(row.created_at)).total_seconds())
    state.deadline = time.monotonic() + state.settings.dtb_pull_deadline_seconds - age
    _remaining(state, job)
    client = HttpDtbGatewayClient(state.settings)
    client.personal_results = True
    if plan is not None:
        if outcome := _submit(state, job, client, plan):
            return outcome
    return _poll(state, job, client)


def _failure(engine, job, exc):
    with _locked(engine, job) as (db, row):
        if row.status == "completed":
            return _outcome(row)
        category = exc.category if isinstance(exc, DtbGatewayError) else None
        if row.status == "submitting" and category not in ("auth_error", "business_error"):
            return _finish(db, row, "unknown", "QUERY_SUBMIT_UNKNOWN")
        if row.status == "polling" and (
            category in ("poll_transient", "incomplete_download") or isinstance(exc, OSError)
        ):
            if job.attempt < job.max_attempts:
                return JobExecutionOutcome(
                    status="failed", error_code="DTB_POLL_FAILED", retryable=True
                )
        if isinstance(exc, AppError):
            code = exc.code
        elif row.status == "queued" and isinstance(exc, DtbGatewayError):
            code = exc.code
        elif row.status == "queued":
            code = "QUERY_AUTHORIZATION_FAILED"
        elif category == "incomplete_download":
            code = "DTB_INCOMPLETE_DOWNLOAD"
        elif row.status == "polling":
            code = "DTB_POLL_FAILED"
        else:
            code = "DTB_SUBMIT_REJECTED"
        return _finish(db, row, "failed", code)


def execute(engine, settings, job) -> JobExecutionOutcome:
    try:
        try:
            return _run(SimpleNamespace(engine=engine, settings=settings), job)
        except (AppError, RuntimeError, OSError, TypeError, ValueError, SQLAlchemyError) as exc:
            return _failure(engine, job, exc)
    except _LeaseLost:
        return JobExecutionOutcome(status="failed", error_code="QUERY_LEASE_LOST")
