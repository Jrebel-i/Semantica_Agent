"""Standard REST API response envelope and UTC time helpers."""

from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Self

from pydantic import BaseModel


def strip_text(value: object) -> object:
    """Trim a selected request field before validation without coercing other types."""
    return value.strip() if isinstance(value, str) else value


def as_utc(dt: datetime) -> datetime:
    """SQLite returns naive timestamps for values stored in UTC."""
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def utc_now(now: datetime | None = None) -> datetime:
    return datetime.now(UTC) if now is None else as_utc(now)


def format_utc(dt: datetime) -> str:
    return as_utc(dt).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted as ISO-8601 Z."""
    return format_utc(utc_now())


def page_count(total: int, page_size: int) -> int:
    """Exact page count for a nonnegative total and a positive page size."""
    return (total + page_size - 1) // page_size


def page_window[T](rows: Iterable[T], start: int, size: int) -> tuple[int, list[T]]:
    """Count a filtered stream in order, retaining only the requested slice."""
    total, end = 0, start + size
    items = []
    for total, row in enumerate(rows, 1):
        if start < total <= end:
            items.append(row)
    return total, items


def project_row[T: BaseModel](model: type[T], row: object, /, **computed: object) -> T:
    """Read only declared response fields and validate computed overrides with the rest."""
    if unknown := computed.keys() - model.model_fields.keys():
        raise TypeError(f"Unknown fields for {model.__name__}: {sorted(unknown)}")
    return model.model_validate(
        {k: computed[k] if k in computed else getattr(row, k) for k in model.model_fields}
    )


class ApiEnvelope[T](BaseModel):
    """Unified JSON response envelope required by Contracts §1.4."""

    code: str
    message: str
    request_id: str
    trace_id: str | None = None
    data: T | None = None


class PageModel[T](BaseModel):
    """Construct pages without changing each response model's field order."""

    @classmethod
    def page_of(
        cls, items: list[T], total: int, page: int, page_size: int, **extra: object
    ) -> Self:
        """Keep the requested page and filtered total, including beyond the last page."""
        return cls(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=page_count(total, page_size),
            **extra,
        )


class PaginatedData[T](PageModel[T]):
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
