"""FastAPI routes for liveness, readiness, and build version verification."""

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import get_request_id, get_trace_id
from semantica_agent.modules.system.usecases import (
    HealthData,
    ReadinessData,
    VersionData,
    check_readiness,
    get_health_info,
    get_version_info,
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
