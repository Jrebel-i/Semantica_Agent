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
