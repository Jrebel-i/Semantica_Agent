"""S12 successful ticket endpoints."""

from typing import Literal

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, select

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
    resolve_project_scope,
)
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import resolve_authenticated_session

from .models import Ticket, TicketItem, TicketReceipt
from .tickets import authorize, missing, review, vote

router = APIRouter(tags=["tickets"])
ROOT = "/api/v1/tickets/{project_id}"
ITEM = ROOT + "/{ticket_id}"


def _uid(request, pid=None):
    state = request.app.state
    actor = resolve_authenticated_session(
        state.engine, state.settings, extract_bearer_token(request)
    )
    if pid and resolve_project_scope(request, request.query_params.get("project_id")) not in (
        None,
        pid,
    ):
        raise missing()
    return actor.user.user_id


def _reply(request, data):
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post("/api/v1/chat/sessions/{session_id}/messages/{message_id}/upvote-ticket")
def upvote(
    request: Request, session_id: str, message_id: str, project_id: str | None = None
) -> ApiEnvelope[TicketReceipt]:
    uid = _uid(request)
    with create_session_factory(request.app.state.engine).begin() as db:
        row = vote(
            db,
            uid,
            session_id,
            message_id,
            resolve_project_scope(request, project_id),
            settings=request.app.state.settings,
        )
        return _reply(request, TicketReceipt.model_validate(row))


@router.get(ROOT)
def list_tickets(
    request: Request,
    project_id: str,
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
    keyword: str = Query("", max_length=160),
    status: Literal["pending", "approved", "removed", "in_eval", "pending_eval"] | None = None,
) -> ApiEnvelope[PaginatedData[TicketItem]]:
    uid = _uid(request, project_id)
    with create_session_factory(request.app.state.engine)() as db:
        authorize(db, uid, project_id, "eval:manage", write=False)
        query = select(Ticket).where(Ticket.project_id == project_id)
        if status == "in_eval":
            query = query.where(Ticket.case_id.is_not(None))
        elif status == "pending_eval":
            query = query.where(Ticket.case_id.is_(None), Ticket.status != "removed")
        elif status:
            query = query.where(Ticket.status == status)
        if keyword.strip():
            query = query.where(
                Ticket.question.contains(keyword.strip(), autoescape=True)
                | Ticket.ticket_id.contains(keyword.strip(), autoescape=True)
            )
        total = db.scalar(select(func.count()).select_from(query.subquery()))
        rows = db.scalars(
            query.order_by(Ticket.created_at.desc(), Ticket.ticket_id)
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        return _reply(
            request,
            PaginatedData(
                items=[TicketItem.model_validate(r) for r in rows],
                page=page,
                page_size=page_size,
                total=total,
                total_pages=(total + page_size - 1) // page_size,
            ),
        )


def _change(request, pid, key, action):
    uid = _uid(request, pid)
    with create_session_factory(request.app.state.engine).begin() as db:
        return _reply(request, TicketItem.model_validate(review(db, uid, pid, key, action)))


@router.post(ITEM + "/approve")
def approve_ticket(request: Request, project_id: str, ticket_id: str) -> ApiEnvelope[TicketItem]:
    return _change(request, project_id, ticket_id, "approve")


@router.post(ITEM + "/promote-to-eval")
def promote_ticket(request: Request, project_id: str, ticket_id: str) -> ApiEnvelope[TicketItem]:
    return _change(request, project_id, ticket_id, "evaluation")


@router.post(ITEM + "/send-to-evolution")
def evolve_ticket(request: Request, project_id: str, ticket_id: str) -> ApiEnvelope[TicketItem]:
    return _change(request, project_id, ticket_id, "evolution")


@router.delete(ITEM)
def remove_ticket(request: Request, project_id: str, ticket_id: str) -> ApiEnvelope[TicketItem]:
    return _change(request, project_id, ticket_id, "remove")
