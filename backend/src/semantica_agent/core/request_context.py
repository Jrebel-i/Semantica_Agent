"""Request ID, trace ID, and safe structured logging middleware."""

import json
import logging
import re
from contextvars import ContextVar
from hashlib import sha256
from uuid import uuid4

from fastapi import FastAPI, Request
from starlette.datastructures import MutableHeaders

from .observations import Observation

current_request_id: ContextVar[str | None] = ContextVar("current_request_id", default=None)
HEADER_REQUEST_ID = "X-Request-Id"
HEADER_TRACE_ID = "X-Langfuse-Trace-Id"
HEADER_BUILD_ID = "X-Semantica-Build-Id"
HEADER_PROJECT_ID = "X-Semantica-Project"

_SAFE_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
_PROJECT_ID_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
logger = logging.getLogger("semantica_agent.http")


def sanitize_header_id(value: str | None) -> str | None:
    """Allow only safe identifier characters in propagated request/trace IDs."""
    if not value:
        return None
    stripped = value.strip()
    if _SAFE_ID_PATTERN.fullmatch(stripped):
        return stripped
    return None


def generate_request_id() -> str:
    """Generate a unique request correlation identifier."""
    return f"req_{uuid4().hex[:12]}"


def get_request_id(request: Request) -> str:
    """Read or lazily generate the request_id attached to request.state."""
    existing = getattr(request.state, "request_id", None)
    if isinstance(existing, str) and existing:
        return existing
    generated = sanitize_header_id(request.headers.get(HEADER_REQUEST_ID)) or generate_request_id()
    request.state.request_id = generated
    return generated


def get_trace_id(request: Request) -> str | None:
    """Read optional trace_id attached to request.state."""
    existing = getattr(request.state, "trace_id", None)
    if isinstance(existing, str) and existing:
        return existing
    trace_id = sanitize_header_id(request.headers.get(HEADER_TRACE_ID))
    request.state.trace_id = trace_id
    return trace_id


def resolve_project_scope(request: Request, query_project_id: str | None) -> str | None:
    """Resolve optional project scope and reject conflicting query vs X-Semantica-Project header."""
    from semantica_agent.core.errors import AppError

    raw_header = request.headers.get(HEADER_PROJECT_ID)
    header_project = raw_header.strip() if raw_header else None
    if header_project and not _PROJECT_ID_PATTERN.fullmatch(header_project):
        raise AppError(
            status_code=400,
            code="PROJECT_CONTEXT_INVALID",
            message="Invalid X-Semantica-Project header format",
        )
    cleaned_query = query_project_id.strip() if query_project_id else None
    if cleaned_query and not _PROJECT_ID_PATTERN.fullmatch(cleaned_query):
        raise AppError(
            status_code=400,
            code="PROJECT_CONTEXT_INVALID",
            message="Invalid project_id parameter format",
        )
    if header_project and cleaned_query and header_project != cleaned_query:
        raise AppError(
            status_code=400,
            code="PROJECT_CONTEXT_CONFLICT",
            message="Conflicting project_id in query and X-Semantica-Project header",
        )
    return cleaned_query or header_project


def extract_bearer_token(request: Request) -> str:
    """Extract required Bearer token from Authorization header or raise 401."""
    from semantica_agent.core.errors import AppError

    auth_header = request.headers.get("Authorization")
    if not auth_header:
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="Authentication token is required",
        )
    scheme, _, token = auth_header.strip().partition(" ")
    cleaned_token = token.strip()
    if scheme.lower() != "bearer" or not cleaned_token:
        raise AppError(
            status_code=401,
            code="AUTH_TOKEN_EXPIRED",
            message="Authentication token is invalid or expired",
        )
    return cleaned_token


def check_optional_bearer_header(request: Request) -> None:
    """Validate Bearer JWT & active session whenever an Authorization header is sent."""
    auth_header = request.headers.get("Authorization")
    if auth_header is None:
        return
    from semantica_agent.modules.iam.usecases import resolve_authenticated_session

    token = extract_bearer_token(request)
    resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


def request_digest(key: str) -> str:
    return "req_h_" + sha256(key.encode()).hexdigest()[:32]


def safe_request_id(request: Request) -> str:
    key = get_request_id(request)
    if request.headers.get(HEADER_REQUEST_ID):
        return request_digest(key)
    return key


def _route(request: Request):
    return getattr(request.scope.get("route"), "path", "unmatched")


def log_http_event(request: Request, status_code: int) -> None:
    method = request.method
    payload = {
        "request_id": safe_request_id(request),
        "method": method
        if method in {"POST", "PUT", "GET", "DELETE", "PATCH", "HEAD", "OPTIONS"}
        else "other",
        "path": _route(request),
        "status_code": status_code,
    }
    logger.info(json.dumps(payload, ensure_ascii=True))


class _RequestContext:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        request = Request(scope)
        request_id = get_request_id(request)
        trace = Observation(request.app.state.traces, safe_request_id(request))
        request.state.observation = trace
        request.state.trace_id = trace.trace_id
        status = 500

        async def send_response(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                headers = MutableHeaders(scope=message)
                if scope["path"].startswith(("/api/v1/chat/", "/api/v1/eval/")):
                    headers["Cache-Control"] = "no-store"
                headers[HEADER_REQUEST_ID] = request_id
                headers[HEADER_BUILD_ID] = request.app.state.build_id
                headers[HEADER_TRACE_ID] = trace.trace_id
                if status < 400:
                    log_http_event(request, status)
            await send(message)

        token = current_request_id.set(safe_request_id(request))
        outcome = "error"
        try:
            await self.app(scope, receive, send_response)
            outcome = "ok" if status < 400 else "rejected" if status < 500 else "error"
        finally:
            current_request_id.reset(token)
            if sid := request.path_params.get("session_id"):
                trace.bind("web", sid)
            if scope["path"].startswith(("/api/", "/mcp/")):
                trace.finish(_route(request), outcome)


def register_request_context_middleware(app: FastAPI, build_id: str) -> None:
    """Keep the request context until the last streaming response frame."""
    app.state.build_id = build_id
    app.add_middleware(_RequestContext)
