"""FastAPI routes for owner-and-purpose-scoped credentials and KEK rotation."""

from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.request_context import (
    reply,
)
from semantica_agent.modules.credentials.usecases import (
    BindDtbDevKeyInput,
    BindLiteLlmSkInput,
    BindPlatformSkInput,
    BindProjectDtbPullKeyInput,
    CredentialBindResult,
    CredentialRotationRunData,
    PersonalCredentialsData,
    RotateCredentialsInput,
    delete_personal_dtb_dev_key,
    delete_personal_litellm_sk,
    delete_platform_llm_sk,
    delete_project_dtb_pull_key,
    get_personal_credentials_status,
    get_platform_credential_status,
    get_rotation_run,
    rotate_credentials_kek,
    upsert_personal_dtb_dev_key,
    upsert_personal_litellm_sk,
    upsert_platform_llm_sk,
    upsert_project_dtb_pull_key,
)
from semantica_agent.modules.iam.dependencies import request_identity, require_actor

router = APIRouter(prefix="/api/v1", tags=["credentials"])


@router.get("/me/credentials")
def get_me_credentials(request: Request) -> ApiEnvelope[PersonalCredentialsData]:
    """Read caller's masked personal credential statuses without returning plaintext."""
    actor = require_actor(request, view="platform")
    data = get_personal_credentials_status(
        request.app.state.engine,
        request.app.state.settings,
        actor=actor,
    )
    return reply(request, data)


@router.put("/me/credentials/litellm-sk")
def put_me_litellm_sk(
    request: Request,
    payload: BindLiteLlmSkInput,
) -> ApiEnvelope[CredentialBindResult]:
    """Encrypt and bind caller's personal LiteLLM SK for online chat & model sync."""
    state = request.app.state
    data = upsert_personal_litellm_sk(
        state.engine, state.settings, payload, **request_identity(request, view="platform")
    )
    return reply(request, data, "bound")


@router.delete("/me/credentials/litellm-sk")
def delete_me_litellm_sk(request: Request) -> ApiEnvelope[CredentialBindResult]:
    """Unbind caller's personal LiteLLM SK."""
    data = delete_personal_litellm_sk(
        request.app.state.engine, **request_identity(request, view="platform")
    )
    return reply(request, data, "unbound")


@router.put("/me/credentials/dtb-dev-key")
def put_me_dtb_dev_key(
    request: Request,
    payload: BindDtbDevKeyInput,
) -> ApiEnvelope[CredentialBindResult]:
    """Encrypt and bind caller's personal DTB Dev Key for read-only query & sampling."""
    state = request.app.state
    data = upsert_personal_dtb_dev_key(
        state.engine, state.settings, payload, **request_identity(request, view="platform")
    )
    return reply(request, data, "bound")


@router.delete("/me/credentials/dtb-dev-key")
def delete_me_dtb_dev_key(request: Request) -> ApiEnvelope[CredentialBindResult]:
    """Unbind caller's personal DTB Dev Key without blocking SQL generation/validation."""
    data = delete_personal_dtb_dev_key(
        request.app.state.engine, **request_identity(request, view="platform")
    )
    return reply(request, data, "unbound")


@router.put("/projects/{project_id}/credentials/dtb-pull-key")
def put_project_dtb_pull_key(
    request: Request,
    project_id: str,
    payload: BindProjectDtbPullKeyInput,
) -> ApiEnvelope[CredentialBindResult]:
    """Bind or replace a warehouse project's Service Pull Key (`admin:platform`)."""
    state = request.app.state
    data = upsert_project_dtb_pull_key(
        state.engine,
        state.settings,
        project_id,
        payload,
        **request_identity(request, view="platform"),
    )
    return reply(request, data, "bound")


@router.delete("/projects/{project_id}/credentials/dtb-pull-key")
def delete_project_pull_key(
    request: Request,
    project_id: str,
) -> ApiEnvelope[CredentialBindResult]:
    """Unbind a project's Service Pull Key (`admin:platform`)."""
    data = delete_project_dtb_pull_key(
        request.app.state.engine, project_id, **request_identity(request, view="platform")
    )
    return reply(request, data, "unbound")


@router.get("/admin/credentials/platform-sk")
def get_admin_platform_sk(request: Request) -> ApiEnvelope[CredentialBindResult]:
    """Inspect masked Platform LLM SK binding status (`admin:platform`)."""
    actor = require_actor(request, view="platform")
    data = get_platform_credential_status(
        request.app.state.engine,
        request.app.state.settings,
        actor=actor,
    )
    return reply(request, data)


@router.put("/admin/credentials/platform-sk")
def put_admin_platform_sk(
    request: Request,
    payload: BindPlatformSkInput,
) -> ApiEnvelope[CredentialBindResult]:
    """Bind or replace Platform LLM SK (`admin:platform`)."""
    state = request.app.state
    data = upsert_platform_llm_sk(
        state.engine, state.settings, payload, **request_identity(request, view="platform")
    )
    return reply(request, data, "bound")


@router.delete("/admin/credentials/platform-sk")
def delete_admin_platform_sk(request: Request) -> ApiEnvelope[CredentialBindResult]:
    """Unbind Platform LLM SK (`admin:platform`)."""
    data = delete_platform_llm_sk(
        request.app.state.engine, **request_identity(request, view="platform")
    )
    return reply(request, data, "unbound")


@router.post("/admin/credentials/rotate")
def post_rotate_credentials(
    request: Request,
    payload: RotateCredentialsInput,
) -> ApiEnvelope[CredentialRotationRunData]:
    """Start or resume KEK rotation across stored credential ciphertexts (`admin:platform`)."""
    state = request.app.state
    data = rotate_credentials_kek(
        state.engine, state.settings, payload, **request_identity(request, view="platform")
    )
    return reply(request, data, data.status)


@router.get("/admin/credentials/rotations/{run_id}")
def get_rotate_credentials_status(
    request: Request,
    run_id: str,
) -> ApiEnvelope[CredentialRotationRunData]:
    """Inspect a credential rotation run's status and verified count (`admin:platform`)."""
    actor = require_actor(request, view="platform")
    data = get_rotation_run(
        request.app.state.engine,
        actor=actor,
        run_id=run_id,
    )
    return reply(request, data)
