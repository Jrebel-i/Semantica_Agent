"""Platform-only event projection. Never export session, reason or free text."""

import csv
from datetime import datetime
from io import StringIO
from typing import Annotated, Literal

from fastapi import Depends, Query, Request, Response
from pydantic import BaseModel
from sqlalchemy import func, or_, select

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, get_trace_id, request_digest
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import AuthAuditLog as Log
from semantica_agent.modules.iam.usecases import _as_utc, _record_audit, _utc_now

Category = Literal["query", "iam"]
Key = Annotated[str | None, Query(min_length=1, max_length=64)]
EXPORT_LIMIT = 10000


class AuditEvent(BaseModel):
    audit_id: str
    category: Category
    action: str
    outcome: str
    request_id: str
    created_at: datetime
    actor_user_id: str | None
    project_id: str | None
    target_id: str | None
    release_id: str | None


class AuditPage(BaseModel):
    items: list[AuditEvent]
    cutoff: str
    total_pages: int
    total: int
    page: int
    page_size: int
    traces_dropped: int


def _scope(
    request: Request,
    request_id: Key = None,
    category: Category | None = None,
    actor_user_id: Key = None,
    project_id: Key = None,
    action: Key = None,
    outcome: Key = None,
    target_id: Key = None,
    keyword: Key = None,
    cutoff: Key = None,
):
    from .router import _require_actor

    actor = _require_actor(request)
    require_permission(actor, "admin:platform")
    filters = {
        Log.category: category,
        Log.actor_user_id: actor_user_id,
        Log.project_id: project_id,
        Log.action: action,
        Log.outcome: outcome,
        Log.target_id: target_id,
    }
    conditions = [column == value for column, value in filters.items() if value is not None]
    if request_id:
        keys = [request_id, request_digest(request_id)]
        conditions.append(or_(Log.request_id.in_(keys), Log.legacy_key.in_(keys)))
    conditions.append(Log.category.in_(("query", "iam")))
    if keyword:
        conditions.append(
            or_(
                *(
                    func.lower(column).contains(keyword.lower(), autoescape=True)
                    for column in (
                        *filters,
                        func.coalesce(Log.legacy_key, Log.request_id),
                        Log.audit_id,
                        Log.release_id,
                    )
                )
            )
        )
    until, expected = _utc_now(), None
    if cutoff:
        try:
            stamp, amount = cutoff.rsplit("/", 1)
            until = datetime.fromisoformat(stamp)
            expected = int(amount)
            if until.tzinfo is None or expected < 0:
                raise ValueError
            until = _as_utc(until)
        except (ValueError, OverflowError) as exc:
            raise AppError(
                status_code=422, code="AUDIT_CUTOFF_INVALID", message="无效截止位置"
            ) from exc
    conditions.append(Log.created_at <= until)
    return actor.user.user_id, conditions, until, expected


def _snapshot(db, conditions, expected):
    # Bind count and results to one read snapshot. A late commit with a backdated
    # event invalidates the page instead of silently shifting the next offset.
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN")
    else:
        db.connection().exec_driver_sql("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
    total = db.scalar(select(func.count()).select_from(Log).where(*conditions))
    if expected is not None and expected != total:
        raise AppError(
            status_code=409, code="AUDIT_SNAPSHOT_CHANGED", message="审计记录已变化，请重新查询"
        )
    return total


Scope = Annotated[tuple, Depends(_scope)]


def _events(db, conditions, offset, limit):
    stmt = (
        select(
            *(getattr(Log, k) for k in AuditEvent.model_fields if k != "request_id"),
            func.coalesce(Log.legacy_key, Log.request_id).label("request_id"),
        )
        .where(*conditions)
        .order_by(Log.created_at.desc(), Log.audit_id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [
        AuditEvent(**dict(r, created_at=_as_utc(r.created_at))) for r in db.execute(stmt).mappings()
    ]


def ledger(
    request: Request,
    response: Response,
    scope: Scope,
    page: Annotated[int, Query(ge=1, le=2147483647)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
) -> ApiEnvelope[AuditPage]:
    state = request.app.state
    _, conditions, until, expected = scope
    with create_session_factory(state.engine)() as db:
        total = _snapshot(db, conditions, expected)
        items = _events(db, conditions, (page - 1) * page_size, page_size)
    response.headers["Cache-Control"] = "no-store"
    return make_envelope(
        code="OK",
        message="audit_logs",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=AuditPage(
            items=items,
            total=total,
            total_pages=(total + page_size - 1) // page_size,
            cutoff=f"{until.isoformat()}/{total}",
            page=page,
            page_size=page_size,
            traces_dropped=getattr(getattr(state, "traces", None), "dropped", 0),
        ),
    )


def _safe(value):
    if value and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def ledger_export(request: Request, scope: Scope) -> Response:
    uid, conditions, _, expected = scope
    with create_session_factory(request.app.state.engine).begin() as db:
        _snapshot(db, conditions, expected)
        rows = _events(db, conditions, 0, EXPORT_LIMIT + 1)
        if len(rows) > EXPORT_LIMIT:
            raise AppError(
                status_code=422,
                code="AUDIT_EXPORT_LIMIT",
                message="审计导出超过一万行，请缩小筛选范围",
            )
        stream = StringIO()
        writer = csv.writer(stream)
        writer.writerow(AuditEvent.model_fields)
        for event in rows:
            writer.writerow([_safe(v) for v in event.model_dump(mode="json").values()])
        _record_audit(
            db,
            action="audit_export",
            outcome="prepared",
            request_id=get_request_id(request),
            actor_user_id=uid,
            target_id="audit_logs",
            now=_utc_now(),
        )
    return Response(
        stream.getvalue().encode("utf-8-sig"),
        media_type="text/csv",
        headers={
            "Cache-Control": "no-store",
            "Content-Disposition": 'attachment; filename="audit-logs.csv"',
        },
    )
