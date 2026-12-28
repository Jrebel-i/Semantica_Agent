"""FastAPI routes for caller-isolated personal Skills and personal environment variables."""

from typing import Annotated

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from starlette.concurrency import run_in_threadpool

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    extract_bearer_token,
    reply,
)
from semantica_agent.modules.iam.dependencies import request_identity, require_actor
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

router = APIRouter(prefix="/api/v1/me", tags=["personal-workspace"])


@router.get("/skills")
def get_me_skills(request: Request) -> ApiEnvelope[PersonalSkillsListData]:
    """List personal Skills belonging strictly to the authenticated caller."""
    actor = require_actor(request, view="platform")
    data = list_personal_skills(request.app.state.engine, actor=actor)
    return reply(request, data)


@router.post("/skills", status_code=201)
def post_me_skills(
    request: Request,
    payload: CreatePersonalSkillInput,
) -> ApiEnvelope[PersonalSkillItem]:
    """Create a personal Skill online from `SKILL.md` text."""
    data = create_personal_skill(
        request.app.state.engine,
        payload,
        settings=request.app.state.settings,
        **request_identity(request, view="platform"),
    )
    return reply(request, data, "created")


@router.post("/skills/upload")
async def post_me_skills_upload(
    request: Request,
    files: Annotated[list[UploadFile], File()],
    relative_paths: Annotated[list[str] | None, Form()] = None,
    conflict_strategy: Annotated[ConflictStrategy, Form()] = "error",
    custom_name: Annotated[str | None, Form()] = None,
    expected_skill_id: Annotated[str | None, Form()] = None,
    expected_version: Annotated[int | None, Form()] = None,
    preview_only: Annotated[bool, Form()] = False,
    enabled: Annotated[bool, Form()] = True,
) -> ApiEnvelope[UploadPersonalSkillData]:
    """Preview or upload a single `SKILL.md`, directory upload, or `.zip` Skill package."""
    state = request.app.state
    settings = state.settings
    uploaded_items: list[tuple[str, bytes]] = []
    remaining = settings.skill_max_upload_bytes
    try:
        identity = await run_in_threadpool(request_identity, request, view="platform")
        first_rel = relative_paths[0] if relative_paths else None
        single_zip = len(files) == 1 and (
            (first_rel or files[0].filename or "").strip().lower().endswith(".zip")
        )
        for idx, upload in enumerate(files):
            rel = relative_paths[idx] if relative_paths and idx < len(relative_paths) else None
            content = bytearray()
            file_limit = (
                settings.skill_max_upload_bytes if single_zip else settings.skill_max_file_bytes
            )
            while True:
                budget = min(file_limit - len(content), remaining)
                chunk = await upload.read(min(64 * 1024, budget + 1))
                if not chunk:
                    break
                if len(chunk) > budget:
                    raise AppError.invalid(
                        "SKILL_SIZE_LIMIT_EXCEEDED", "Skill upload exceeds byte limit"
                    )
                content.extend(chunk)
                remaining -= len(chunk)
            uploaded_items.append((rel or upload.filename or "SKILL.md", bytes(content)))
    finally:
        for upload in files:
            await upload.close()

    data = await run_in_threadpool(
        upload_personal_skill_package,
        state.engine,
        settings,
        expected_skill_id=expected_skill_id,
        expected_version=expected_version,
        uploaded_items=uploaded_items,
        conflict_strategy=conflict_strategy,
        custom_name=custom_name,
        preview_only=preview_only,
        enabled=enabled,
        **identity,
    )
    return reply(request, data, "preview" if preview_only else "uploaded")


@router.patch("/skills/{skill_id}")
def patch_me_skill(
    request: Request,
    skill_id: str,
    payload: UpdatePersonalSkillInput,
) -> ApiEnvelope[PersonalSkillItem]:
    """Update personal Skill content, description, or enabled state."""
    data = update_personal_skill(
        request.app.state.engine,
        skill_id,
        payload,
        settings=request.app.state.settings,
        **request_identity(request, view="platform"),
    )
    return reply(request, data, "updated")


