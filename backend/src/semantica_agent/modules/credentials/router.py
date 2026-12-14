"""FastAPI routes for owner-and-purpose-scoped credentials and KEK rotation."""

from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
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
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session

router = APIRouter(tags=["credentials"])


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.get("/api/v1/me/credentials", response_model=ApiEnvelope[PersonalCredentialsData])
def get_me_credentials(request: Request) -> ApiEnvelope[PersonalCredentialsData]:
    """Read caller's masked personal credential statuses without returning plaintext."""
    actor = _require_actor(request)
    data = get_personal_credentials_status(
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


@router.put("/api/v1/me/credentials/litellm-sk", response_model=ApiEnvelope[CredentialBindResult])
def put_me_litellm_sk(
    request: Request,
    payload: BindLiteLlmSkInput,
) -> ApiEnvelope[CredentialBindResult]:
    """Encrypt and bind caller's personal LiteLLM SK for online chat & model sync."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = upsert_personal_litellm_sk(
        request.app.state.engine,
        request.app.state.settings,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="bound",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.delete(
    "/api/v1/me/credentials/litellm-sk", response_model=ApiEnvelope[CredentialBindResult]
)
def delete_me_litellm_sk(request: Request) -> ApiEnvelope[CredentialBindResult]:
    """Unbind caller's personal LiteLLM SK."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = delete_personal_litellm_sk(
        request.app.state.engine,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="unbound",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put("/api/v1/me/credentials/dtb-dev-key", response_model=ApiEnvelope[CredentialBindResult])
def put_me_dtb_dev_key(
    request: Request,
    payload: BindDtbDevKeyInput,
) -> ApiEnvelope[CredentialBindResult]:
    """Encrypt and bind caller's personal DTB Dev Key for read-only query & sampling."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = upsert_personal_dtb_dev_key(
        request.app.state.engine,
        request.app.state.settings,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="bound",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.delete(
    "/api/v1/me/credentials/dtb-dev-key", response_model=ApiEnvelope[CredentialBindResult]
)
def delete_me_dtb_dev_key(request: Request) -> ApiEnvelope[CredentialBindResult]:
    """Unbind caller's personal DTB Dev Key without blocking SQL generation/validation."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = delete_personal_dtb_dev_key(
        request.app.state.engine,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="unbound",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put(
    "/api/v1/projects/{project_id}/credentials/dtb-pull-key",
    response_model=ApiEnvelope[CredentialBindResult],
)
def put_project_dtb_pull_key(
    request: Request,
    project_id: str,
    payload: BindProjectDtbPullKeyInput,
) -> ApiEnvelope[CredentialBindResult]:
    """Bind or replace a warehouse project's Service Pull Key (`admin:platform`)."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = upsert_project_dtb_pull_key(
        request.app.state.engine,
        request.app.state.settings,
        project_id,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="bound",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.delete(
    "/api/v1/projects/{project_id}/credentials/dtb-pull-key",
    response_model=ApiEnvelope[CredentialBindResult],
)
def delete_project_pull_key(
    request: Request,
    project_id: str,
) -> ApiEnvelope[CredentialBindResult]:
    """Unbind a project's Service Pull Key (`admin:platform`)."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = delete_project_dtb_pull_key(
        request.app.state.engine,
        project_id,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="unbound",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/admin/credentials/platform-sk",
    response_model=ApiEnvelope[CredentialBindResult],
)
def get_admin_platform_sk(request: Request) -> ApiEnvelope[CredentialBindResult]:
    """Inspect masked Platform LLM SK binding status (`admin:platform`)."""
    actor = _require_actor(request)
    data = get_platform_credential_status(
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
    "/api/v1/admin/credentials/platform-sk",
    response_model=ApiEnvelope[CredentialBindResult],
)
def put_admin_platform_sk(
    request: Request,
    payload: BindPlatformSkInput,
) -> ApiEnvelope[CredentialBindResult]:
    """Bind or replace Platform LLM SK (`admin:platform`)."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = upsert_platform_llm_sk(
        request.app.state.engine,
        request.app.state.settings,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="bound",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.delete(
    "/api/v1/admin/credentials/platform-sk",
    response_model=ApiEnvelope[CredentialBindResult],
)
def delete_admin_platform_sk(request: Request) -> ApiEnvelope[CredentialBindResult]:
    """Unbind Platform LLM SK (`admin:platform`)."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = delete_platform_llm_sk(
        request.app.state.engine,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="unbound",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/admin/credentials/rotate",
    response_model=ApiEnvelope[CredentialRotationRunData],
)
def post_rotate_credentials(
    request: Request,
    payload: RotateCredentialsInput,
) -> ApiEnvelope[CredentialRotationRunData]:
    """Start or resume KEK rotation across stored credential ciphertexts (`admin:platform`)."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = rotate_credentials_kek(
        request.app.state.engine,
        request.app.state.settings,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message=data.status,
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/admin/credentials/rotations/{run_id}",
    response_model=ApiEnvelope[CredentialRotationRunData],
)
def get_rotate_credentials_status(
    request: Request,
    run_id: str,
) -> ApiEnvelope[CredentialRotationRunData]:
    """Inspect a credential rotation run's status and verified count (`admin:platform`)."""
    actor = _require_actor(request)
    data = get_rotation_run(
        request.app.state.engine,
        actor=actor,
        run_id=run_id,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )
