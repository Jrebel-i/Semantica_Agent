"""FastAPI routes for authentication login, session inspection, and logout."""

from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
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
