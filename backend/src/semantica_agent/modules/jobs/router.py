"""FastAPI routes for background job submission, status lookup, and recovery."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.request_context import (
    check_optional_bearer_header,
    get_request_id,
    get_trace_id,
    resolve_project_scope,
)
from semantica_agent.modules.jobs.celery_app import dispatch_job_via_celery
from semantica_agent.modules.jobs.usecases import (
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

router = APIRouter(tags=["jobs"])


@router.get(
    "/api/v1/system/jobs",
    response_model=ApiEnvelope[PaginatedData[JobItem]],
    dependencies=[Depends(check_optional_bearer_header)],
)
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
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/system/jobs/{job_id}",
    response_model=ApiEnvelope[JobDetailItem],
    dependencies=[Depends(check_optional_bearer_header)],
)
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
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/system/jobs",
    status_code=201,
    response_model=ApiEnvelope[JobDetailItem],
    dependencies=[Depends(check_optional_bearer_header)],
)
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
    created = submit_job(engine, payload)

    if payload.dispatch_mode == "inline_smoke":
        enqueued: list[str] = []
        dispatch_pending_job(engine, created.job_id, enqueued.append)
        for job_id in enqueued:
            run_claimed_job(engine, job_id, lease_seconds=settings.job_lease_seconds)
    elif payload.dispatch_mode == "broker":
        dispatch_pending_job(
            engine,
            created.job_id,
            lambda jid: dispatch_job_via_celery(settings, jid),
        )

    detail = get_job_detail(engine, created.job_id, project_id=payload.project_id)
    return make_envelope(
        code="OK",
        message="created",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=detail,
    )


@router.post(
    "/api/v1/system/jobs/recover",
    response_model=ApiEnvelope[RecoverySummary],
    dependencies=[Depends(check_optional_bearer_header)],
)
def post_recover_jobs(
    request: Request,
    payload: RecoverJobsInput | None = None,
) -> ApiEnvelope[RecoverySummary]:
    """Scan pending_dispatch and expired-lease jobs and recover safely."""
    engine = request.app.state.engine
    settings = request.app.state.settings
    opts = payload or RecoverJobsInput()
    inline_queue: list[str] = []

    if opts.execute_inline:
        summary = scan_and_recover_jobs(engine, inline_queue.append)
        executed = 0
        for job_id in inline_queue:
            outcome = run_claimed_job(
                engine,
                job_id,
                lease_seconds=settings.job_lease_seconds,
            )
            if outcome == "succeeded":
                executed += 1
        summary = summary.model_copy(update={"executed_inline": executed})
    else:
        summary = scan_and_recover_jobs(
            engine,
            lambda jid: dispatch_job_via_celery(settings, jid),
        )

    return make_envelope(
        code="OK",
        message="recovered",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=summary,
    )
