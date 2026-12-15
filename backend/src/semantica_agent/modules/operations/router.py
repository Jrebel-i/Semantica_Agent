"""FastAPI routes for platform admin password, Platform SK models, and infra health."""

from fastapi import APIRouter, Request, Response

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session
from semantica_agent.modules.operations.runners import (
    AgentRunnerItem,
    AgentRunnersListData,
    AgentRunnerVerifyData,
    CreateAgentRunnerInput,
    ModelCapabilitiesListData,
    ModelCapabilityProbeResultData,
    ProbeModelCapabilityInput,
    UpdateAgentRunnerInput,
    VerifyAgentRunnerInput,
    create_agent_runner,
    list_agent_runners,
    list_model_capabilities,
    probe_model_capability,
    update_agent_runner,
    verify_agent_runner,
)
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

from .audit import ledger, ledger_export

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
    if service_id == "langfuse":
        request.app.state.traces.refresh()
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


@router.get(
    "/api/v1/admin/agent-runners",
    response_model=ApiEnvelope[AgentRunnersListData],
)
def get_admin_agent_runners(request: Request) -> ApiEnvelope[AgentRunnersListData]:
    """List built-in and custom agent runners with readiness and active digest status."""
    actor = _require_actor(request)
    data = list_agent_runners(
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


@router.post(
    "/api/v1/admin/agent-runners",
    status_code=201,
    response_model=ApiEnvelope[AgentRunnerItem],
)
def post_admin_agent_runner(
    request: Request,
    payload: CreateAgentRunnerInput,
) -> ApiEnvelope[AgentRunnerItem]:
    """Register a custom NPM agent runner without allowing free-form shell commands."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = create_agent_runner(
        request.app.state.engine,
        request.app.state.settings,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="created",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.patch(
    "/api/v1/admin/agent-runners/{agent_id}",
    response_model=ApiEnvelope[AgentRunnerItem],
)
def patch_admin_agent_runner(
    request: Request,
    agent_id: str,
    payload: UpdateAgentRunnerInput,
) -> ApiEnvelope[AgentRunnerItem]:
    """Update runner metadata/defaults or stage a candidate version upgrade."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = update_agent_runner(
        request.app.state.engine,
        request.app.state.settings,
        agent_id,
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
    "/api/v1/admin/agent-runners/{agent_id}/verify",
    response_model=ApiEnvelope[AgentRunnerVerifyData],
)
def post_admin_verify_agent_runner(
    request: Request,
    agent_id: str,
    payload: VerifyAgentRunnerInput,
) -> ApiEnvelope[AgentRunnerVerifyData]:
    """Verify runner startup and protocol handshake before marking it selectable."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = verify_agent_runner(
        request.app.state.engine,
        request.app.state.settings,
        request.app.state.agent_runner_verifier,
        agent_id,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="verified" if data.runner.selectable else data.verification_status,
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/admin/litellm/models/capabilities",
    response_model=ApiEnvelope[ModelCapabilitiesListData],
)
def get_admin_model_capabilities(request: Request) -> ApiEnvelope[ModelCapabilitiesListData]:
    """List measured LiteLLM model capability snapshots with staleness flags."""
    actor = _require_actor(request)
    data = list_model_capabilities(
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


@router.post(
    "/api/v1/admin/litellm/models/{model_id}/probe",
    response_model=ApiEnvelope[ModelCapabilityProbeResultData],
)
def post_admin_probe_model_capability(
    request: Request,
    model_id: str,
    payload: ProbeModelCapabilityInput,
) -> ApiEnvelope[ModelCapabilityProbeResultData]:
    """Probe model vision and thinking support using caller's personal LiteLLM SK only."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = probe_model_capability(
        request.app.state.engine,
        request.app.state.settings,
        request.app.state.model_capability_prober,
        model_id,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message=data.probe_status,
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


router.get("/api/v1/admin/audit-logs")(ledger)
router.get(
    "/api/v1/admin/audit-logs/export",
    responses={200: {"content": {"text/csv": {}}}},
    response_class=Response,
)(ledger_export)
