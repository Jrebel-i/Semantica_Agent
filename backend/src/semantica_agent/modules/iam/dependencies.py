"""Resolve the current session for HTTP routes and enforce platform access."""

from typing import TypedDict

from fastapi import Request

from semantica_agent.core.request_context import extract_bearer_token, get_request_id
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    SessionView,
    resolve_authenticated_session,
)


def require_actor(
    request: Request, *, view: SessionView = "permissions", project_id: str | None = None
) -> SessionData:
    state = request.app.state
    return resolve_authenticated_session(
        state.engine,
        state.settings,
        extract_bearer_token(request),
        view=view,
        project_id=request.path_params.get("project_id") if project_id is None else project_id,
    )


class RequestIdentity(TypedDict):
    actor: SessionData
    request_id: str


def request_identity(
    request: Request, *, view: SessionView = "permissions", project_id: str | None = None
) -> RequestIdentity:
    """Resolve the authenticated actor and the request ID used to audit a write."""
    return RequestIdentity(
        actor=require_actor(request, view=view, project_id=project_id),
        request_id=get_request_id(request),
    )


def require_platform_session(request: Request) -> None:
    require_permission(require_actor(request, view="platform"), "admin:platform")
