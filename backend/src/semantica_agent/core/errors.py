"""Centralized exception types and FastAPI error envelope handlers."""

from typing import Any, Self

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from semantica_agent.core.envelope import make_envelope
from semantica_agent.core.request_context import (
    HEADER_BUILD_ID,
    HEADER_REQUEST_ID,
    HEADER_TRACE_ID,
    get_request_id,
    get_trace_id,
    log_http_event,
)


class AppError(Exception):
    """Typed application error mapped directly to an ApiEnvelope response."""

    def __init__(
        self,
        *,
        status_code: int,
        code: str,
        message: str,
        data: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.data = data

    @classmethod
    def unauthorized(cls, code: str, message: str) -> Self:
        return cls(status_code=401, code=code, message=message)

    @classmethod
    def forbidden(cls, code: str, message: str) -> Self:
        return cls(status_code=403, code=code, message=message)

    @classmethod
    def not_found(cls, code: str, message: str) -> Self:
        return cls(status_code=404, code=code, message=message)

    @classmethod
    def conflict(cls, code: str, message: str, *, data: dict[str, Any] | None = None) -> Self:
        return cls(status_code=409, code=code, message=message, data=data)

    @classmethod
    def precondition_failed(cls, code: str, message: str) -> Self:
        return cls(status_code=412, code=code, message=message)

    @classmethod
    def invalid(cls, code: str, message: str, *, data: dict[str, Any] | None = None) -> Self:
        return cls(status_code=422, code=code, message=message, data=data)

    @classmethod
    def unavailable(cls, code: str, message: str) -> Self:
        return cls(status_code=503, code=code, message=message)


def _error_response(
    request: Request,
    *,
    status_code: int,
    code: str,
    message: str,
    data: dict[str, Any] | None = None,
) -> JSONResponse:
    request_id = get_request_id(request)
    trace_id = get_trace_id(request)
    build_id = getattr(request.app.state, "build_id", None)
    envelope = make_envelope(
        code=code,
        message=message,
        request_id=request_id,
        trace_id=trace_id,
        data=data,
    )
    headers = {HEADER_REQUEST_ID: request_id}
    if trace_id:
        headers[HEADER_TRACE_ID] = trace_id
    if build_id:
        headers[HEADER_BUILD_ID] = str(build_id)
    log_http_event(request, status_code)
    return JSONResponse(
        status_code=status_code,
        content=envelope.model_dump(mode="json"),
        headers=headers,
    )


def register_exception_handlers(app: FastAPI) -> None:
    """Register unified ApiEnvelope exception handlers on the FastAPI app."""

    @app.exception_handler(AppError)
    async def handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        return _error_response(
            request,
            status_code=exc.status_code,
            code=exc.code,
            message=exc.message,
            data=exc.data,
        )

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_exception(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code_map = {
            400: "BAD_REQUEST",
            401: "AUTH_TOKEN_EXPIRED",
            403: "IAM_PERMISSION_DENIED",
            404: "NOT_FOUND",
            405: "METHOD_NOT_ALLOWED",
            409: "CONFLICT",
            412: "PRECONDITION_FAILED",
            422: "VALIDATION_ERROR",
            503: "SERVICE_NOT_READY",
        }
        code = code_map.get(exc.status_code, f"HTTP_{exc.status_code}")
        message = exc.detail if isinstance(exc.detail, str) else "Request failed"
        return _error_response(
            request,
            status_code=exc.status_code,
            code=code,
            message=message,
        )

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(
        request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        errors = [
            {
                "loc": [str(part) for part in err.get("loc", [])],
                "msg": str(err.get("msg", "Invalid input")),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors()
        ]
        return _error_response(
            request,
            status_code=422,
            code="VALIDATION_ERROR",
            message="Request validation failed",
            data={"errors": errors},
        )

    @app.exception_handler(Exception)
    async def handle_unexpected_error(request: Request, _exc: Exception) -> JSONResponse:
        return _error_response(
            request,
            status_code=500,
            code="INTERNAL_ERROR",
            message="Internal server error",
        )
