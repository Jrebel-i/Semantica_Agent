"""FastAPI routes for platform admin password, Platform SK models, and infra health."""

from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session
from semantica_agent.modules.operations.usecases import (
    ChangeAdminPasswordData,
    ChangeAdminPasswordInput,
    InfraServiceItem,
    InfraServicesListData,
    PlatformSkConfigData,
    UpdateInfraServiceInput,
    UpdatePlatformSkConfigInput,
    change_admin_password,
    get_platform_sk_config,
    list_infra_services,
    run_infra_service_healthcheck,
    update_infra_service,
    update_platform_sk_config,
)

router = APIRouter(tags=["platform-operations"])


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.put("/api/v1/admin/password", response_model=ApiEnvelope[ChangeAdminPasswordData])
def put_admin_password(
    request: Request,
    payload: ChangeAdminPasswordInput,
) -> ApiEnvelope[ChangeAdminPasswordData]:
    """Verify current password, update hash, and revoke all existing admin sessions."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = change_admin_password(
        request.app.state.engine,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="password_changed",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/admin/platform-sk", response_model=ApiEnvelope[PlatformSkConfigData])
def get_admin_platform_model_config(request: Request) -> ApiEnvelope[PlatformSkConfigData]:
    """Read masked Platform SK binding status, approved gateway, and default models."""
    actor = _require_actor(request)
    data = get_platform_sk_config(
        request.app.state.engine,
        request.app.state.settings,
        actor=actor,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put("/api/v1/admin/platform-sk", response_model=ApiEnvelope[PlatformSkConfigData])
def put_admin_platform_model_config(
    request: Request,
    payload: UpdatePlatformSkConfigInput,
) -> ApiEnvelope[PlatformSkConfigData]:
    """Update Platform SK gateway/models while supporting keep, replace, or clear actions."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = update_platform_sk_config(
        request.app.state.engine,
        request.app.state.settings,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="updated",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/admin/infra/services", response_model=ApiEnvelope[InfraServicesListData])
def get_admin_infra_services(request: Request) -> ApiEnvelope[InfraServicesListData]:
    """List independent infra service configs, masked credentials, and probe snapshots."""
    actor = _require_actor(request)
    data = list_infra_services(
        request.app.state.engine,
        request.app.state.settings,
        actor=actor,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put(
    "/api/v1/admin/infra/services/{service_id}",
    response_model=ApiEnvelope[InfraServiceItem],
)
def put_admin_infra_service(
    request: Request,
    service_id: str,
    payload: UpdateInfraServiceInput,
) -> ApiEnvelope[InfraServiceItem]:
    """Validate candidate endpoint/credential first, then atomically save infra service config."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = update_infra_service(
        request.app.state.engine,
        request.app.state.settings,
        request.app.state.infra_health_checker,
        service_id,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="updated",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/admin/infra/services/{service_id}/healthcheck",
    response_model=ApiEnvelope[InfraServiceItem],
)
def post_admin_infra_healthcheck(
    request: Request,
    service_id: str,
) -> ApiEnvelope[InfraServiceItem]:
    """Run an isolated connectivity & health check against an infra service."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = run_infra_service_healthcheck(
        request.app.state.engine,
        request.app.state.settings,
        request.app.state.infra_health_checker,
        service_id,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="checked",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )
