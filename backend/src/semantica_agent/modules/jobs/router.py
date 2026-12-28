"""FastAPI routes for background job submission, status lookup, and recovery."""

import logging
from dataclasses import dataclass
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from semantica_agent.config import Settings
from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    reply,
    resolve_project_scope,
)
from semantica_agent.modules.iam.dependencies import require_platform_session
from semantica_agent.modules.jobs.celery_app import dispatch_job_via_celery
from semantica_agent.modules.jobs.usecases import (
    BUSINESS_KINDS,
    JobDetailItem,
    JobItem,
    JobState,
    RecoverJobsInput,
    RecoverySummary,
    SubmitJobInput,
    dispatch_pending_job,
    get_job_detail,
    list_jobs,
    run_claimed_job,
    scan_and_recover_jobs,
    submit_job,
)
from semantica_agent.modules.projects.usecases import require_project_access


@dataclass
class _BrokerDelivery:
    settings: Settings
    failed: int = 0

    def __call__(self, job_id: str) -> bool:
        try:
            dispatch_job_via_celery(self.settings, job_id)
        except Exception as exc:
            self.failed += 1
            logging.getLogger(__name__).warning(
                "Broker delivery failed for job %s (%s)", job_id, type(exc).__name__
            )
            return False
        return True


router = APIRouter(
    prefix="/api/v1/system/jobs", tags=["jobs"], dependencies=[Depends(require_platform_session)]
)


@router.get("")
def get_jobs(
    request: Request,
    project_id: Annotated[str | None, Query(max_length=64)] = None,
    state: Annotated[JobState | None, Query()] = None,
    kind: Annotated[str | None, Query(max_length=64)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[PaginatedData[JobItem]]:
    """List background jobs with server-side pagination."""
    resolved_project = resolve_project_scope(request, project_id)
    data = list_jobs(
        request.app.state.engine,
        project_id=resolved_project,
        state=state,
        kind=kind,
        page=page,
        page_size=page_size,
    )
    return reply(request, data)


@router.get("/{job_id}")
def get_job(
    request: Request,
    job_id: str,
    project_id: Annotated[str | None, Query(max_length=64)] = None,
) -> ApiEnvelope[JobDetailItem]:
    """Read job execution state and persisted outcome by job_id."""
    resolved_project = resolve_project_scope(request, project_id)
    data = get_job_detail(
        request.app.state.engine,
        job_id,
        project_id=resolved_project,
    )
    return reply(request, data)


@router.post("", status_code=201)
def post_job(
    request: Request,
    payload: SubmitJobInput,
) -> ApiEnvelope[JobDetailItem]:
    """Persist a background job and optionally dispatch it."""
    resolve_project_scope(request, payload.project_id)
    engine = request.app.state.engine
    require_project_access(
        engine,
        payload.project_id,
        require_active_for_write=True,
        allow_unregistered=True,
    )
    settings = request.app.state.settings
    if payload.kind in BUSINESS_KINDS:
        raise AppError.forbidden(
            "IAM_PERMISSION_DENIED", "Business jobs must be submitted through their owning workflow"
        )
    created = submit_job(engine, payload)

    if payload.dispatch_mode == "inline_smoke":
        run_claimed_job(
            engine,
            created.job_id,
            lease_seconds=settings.job_lease_seconds,
            settings=settings,
            migration_client=request.app.state.zone_a_migration_client,
        )
    elif payload.dispatch_mode == "broker":
        dispatch_pending_job(
            engine,
            created.job_id,
            _BrokerDelivery(settings),
            settings=settings,
        )

    detail = get_job_detail(engine, created.job_id, project_id=payload.project_id)
    return reply(request, detail, "created")


@router.post("/recover")
def post_recover_jobs(
    request: Request,
    payload: RecoverJobsInput | None = None,
) -> ApiEnvelope[RecoverySummary]:
    """Scan pending_dispatch and expired-lease jobs and recover safely."""
    # Recovers bounded batches of pending jobs, stale queued deliveries, and expired leases.
    engine = request.app.state.engine
    settings = request.app.state.settings
    opts = payload or RecoverJobsInput()

    if opts.execute_inline:
        executed = 0

        def run_inline(job_id: str) -> bool:
            nonlocal executed
            outcome = run_claimed_job(
                engine,
                job_id,
                lease_seconds=settings.job_lease_seconds,
                settings=settings,
                migration_client=request.app.state.zone_a_migration_client,
            )
            if outcome == "succeeded":
                executed += 1
            return outcome != "not_claimed"

        summary = scan_and_recover_jobs(engine, run_inline, settings=settings)
        summary = summary.model_copy(update={"executed_inline": executed})
    else:
        broker = _BrokerDelivery(settings)
        summary = scan_and_recover_jobs(engine, broker, settings=settings)
        if broker.failed:
            message = f"Broker delivery failures: {broker.failed}"
            if not summary.recovered_job_ids:
                raise AppError(
                    status_code=503,
                    code="BROKER_UNAVAILABLE",
                    message=message,
                    data={**summary.model_dump(), "failed_dispatches": broker.failed},
                )
            return reply(request, summary, f"Recovered jobs. {message}")

    return reply(request, summary, "recovered")
