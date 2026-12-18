"""FastAPI routes for authentication login, session inspection, and logout."""

from typing import Annotated

from fastapi import APIRouter, Query, Request, Response

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.iam.dingtalk_usecases import (
    DINGTALK_BIND_COOKIE_NAME,
    DingTalkCallbackData,
    DingTalkCallbackInput,
    DingTalkStartData,
    complete_dingtalk_callback,
    start_dingtalk_login,
)
from semantica_agent.modules.iam.rbac_usecases import (
    CreateRoleInput,
    GrantUserAccessInput,
    IamUserItem,
    PermissionCheckData,
    RoleItem,
    RoleListData,
    UpdateRoleInput,
    check_user_permission,
    create_role,
    grant_user_access,
    list_roles,
    list_users,
    update_role,
)
from semantica_agent.modules.iam.usecases import (
    AdminLoginData,
    AdminLoginInput,
    LogoutData,
    SessionData,
    admin_login,
    logout_session,
    resolve_authenticated_session,
)

router = APIRouter(tags=["auth"])


@router.post("/api/v1/auth/admin/login", response_model=ApiEnvelope[AdminLoginData])
def post_admin_login(
    request: Request,
    payload: AdminLoginInput,
) -> ApiEnvelope[AdminLoginData]:
    """Authenticate platform administrator with local password and issue revocable JWT."""
    request_id = get_request_id(request)
    data = admin_login(
        request.app.state.engine,
        request.app.state.settings,
        payload,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="authenticated",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/auth/dingtalk/start", response_model=ApiEnvelope[DingTalkStartData])
def get_dingtalk_start(
    request: Request,
    response: Response,
    redirect_uri: Annotated[str | None, Query(max_length=512)] = None,
    return_to: Annotated[str | None, Query(max_length=512)] = None,
) -> ApiEnvelope[DingTalkStartData]:
    """Issue a browser-bound OAuth state and return the DingTalk authorization redirect URI."""
    request_id = get_request_id(request)
    settings = request.app.state.settings
    data, bind_nonce = start_dingtalk_login(
        request.app.state.engine,
        settings,
        redirect_uri=redirect_uri,
        return_to=return_to,
        request_id=request_id,
    )
    response.set_cookie(
        key=DINGTALK_BIND_COOKIE_NAME,
        value=bind_nonce,
        max_age=settings.dingtalk_state_ttl_seconds,
        httponly=True,
        samesite="lax",
        path="/api/v1/auth/dingtalk",
    )
    return make_envelope(
        code="OK",
        message="started",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post("/api/v1/auth/dingtalk/callback", response_model=ApiEnvelope[DingTalkCallbackData])
def post_dingtalk_callback(
    request: Request,
    response: Response,
    payload: DingTalkCallbackInput,
) -> ApiEnvelope[DingTalkCallbackData]:
    """Exchange DingTalk auth_code, verify single-use state & corpId, and return status or JWT."""
    request_id = get_request_id(request)
    bind_nonce = request.cookies.get(DINGTALK_BIND_COOKIE_NAME)
    data = complete_dingtalk_callback(
        request.app.state.engine,
        request.app.state.settings,
        request.app.state.dingtalk_client,
        payload,
        bind_nonce=bind_nonce,
        request_id=request_id,
    )
    response.delete_cookie(key=DINGTALK_BIND_COOKIE_NAME, path="/api/v1/auth/dingtalk")
    return make_envelope(
        code="OK",
        message="pending" if data.status == "pending" else "authenticated",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/auth/session", response_model=ApiEnvelope[SessionData])
def get_auth_session(request: Request) -> ApiEnvelope[SessionData]:
    """Return current authenticated user profile, role permissions, and session metadata."""
    token = extract_bearer_token(request)
    data = resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post("/api/v1/auth/logout", response_model=ApiEnvelope[LogoutData])
def post_auth_logout(request: Request) -> ApiEnvelope[LogoutData]:
    """Revoke the active web session so subsequent requests with the same JWT are rejected."""
    token = extract_bearer_token(request)
    request_id = get_request_id(request)
    data = logout_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="logged out",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.get("/api/v1/auth/permissions/check", response_model=ApiEnvelope[PermissionCheckData])
def get_auth_permission_check(
    request: Request,
    permission: Annotated[str, Query(min_length=1, max_length=64)],
    project_id: Annotated[str | None, Query(max_length=48)] = None,
) -> ApiEnvelope[PermissionCheckData]:
    """Evaluate a canonical permission check globally or scoped to a project."""
    actor = _require_actor(request)
    data = check_user_permission(actor, permission=permission, project_id=project_id)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/iam/roles", response_model=ApiEnvelope[RoleListData])
def get_iam_roles(request: Request) -> ApiEnvelope[RoleListData]:
    """Return built-in & custom roles plus the canonical 9-permission catalog."""
    actor = _require_actor(request)
    data = list_roles(request.app.state.engine, actor=actor)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post("/api/v1/iam/roles", status_code=201, response_model=ApiEnvelope[RoleItem])
def post_iam_role(request: Request, payload: CreateRoleInput) -> ApiEnvelope[RoleItem]:
    """Create a custom RBAC role (`admin:platform`)."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = create_role(request.app.state.engine, payload, actor=actor, request_id=request_id)
    return make_envelope(
        code="OK",
        message="created",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put("/api/v1/iam/roles/{role_id}", response_model=ApiEnvelope[RoleItem])
def put_iam_role(
    request: Request,
    role_id: str,
    payload: UpdateRoleInput,
) -> ApiEnvelope[RoleItem]:
    """Update a custom/built-in role while protecting `admin:platform` invariants."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = update_role(
        request.app.state.engine, role_id, payload, actor=actor, request_id=request_id
    )
    return make_envelope(
        code="OK",
        message="updated",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/iam/users", response_model=ApiEnvelope[PaginatedData[IamUserItem]])
def get_iam_users(
    request: Request,
    status: Annotated[str | None, Query(max_length=32)] = None,
    role_id: Annotated[str | None, Query(max_length=64)] = None,
    project_id: Annotated[str | None, Query(max_length=48)] = None,
    search: Annotated[str | None, Query(max_length=100)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[PaginatedData[IamUserItem]]:
    """List paginated users scoped to the caller's grantable projects."""
    actor = _require_actor(request)
    data = list_users(
        request.app.state.engine,
        actor=actor,
        status=status,
        role_id=role_id,
        project_id=project_id,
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


@router.post("/api/v1/iam/dingtalk-grants", response_model=ApiEnvelope[IamUserItem])
def post_iam_dingtalk_grant(
    request: Request,
    payload: GrantUserAccessInput,
) -> ApiEnvelope[IamUserItem]:
    """Replace grants unless the confirmed membership snapshot has changed (409)."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = grant_user_access(
        request.app.state.engine,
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
