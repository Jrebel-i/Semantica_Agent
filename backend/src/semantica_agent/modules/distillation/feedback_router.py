"""Private message corrections and the permission-scoped source queue."""

from fastapi import APIRouter, Query, Request
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    reply,
    resolve_project_scope,
)
from semantica_agent.db.engine import create_session_factory, database_session, scalar_page
from semantica_agent.modules.chat.journal import frames
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.dependencies import require_actor

from .feedback import (
    Channel,
    Correction,
    Feedback,
    FeedbackItem,
    FeedbackPage,
    FeedbackReceipt,
    Retry,
    checked,
    digest,
    enqueue,
    invalid,
    item,
    project_lock,
    register,
)

router = APIRouter(tags=["distillation"])
ROOT = "/api/v1/distillation/{project_id}/{channel}/items"


def missing():
    return AppError.not_found("FEEDBACK_NOT_FOUND", "未找到对应来源")


@router.post("/api/v1/chat/sessions/{session_id}/corrections")
def correct(
    request: Request, session_id: str, payload: Correction, project_id: str | None = None
) -> ApiEnvelope[FeedbackReceipt]:
    uid = require_actor(request, view="platform").user.user_id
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
            if not any(
                c["ref"] == payload.target_entity_ref and c.get("release_id") == run.release_id
                for event in frames(db, run, 0, settings=request.app.state.settings)
                if event.event == "tool.result"
                for c in event.data.get("citations", [])
                if c["zone"] == "C"
            ):
                raise invalid()
        scope_version = None
        try:
            question = checked(run.content, multiline=True)
            if "[已脱敏]" in question:
                scope_version = digest(run.message_id, run.run_id)
        except AppError:
            # The reporter cannot edit the original turn. Never copy unsafe excerpts.
            question = "原问题已脱敏，请根据纠错说明核对。"
            scope_version = digest(run.message_id, run.run_id)
        _, receipt = register(
            db,
            project=project,
            uid=uid,
            channel="correction",
            ref=run.message_id,
            release=run.release_id,
            backend=run.backend,
            question=question,
            original_question=run.content,
            scope_version=scope_version,
            target=payload.target_entity_ref,
            reason=payload.reason,
            expected=payload.expected_definition,
        )
        return reply(request, receipt)


def authorized(request, project_id):
    actor = require_actor(request)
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
    with database_session(request.app.state.engine) as db:
        query = query.order_by(Feedback.created_at.desc(), Feedback.item_id)
        total, rows = scalar_page(db, query, offset, limit)
        items = [item(row, detail=False) for row in rows]
        return reply(request, FeedbackPage.page_of(items, total, offset // limit + 1, limit))


@router.get(ROOT + "/{item_id}")
def detail(
    request: Request, project_id: str, channel: Channel, item_id: str
) -> ApiEnvelope[FeedbackItem]:
    authorized(request, project_id)
    with database_session(request.app.state.engine) as db:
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
            raise AppError.conflict("FEEDBACK_BUSY", "当前任务已入队或已有草稿")
        hint = payload.expert_hint.strip()
        row.details = dict(row.details, expert_hint=checked(hint) if hint else "")
        enqueue(db, row, actor.user.user_id, retry=True)
        return reply(request, item(row))
