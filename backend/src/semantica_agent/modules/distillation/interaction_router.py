"""Audited project administrator access to turn bodies."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import select
from sqlalchemy.orm import load_only

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, as_utc, utc_now
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, reply
from semantica_agent.db.engine import create_session_factory, scalar_page
from semantica_agent.modules.iam.usecases import _record_audit
from semantica_agent.modules.projects.pg_scope import evolution_read_scope

from .feedback_router import authorized
from .interaction_traces import InteractionTrace, bind_trace_scope, purge_expired_traces

router = APIRouter(prefix="/traces")


class TraceSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    trace_id: str
    source: Literal["web", "external"]
    turn_id: str
    version: int
    complete: bool
    release_id: str | None
    completed_at: datetime | None
    expires_at: datetime

    @field_validator("completed_at", "expires_at")
    @classmethod
    def timestamp(cls, value):
        return as_utc(value) if value else None


class TraceAttempt(BaseModel):
    status: str
    verified_status: str | None
    sql: str | None
    version: str | None = None
    query_exec_id: str | None = None


class TraceDetail(TraceSummary):
    question: str | None
    answer: str | None
    sql_attempts: list[TraceAttempt] | None
    references_json: list[str]
    session_id: str


def _audit(db, request, project_id, uid, trace_id=None):
    _record_audit(
        db,
        action="interaction_trace_read" if trace_id else "interaction_trace_list",
        outcome="succeeded",
        request_id=get_request_id(request),
        now=utc_now(),
        actor_user_id=uid,
        project_id=project_id,
        target_id=trace_id,
    )


@router.get("")
def list_traces(
    request: Request,
    response: Response,
    project_id: str,
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[PaginatedData[TraceSummary]]:
    uid = authorized(request, project_id).user.user_id
    response.headers["Cache-Control"] = "private, no-store"
    with create_session_factory(request.app.state.engine).begin() as db:
        with evolution_read_scope(
            db, project_id=project_id, actor_user_id=uid, permission="distill:manage"
        ):
            bind_trace_scope(db, project_id, mode="review")
            query = (
                select(InteractionTrace)
                .options(
                    load_only(*(getattr(InteractionTrace, k) for k in TraceSummary.model_fields))
                )
                .where(
                    InteractionTrace.project_id == project_id,
                    InteractionTrace.expires_at > utc_now(),
                )
                .order_by(
                    InteractionTrace.completed_at.desc().nulls_last(),
                    InteractionTrace.trace_id.desc(),
                )
            )
            total, rows = scalar_page(db, query, (page - 1) * page_size, page_size)
            items = [TraceSummary.model_validate(row) for row in rows]
        purge_expired_traces(db, project_id)
        _audit(db, request, project_id, uid)
        return reply(request, PaginatedData[TraceSummary].page_of(items, total, page, page_size))


@router.get("/{trace_id}")
def trace_detail(
    request: Request, response: Response, project_id: str, trace_id: str
) -> ApiEnvelope[TraceDetail]:
    uid = authorized(request, project_id).user.user_id
    response.headers["Cache-Control"] = "private, no-store"
    with create_session_factory(request.app.state.engine).begin() as db:
        with evolution_read_scope(
            db, project_id=project_id, actor_user_id=uid, permission="distill:manage"
        ):
            bind_trace_scope(db, project_id, mode="review")
            row = db.scalar(
                select(InteractionTrace)
                .filter_by(project_id=project_id, trace_id=trace_id)
                .where(InteractionTrace.expires_at > utc_now())
            )
            if not row:
                raise AppError.not_found("TRACE_NOT_FOUND", "未找到记录或记录已到期")
            detail = TraceDetail.model_validate(row)
        _audit(db, request, project_id, uid, trace_id)
        return reply(request, detail)
