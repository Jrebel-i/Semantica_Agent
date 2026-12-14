"""Standard REST API response envelope and UTC time helpers."""

from datetime import UTC, datetime

from pydantic import BaseModel


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 Z."""
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class ApiEnvelope[T](BaseModel):
    """Unified JSON response envelope required by Contracts §1.4."""

    code: str
    message: str
    request_id: str
    trace_id: str | None = None
    data: T | None = None


class PaginatedData[T](BaseModel):
    """Standard paginated payload nested inside ApiEnvelope.data."""

    items: list[T]
    page: int
    page_size: int
    total: int
    total_pages: int


def make_envelope[T](
    *,
    code: str,
    message: str,
    request_id: str,
    trace_id: str | None = None,
    data: T | None = None,
) -> ApiEnvelope[T]:
    """Construct an ApiEnvelope instance."""
    return ApiEnvelope(
        code=code,
        message=message,
        request_id=request_id,
        trace_id=trace_id,
        data=data,
    )
