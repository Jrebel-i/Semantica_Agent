"""HTTP authorization shared by platform management routes."""

from fastapi import Request

from semantica_agent.core.request_context import extract_bearer_token
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_authenticated_session


def require_platform_session(request: Request) -> None:
    actor = resolve_authenticated_session(
        request.app.state.engine, request.app.state.settings, extract_bearer_token(request)
    )
    require_permission(actor, "admin:platform")
