"""S12 successful ticket endpoints."""

from contextlib import contextmanager
from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.request_context import reply, resolve_project_scope
from semantica_agent.db.engine import (
    begin_read_snapshot,
    create_session_factory,
    database_session,
    scalar_page,
)
from semantica_agent.modules.iam.dependencies import require_actor

from .models import Ticket, TicketItem, TicketReceipt, Transfer
from .tickets import authorize, missing, review, vote

router = APIRouter(tags=["tickets"])
ROOT = "/api/v1/tickets/{project_id}"
ITEM = ROOT + "/{ticket_id}"


def _uid(request, pid=None):
    actor = require_actor(request)
    if pid and resolve_project_scope(request, request.query_params.get("project_id")) not in (
        None,
        pid,
    ):
        raise missing()
    return actor.user.user_id


@contextmanager
def _list_snapshot(request: Request, project_id: str):
    """Authorize and read count, page and related metadata against one snapshot."""
    uid = _uid(request, project_id)
    with database_session(request.app.state.engine) as db:
        begin_read_snapshot(db)
        authorize(db, uid, project_id, "eval:manage", write=False)
        yield db, uid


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
        return reply(request, TicketReceipt.model_validate(row))


@router.get(ROOT)
def list_tickets(
    request: Request,
    project_id: str,
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
    keyword: str = Query("", max_length=160),
    status: Literal["pending", "approved", "removed", "in_eval", "pending_eval"] | None = None,
) -> ApiEnvelope[PaginatedData[TicketItem]]:
    with _list_snapshot(request, project_id) as (db, _):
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
        query = query.order_by(Ticket.created_at.desc(), Ticket.ticket_id)
        total, rows = scalar_page(db, query, (page - 1) * page_size, page_size)
        items = [TicketItem.model_validate(r) for r in rows]
        return reply(request, PaginatedData[TicketItem].page_of(items, total, page, page_size))


def _change(request, pid, key, action):
    uid = _uid(request, pid)
    with create_session_factory(request.app.state.engine).begin() as db:
        return reply(request, TicketItem.model_validate(review(db, uid, pid, key, action)))


@router.post(ITEM + "/approve")
def approve_ticket(request: Request, project_id: str, ticket_id: str) -> ApiEnvelope[TicketItem]:
    return _change(request, project_id, ticket_id, "approve")


@router.post(ITEM + "/promote-to-eval")
def promote_ticket(request: Request, project_id: str, ticket_id: str) -> ApiEnvelope[TicketItem]:
    return _change(request, project_id, ticket_id, "evaluation")


class EvolutionSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_entity_ref: str = Field(default="", max_length=160)


class EvolutionReceipt(BaseModel):
    ticket_id: str
    evolution_id: str
    feedback_id: str


@router.post(ITEM + "/evolution")
def transfer_ticket(
    request: Request, project_id: str, ticket_id: str, payload: EvolutionSelection | None = None
) -> ApiEnvelope[EvolutionReceipt]:
    uid = _uid(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        row = review(
            db,
            uid,
            project_id,
            ticket_id,
            "evolution",
            target=payload.target_entity_ref if payload else "",
        )
        db.flush()
        transfer = db.get(Transfer, row.evolution_id)
        return reply(
            request,
            EvolutionReceipt(
                ticket_id=ticket_id, evolution_id=row.evolution_id, feedback_id=transfer.feedback_id
            ),
        )


@router.post(ITEM + "/send-to-evolution")
def evolve_ticket(request: Request, project_id: str, ticket_id: str) -> ApiEnvelope[TicketItem]:
    return _change(request, project_id, ticket_id, "evolution")


@router.delete(ITEM)
def remove_ticket(request: Request, project_id: str, ticket_id: str) -> ApiEnvelope[TicketItem]:
    return _change(request, project_id, ticket_id, "remove")
