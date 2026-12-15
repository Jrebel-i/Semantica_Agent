"""FastAPI routes for background job submission, status lookup, and recovery."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    check_optional_bearer_header,
    extract_bearer_token,
    get_request_id,
    get_trace_id,
    resolve_project_scope,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_authenticated_session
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
    if payload.kind in BUSINESS_KINDS:
        raise AppError(
            status_code=403,
            code="IAM_PERMISSION_DENIED",
            message="Business jobs must be submitted through their owning workflow",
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
            lambda jid: dispatch_job_via_celery(settings, jid),
            settings=settings,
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
    # Anonymous smoke recovery must never trigger a migration, build or Git write.
    include_business = bool(request.headers.get("Authorization"))
    if include_business:
        actor = resolve_authenticated_session(engine, settings, extract_bearer_token(request))
        require_permission(actor, "admin:platform")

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

        summary = scan_and_recover_jobs(
            engine, run_inline, settings=settings, include_business=include_business
        )
        summary = summary.model_copy(update={"executed_inline": executed})
    else:
        summary = scan_and_recover_jobs(
            engine,
            lambda jid: dispatch_job_via_celery(settings, jid),
            settings=settings,
            include_business=include_business,
        )

    return make_envelope(
        code="OK",
        message="recovered",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=summary,
    )
