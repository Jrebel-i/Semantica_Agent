"""FastAPI routes for caller-isolated personal Skills and personal environment variables."""

from typing import Annotated

from fastapi import APIRouter, File, Form, Request, UploadFile

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session
from semantica_agent.modules.workspace.model_pool import (
    PersonalModelPool,
    SetModelBinding,
    personal_models,
    save_binding,
    sync_personal_models,
)
from semantica_agent.modules.workspace.service_accounts import (
    CreateServiceAccountData,
    CreateServiceAccountInput,
    RevokeServiceAccountData,
    ServiceAccountListData,
    ServiceAccountStatusFilter,
    VerifiedMcpServiceAccount,
    VerifyServiceAccountInput,
    create_service_account,
    list_service_accounts,
    revoke_service_account,
    verify_mcp_service_account_token,
)
from semantica_agent.modules.workspace.usecases import (
    ConflictStrategy,
    CreatePersonalSkillInput,
    DeletePersonalSkillData,
    PersonalEnvVarsData,
    PersonalSkillItem,
    PersonalSkillsListData,
    PutPersonalEnvVarsInput,
    UpdatePersonalSkillInput,
    UploadPersonalSkillData,
    create_personal_skill,
    delete_personal_skill,
    list_personal_env_vars,
    list_personal_skills,
    put_personal_env_vars,
    update_personal_skill,
    upload_personal_skill_package,
)

router = APIRouter(tags=["personal-workspace"])


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.get("/api/v1/me/skills", response_model=ApiEnvelope[PersonalSkillsListData])
def get_me_skills(request: Request) -> ApiEnvelope[PersonalSkillsListData]:
    """List personal Skills belonging strictly to the authenticated caller."""
    actor = _require_actor(request)
    data = list_personal_skills(request.app.state.engine, actor=actor)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/me/skills",
    status_code=201,
    response_model=ApiEnvelope[PersonalSkillItem],
)
def post_me_skills(
    request: Request,
    payload: CreatePersonalSkillInput,
) -> ApiEnvelope[PersonalSkillItem]:
    """Create a personal Skill online from `SKILL.md` text."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = create_personal_skill(
        request.app.state.engine,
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


@router.post("/api/v1/me/skills/upload", response_model=ApiEnvelope[UploadPersonalSkillData])
async def post_me_skills_upload(
    request: Request,
    files: Annotated[list[UploadFile], File()],
    relative_paths: Annotated[list[str] | None, Form()] = None,
    conflict_strategy: Annotated[ConflictStrategy, Form()] = "error",
    custom_name: Annotated[str | None, Form()] = None,
    preview_only: Annotated[bool, Form()] = False,
    enabled: Annotated[bool, Form()] = True,
) -> ApiEnvelope[UploadPersonalSkillData]:
    """Preview or upload a single `SKILL.md`, directory upload, or `.zip` Skill package."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    uploaded_items: list[tuple[str, bytes]] = []
    for idx, upload in enumerate(files):
        rel = (
            relative_paths[idx]
            if relative_paths is not None and idx < len(relative_paths) and relative_paths[idx]
            else (upload.filename or "SKILL.md")
        )
        uploaded_items.append((rel, await upload.read()))

    data = upload_personal_skill_package(
        request.app.state.engine,
        request.app.state.settings,
        uploaded_items=uploaded_items,
        conflict_strategy=conflict_strategy,
        custom_name=custom_name,
        preview_only=preview_only,
        enabled=enabled,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="preview" if preview_only else "uploaded",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.patch(
    "/api/v1/me/skills/{skill_id}",
    response_model=ApiEnvelope[PersonalSkillItem],
)
def patch_me_skill(
    request: Request,
    skill_id: str,
    payload: UpdatePersonalSkillInput,
) -> ApiEnvelope[PersonalSkillItem]:
    """Update personal Skill content, description, or enabled state."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = update_personal_skill(
        request.app.state.engine,
        skill_id,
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


@router.delete(
    "/api/v1/me/skills/{skill_id}",
    response_model=ApiEnvelope[DeletePersonalSkillData],
)
def delete_me_skill(
    request: Request,
    skill_id: str,
) -> ApiEnvelope[DeletePersonalSkillData]:
    """Delete caller-owned personal Skill."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = delete_personal_skill(
        request.app.state.engine,
        skill_id,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="deleted",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/me/env-vars", response_model=ApiEnvelope[PersonalEnvVarsData])
def get_me_env_vars(request: Request) -> ApiEnvelope[PersonalEnvVarsData]:
    """Read caller's personal env vars (secret values stay encrypted and masked)."""
    actor = _require_actor(request)
    data = list_personal_env_vars(request.app.state.engine, actor=actor)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put("/api/v1/me/env-vars", response_model=ApiEnvelope[PersonalEnvVarsData])
def put_me_env_vars(
    request: Request,
    payload: PutPersonalEnvVarsInput,
) -> ApiEnvelope[PersonalEnvVarsData]:
    """Replace caller's personal env vars with strict reserved-name & secret-encryption gates."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = put_personal_env_vars(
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


@router.get(
    "/api/v1/me/service-accounts",
    response_model=ApiEnvelope[ServiceAccountListData],
)
def get_me_service_accounts(
    request: Request,
    project_id: str | None = None,
    search: str | None = None,
    status: ServiceAccountStatusFilter = "all",
    page: int = 1,
    page_size: int = 10,
) -> ApiEnvelope[ServiceAccountListData]:
    """List paginated MCP service accounts owned strictly by the authenticated caller."""
    actor = _require_actor(request)
    data = list_service_accounts(
        request.app.state.engine,
        actor=actor,
        project_id=project_id,
        search=search,
        status=status,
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


@router.post(
    "/api/v1/me/service-accounts",
    status_code=201,
    response_model=ApiEnvelope[CreateServiceAccountData],
)
def post_me_service_accounts(
    request: Request,
    payload: CreateServiceAccountInput,
) -> ApiEnvelope[CreateServiceAccountData]:
    """Issue a project-scoped MCP SA and return the plaintext secret strictly ONCE."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = create_service_account(
        request.app.state.engine,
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


@router.delete(
    "/api/v1/me/service-accounts/{sa_id}",
    response_model=ApiEnvelope[RevokeServiceAccountData],
)
def delete_me_service_account(
    request: Request,
    sa_id: str,
) -> ApiEnvelope[RevokeServiceAccountData]:
    """Revoke a caller-owned MCP service account immediately."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = revoke_service_account(
        request.app.state.engine,
        sa_id,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="revoked",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/me/service-accounts/verify",
    response_model=ApiEnvelope[VerifiedMcpServiceAccount],
)
def post_me_service_account_verify(
    request: Request,
    payload: VerifyServiceAccountInput,
) -> ApiEnvelope[VerifiedMcpServiceAccount]:
    """Verify an MCP SA Bearer token against expiry, revocation, project scope, and live RBAC."""
    bearer_token = extract_bearer_token(request)
    data = verify_mcp_service_account_token(
        request.app.state.engine,
        project_id=payload.project_id,
        bearer_token=bearer_token,
        required_scope=payload.required_scope,
        required_permission=payload.required_permission,
    )
    return make_envelope(
        code="OK",
        message="verified",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


def _model_response(request: Request, data: PersonalModelPool) -> ApiEnvelope[PersonalModelPool]:
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/me/agent-model-bindings")
def get_personal_models(request: Request) -> ApiEnvelope[PersonalModelPool]:
    state = request.app.state
    return _model_response(
        request, personal_models(state.engine, state.settings, actor=_require_actor(request))
    )


@router.post("/api/v1/me/litellm/sync-models")
def post_personal_models(request: Request) -> ApiEnvelope[PersonalModelPool]:
    state = request.app.state
    return _model_response(
        request,
        sync_personal_models(
            state.engine,
            state.settings,
            state.personal_model_gateway,
            actor=_require_actor(request),
            request_id=get_request_id(request),
        ),
    )


@router.put("/api/v1/me/agent-model-bindings")
def put_personal_models(
    request: Request, payload: SetModelBinding
) -> ApiEnvelope[PersonalModelPool]:
    state = request.app.state
    return _model_response(
        request,
        save_binding(
            state.engine,
            state.settings,
            payload,
            actor=_require_actor(request),
            request_id=get_request_id(request),
        ),
    )