@router.delete("/skills/{skill_id}")
def delete_me_skill(
    request: Request,
    skill_id: str,
) -> ApiEnvelope[DeletePersonalSkillData]:
    """Delete caller-owned personal Skill."""
    data = delete_personal_skill(
        request.app.state.engine, skill_id, **request_identity(request, view="platform")
    )
    return reply(request, data, "deleted")


@router.get("/env-vars")
def get_me_env_vars(request: Request) -> ApiEnvelope[PersonalEnvVarsData]:
    """Read caller's personal env vars (secret values stay encrypted and masked)."""
    actor = require_actor(request, view="platform")
    data = list_personal_env_vars(request.app.state.engine, actor=actor)
    return reply(request, data)


@router.put("/env-vars")
def put_me_env_vars(
    request: Request,
    payload: PutPersonalEnvVarsInput,
) -> ApiEnvelope[PersonalEnvVarsData]:
    """Replace caller's personal env vars with strict reserved-name & secret-encryption gates."""
    state = request.app.state
    data = put_personal_env_vars(
        state.engine, state.settings, payload, **request_identity(request, view="platform")
    )
    return reply(request, data, "updated")


@router.get("/service-accounts")
def get_me_service_accounts(
    request: Request,
    project_id: str | None = None,
    search: str | None = None,
    status: ServiceAccountStatusFilter = "all",
    page: Annotated[int, Query(ge=1, le=2_147_483_647)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 10,
) -> ApiEnvelope[ServiceAccountListData]:
    """List paginated MCP service accounts owned strictly by the authenticated caller."""
    actor = require_actor(request, view="projects")
    data = list_service_accounts(
        request.app.state.engine,
        actor=actor,
        project_id=project_id,
        search=search,
        status=status,
        page=page,
        page_size=page_size,
    )
    return reply(request, data)


@router.post("/service-accounts", status_code=201)
def post_me_service_accounts(
    request: Request,
    payload: CreateServiceAccountInput,
) -> ApiEnvelope[CreateServiceAccountData]:
    """Issue a project-scoped MCP SA and return the plaintext secret strictly ONCE."""
    data = create_service_account(
        request.app.state.engine,
        payload,
        **request_identity(request, project_id=payload.project_id),
    )
    return reply(request, data, "created")


@router.delete("/service-accounts/{sa_id}")
def delete_me_service_account(
    request: Request,
    sa_id: str,
) -> ApiEnvelope[RevokeServiceAccountData]:
    """Revoke a caller-owned MCP service account immediately."""
    data = revoke_service_account(
        request.app.state.engine, sa_id, **request_identity(request, view="platform")
    )
    return reply(request, data, "revoked")


@router.post("/service-accounts/verify")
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
        require_knowledge_contributions=payload.require_knowledge_contributions,
    )
    return reply(request, data, "verified")


@router.get("/agent-model-bindings")
def get_personal_models(request: Request) -> ApiEnvelope[PersonalModelPool]:
    state = request.app.state
    return reply(
        request,
        personal_models(
            state.engine, state.settings, actor=require_actor(request, view="platform")
        ),
    )


@router.post("/litellm/sync-models")
def post_personal_models(request: Request) -> ApiEnvelope[PersonalModelPool]:
    state = request.app.state
    return reply(
        request,
        sync_personal_models(
            state.engine,
            state.settings,
            state.personal_model_gateway,
            **request_identity(request, view="platform"),
        ),
    )


@router.put("/agent-model-bindings")
def put_personal_models(
    request: Request, payload: SetModelBinding
) -> ApiEnvelope[PersonalModelPool]:
    state = request.app.state
    return reply(
        request,
        save_binding(
            state.engine,
            state.settings,
            payload,
            **request_identity(request, view="platform"),
        ),
    )
