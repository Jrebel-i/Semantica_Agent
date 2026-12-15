"""Private message corrections and the permission-scoped source queue."""

from fastapi import APIRouter, Query, Request
from sqlalchemy import func, select

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, get_trace_id, resolve_project_scope
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.chat.models import ChatEvent, ChatRun, ChatSession
from semantica_agent.modules.iam.authz import require_permission

from .feedback import (
    Channel,
    Correction,
    Feedback,
    FeedbackItem,
    FeedbackPage,
    FeedbackReceipt,
    Retry,
    checked,
    enqueue,
    invalid,
    item,
    project_lock,
    record,
)
from .router import _require_actor

router = APIRouter(tags=["distillation"])
ROOT = "/api/v1/distillation/{project_id}/{channel}/items"


def reply(request, data):
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


def missing():
    return AppError(status_code=404, code="FEEDBACK_NOT_FOUND", message="未找到对应来源")


@router.post("/api/v1/chat/sessions/{session_id}/corrections")
def correct(
    request: Request, session_id: str, payload: Correction, project_id: str | None = None
) -> ApiEnvelope[FeedbackReceipt]:
    uid = _require_actor(request).user.user_id
    pid = resolve_project_scope(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        chat = db.scalar(
            select(ChatSession)
            .where(ChatSession.session_id == session_id, ChatSession.owner_user_id == uid)
            .with_for_update()
        )
        if not chat or (pid and pid != chat.project_id):
            raise missing()
        project = project_lock(db, chat.project_id, uid, "ask:chat")
        run = db.scalar(
            select(ChatRun).where(
                ChatRun.user_id == uid,
                ChatRun.project_id == chat.project_id,
                ChatRun.session_id == session_id,
                ChatRun.message_id == payload.message_id,
                ChatRun.status == "completed",
                ChatRun.is_evaluation.is_(False),
            )
        )
        if not run:
            raise missing()
        if payload.target_entity_ref:
            results = db.scalars(
                select(ChatEvent.payload).where(
                    ChatEvent.run_id == run.run_id, ChatEvent.event == "tool.result"
                )
            )
            if not any(
                c["ref"] == payload.target_entity_ref
                for result in results
                for c in result.get("citations", [])
                if c["zone"] == "C"
            ):
                raise invalid()
        row = record(
            db,
            project=project,
            uid=uid,
            channel="correction",
            ref=run.message_id,
            release=run.release_id,
            backend=run.backend,
            question=run.content,
            target=payload.target_entity_ref,
            reason=payload.reason,
            expected=payload.expected_definition,
        )
        return reply(
            request,
            FeedbackReceipt(item_id=row.item_id, channel=row.channel, auto_draft_triggered=True),
        )


def authorized(request, project_id):
    actor = _require_actor(request)
    require_permission(actor, "distill:manage", project_id=project_id)
    if resolve_project_scope(request, None) not in (None, project_id):
        raise missing()
    return actor


def queue(pid, channel):
    return select(Feedback).where(Feedback.project_id == pid, Feedback.channel == channel)


@router.get(ROOT)
def list_sources(
    request: Request,
    project_id: str,
    channel: Channel,
    keyword: str = Query("", max_length=120),
    status: str | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[FeedbackPage]:
    authorized(request, project_id)
    query = queue(project_id, channel)
    if status:
        query = query.where(Feedback.status == status)
    if keyword.strip():
        query = query.where(
            Feedback.details["question"].as_string().contains(keyword.strip(), autoescape=True)
            | Feedback.item_id.contains(keyword.strip(), autoescape=True)
        )
    with create_session_factory(request.app.state.engine)() as db:
        total = db.scalar(select(func.count()).select_from(query.subquery()))
        rows = db.scalars(
            query.order_by(Feedback.created_at.desc(), Feedback.item_id).limit(limit).offset(offset)
        )
        return reply(
            request,
            FeedbackPage(
                items=[item(row, detail=False) for row in rows],
                total=total,
                page=offset // limit + 1,
                page_size=limit,
                total_pages=(total + limit - 1) // limit,
            ),
        )


@router.get(ROOT + "/{item_id}")
def detail(
    request: Request, project_id: str, channel: Channel, item_id: str
) -> ApiEnvelope[FeedbackItem]:
    authorized(request, project_id)
    with create_session_factory(request.app.state.engine)() as db:
        row = db.scalar(queue(project_id, channel).where(Feedback.item_id == item_id))
        if not row:
            raise missing()
        return reply(request, item(row))


@router.post(ROOT + "/{item_id}/retry")
def retry(
    request: Request, project_id: str, channel: Channel, item_id: str, payload: Retry
) -> ApiEnvelope[FeedbackItem]:
    actor = authorized(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        project_lock(db, project_id, actor.user.user_id, "distill:manage")
        require_permission(actor, "ask:chat", project_id=project_id)
        row = db.scalar(
            queue(project_id, channel).where(Feedback.item_id == item_id).with_for_update()
        )
        if not row:
            raise missing()
        if row.status == "open" or row.details["proposal_id"]:
            raise AppError(
                status_code=409, code="FEEDBACK_BUSY", message="当前任务已入队或已有草稿"
            )
        hint = payload.expert_hint.strip()
        row.details = dict(row.details, expert_hint=checked(hint) if hint else "")
        enqueue(db, row, actor.user.user_id, retry=True)
        return reply(request, item(row))
