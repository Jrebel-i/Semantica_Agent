"""FastAPI routes for liveness, readiness, version verification, and system events."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.request_context import (
    get_request_id,
    get_trace_id,
    resolve_project_scope,
)
from semantica_agent.modules.iam.dependencies import require_platform_session
from semantica_agent.modules.projects.usecases import require_project_access
from semantica_agent.modules.system.usecases import (
    CreateSystemEventInput,
    EventCategory,
    HealthData,
    ReadinessData,
    SystemEventItem,
    VersionData,
    check_readiness,
    create_system_event,
    get_health_info,
    get_system_event,
    get_version_info,
    list_system_events,
)

router = APIRouter(tags=["system"])


def _readiness_response(request: Request) -> JSONResponse:
    settings = request.app.state.settings
    engine = request.app.state.engine
    expected_head = request.app.state.expected_migration_head
    readiness = check_readiness(engine, expected_head, settings.database_url)
    request_id = get_request_id(request)
    trace_id = get_trace_id(request)
    envelope = make_envelope(
        code="OK" if readiness.ready else "SERVICE_NOT_READY",
        message="ready" if readiness.ready else readiness.detail,
        request_id=request_id,
        trace_id=trace_id,
        data=readiness.model_dump(mode="json"),
    )
    return JSONResponse(
        status_code=200 if readiness.ready else 503,
        content=envelope.model_dump(mode="json"),
    )


@router.get("/healthz", response_model=ApiEnvelope[HealthData])
def healthz(request: Request) -> ApiEnvelope[HealthData]:
    """Liveness probe: remains 200 OK even while database dependencies recover."""
    settings = request.app.state.settings
    data = get_health_info(settings)
    return make_envelope(
        code="OK",
        message="alive",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/readyz", response_model=ApiEnvelope[ReadinessData])
def readyz(request: Request) -> JSONResponse:
    """Readiness probe: returns 503 when database or migration head is unavailable."""
    return _readiness_response(request)


@router.get("/api/v1/system/readiness", response_model=ApiEnvelope[ReadinessData])
def system_readiness(request: Request) -> JSONResponse:
    """Workbench-facing readiness endpoint inside /api/v1 namespace."""
    return _readiness_response(request)


@router.get("/api/v1/system/version", response_model=ApiEnvelope[VersionData])
def system_version(request: Request) -> ApiEnvelope[VersionData]:
    """Return backend build identity, migration head, and web bundle alignment."""
    settings = request.app.state.settings
    expected_head = request.app.state.expected_migration_head
    data = get_version_info(settings, expected_head)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/system/events",
    response_model=ApiEnvelope[PaginatedData[SystemEventItem]],
    dependencies=[Depends(require_platform_session)],
)
def get_system_events(
    request: Request,
    project_id: Annotated[str | None, Query(max_length=64)] = None,
    category: Annotated[EventCategory | None, Query()] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[PaginatedData[SystemEventItem]]:
    """List paginated system events with optional project scope, category, and search."""
    resolved_project = resolve_project_scope(request, project_id)
    data = list_system_events(
        request.app.state.engine,
        project_id=resolved_project,
        category=category,
        search=search,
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
    "/api/v1/system/events/{event_id}",
    response_model=ApiEnvelope[SystemEventItem],
    dependencies=[Depends(require_platform_session)],
)
def get_system_event_detail(
    request: Request,
    event_id: str,
    project_id: Annotated[str | None, Query(max_length=64)] = None,
) -> ApiEnvelope[SystemEventItem]:
    """Read a single system event while checking optional project isolation."""
    resolved_project = resolve_project_scope(request, project_id)
    data = get_system_event(
        request.app.state.engine,
        event_id,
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
    "/api/v1/system/events",
    status_code=201,
    response_model=ApiEnvelope[SystemEventItem],
    dependencies=[Depends(require_platform_session)],
)
def post_system_event(
    request: Request,
    payload: CreateSystemEventInput,
) -> ApiEnvelope[SystemEventItem]:
    """Create a validated operational event and return the persisted record."""
    resolve_project_scope(request, payload.project_id)
    require_project_access(
        request.app.state.engine,
        payload.project_id,
        require_active_for_write=True,
        allow_unregistered=True,
    )
    request_id = get_request_id(request)
    data = create_system_event(
        request.app.state.engine,
        payload,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="created",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )
