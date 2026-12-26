"""FastAPI routes for platform admin password, Platform SK models, and infra health."""

from fastapi import APIRouter, Request, Response

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.request_context import reply
from semantica_agent.modules.iam.dependencies import request_identity, require_actor

from . import runners, usecases
from .audit import ledger, ledger_export

router = APIRouter(prefix="/api/v1/admin", tags=["platform-operations"])


def _read_reply(request, read):
    state = request.app.state
    actor = require_actor(request, view="platform")
    return reply(request, read(state.engine, state.settings, actor=actor))


def _change(request, operation, *args):
    state = request.app.state
    return operation(
        state.engine, state.settings, *args, **request_identity(request, view="platform")
    )


@router.put("/password")
def put_admin_password(
    request: Request, payload: usecases.ChangeAdminPasswordInput
) -> ApiEnvelope[usecases.ChangeAdminPasswordData]:
    """Verify current password, update hash, and revoke all existing admin sessions."""
    data = usecases.change_admin_password(
        request.app.state.engine, payload, **request_identity(request, view="platform")
    )
    return reply(request, data, "password_changed")


@router.get("/platform-sk")
def get_admin_platform_model_config(request: Request) -> ApiEnvelope[usecases.PlatformSkConfigData]:
    """Read masked Platform SK binding status, approved gateway, and default models."""
    return _read_reply(request, usecases.get_platform_sk_config)


@router.put("/platform-sk")
def put_admin_platform_model_config(
    request: Request, payload: usecases.UpdatePlatformSkConfigInput
) -> ApiEnvelope[usecases.PlatformSkConfigData]:
    """Update Platform SK gateway/models while supporting keep, replace, or clear actions."""
    data = _change(request, usecases.update_platform_sk_config, payload)
    return reply(request, data, "updated")


@router.get("/infra/services")
def get_admin_infra_services(request: Request) -> ApiEnvelope[usecases.InfraServicesListData]:
    """List independent infra service configs, masked credentials, and probe snapshots."""
    return _read_reply(request, usecases.list_infra_services)


@router.put("/infra/services/{service_id}")
def put_admin_infra_service(
    request: Request, service_id: str, payload: usecases.UpdateInfraServiceInput
) -> ApiEnvelope[usecases.InfraServiceItem]:
    """Validate candidate endpoint/credential first, then atomically save infra service config."""
    state = request.app.state
    data = _change(
        request, usecases.update_infra_service, state.infra_health_checker, service_id, payload
    )
    if service_id == "langfuse":
        state.traces.refresh()
    return reply(request, data, "updated")


@router.post("/infra/services/{service_id}/healthcheck")
def post_admin_infra_healthcheck(
    request: Request, service_id: str
) -> ApiEnvelope[usecases.InfraServiceItem]:
    """Run an isolated connectivity & health check against an infra service."""
    data = _change(
        request,
        usecases.run_infra_service_healthcheck,
        request.app.state.infra_health_checker,
        service_id,
    )
    return reply(request, data, "checked")


@router.get("/agent-runners")
def get_admin_agent_runners(request: Request) -> ApiEnvelope[runners.AgentRunnersListData]:
    """List built-in and custom agent runners with readiness and active digest status."""
    return _read_reply(request, runners.list_agent_runners)


@router.post("/agent-runners", status_code=201)
def post_admin_agent_runner(
    request: Request, payload: runners.CreateAgentRunnerInput
) -> ApiEnvelope[runners.AgentRunnerItem]:
    """Register a custom NPM agent runner without allowing free-form shell commands."""
    data = _change(request, runners.create_agent_runner, payload)
    return reply(request, data, "created")


@router.patch("/agent-runners/{agent_id}")
def patch_admin_agent_runner(
    request: Request, agent_id: str, payload: runners.UpdateAgentRunnerInput
) -> ApiEnvelope[runners.AgentRunnerItem]:
    """Update runner metadata/defaults or stage a candidate version upgrade."""
    data = _change(request, runners.update_agent_runner, agent_id, payload)
    return reply(request, data, "updated")


@router.post("/agent-runners/{agent_id}/verify")
def post_admin_verify_agent_runner(
    request: Request, agent_id: str, payload: runners.VerifyAgentRunnerInput
) -> ApiEnvelope[runners.AgentRunnerVerifyData]:
    """Verify runner startup and protocol handshake before marking it selectable."""
    data = _change(
        request,
        runners.verify_agent_runner,
        request.app.state.agent_runner_verifier,
        agent_id,
        payload,
    )
    return reply(request, data, "verified" if data.runner.selectable else data.verification_status)


@router.get("/litellm/models/capabilities")
def get_admin_model_capabilities(
    request: Request,
) -> ApiEnvelope[runners.ModelCapabilitiesListData]:
    """List measured LiteLLM model capability snapshots with staleness flags."""
    return _read_reply(request, runners.list_model_capabilities)


@router.post("/litellm/models/{model_id}/probe")
def post_admin_probe_model_capability(
    request: Request, model_id: str, payload: runners.ProbeModelCapabilityInput
) -> ApiEnvelope[runners.ModelCapabilityProbeResultData]:
    """Probe model vision and thinking support using caller's personal LiteLLM SK only."""
    data = _change(
        request,
        runners.probe_model_capability,
        request.app.state.model_capability_prober,
        model_id,
        payload,
    )
    return reply(request, data, data.probe_status)


router.get("/audit-logs")(ledger)
router.get(
    "/audit-logs/export",
    responses={200: {"content": {"text/csv": {}}}},
    response_class=Response,
)(ledger_export)
