"""Private message corrections and the permission-scoped source queue."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
from sqlalchemy import case, func, select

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

from . import feedback_receipts
from .feedback import (
    INTERACTION_LABEL,
    Channel,
    Correction,
    Feedback,
    FeedbackItem,
    FeedbackPage,
    FeedbackReceipt,
    Mention,
    Retry,
    checked,
    digest,
    enqueue,
    invalid,
    is_traditional_gap,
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
        chat_pid = db.scalar(
            select(ChatSession.project_id).filter_by(session_id=session_id, owner_user_id=uid)
        )
        if not chat_pid or (pid and pid != chat_pid):
            raise missing()
        project = project_lock(db, chat_pid, uid, "ask:chat")
        chat = db.scalar(
            select(ChatSession)
            .where(
                ChatSession.session_id == session_id,
                ChatSession.owner_user_id == uid,
                ChatSession.project_id == chat_pid,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if not chat:
            raise missing()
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


class PersonalCorrection(BaseModel):
    receipt_id: str
    message_id: str
    item_id: str
    target_entity_ref: str | None
    registration_kind: Literal["created", "merged", "replayed"]
    adoption: Literal["undecided", "accepted", "partially_accepted", "rejected", "unrelated"]
    status: Literal[
        "submitted",
        "in_review",
        "adopted_effective",
        "topic_updated",
        "not_adopted",
        "rolled_back",
        "superseded",
    ]
    adopted_release_id: str | None
    created_at: datetime
    updated_at: datetime


class PersonalCorrectionsData(BaseModel):
    items: list[PersonalCorrection]


def _personal_receipt(db, mention, row):
    receipt = feedback_receipts.compute_personal_receipt(db, mention, row)
    # Web preserves its historical lazy snapshot. MCP never calls this write path.
    feedback_receipts.snapshot_adopted_release(
        db,
        mention,
        receipt["adopted_release_id"],
        adoption=receipt["adoption"],
        approved_revision=mention.fields.get(
            "approved_revision", mention.fields.get("reviewed_revision")
        ),
    )
    return PersonalCorrection(
        **receipt,
        message_id=mention.source_ref,
        registration_kind=mention.registration_kind or "created",
    )


@router.get("/api/v1/chat/sessions/{session_id}/corrections")
def corrections(
    request: Request,
    session_id: str,
    message_ids: Annotated[list[str] | None, Query()] = None,
    project_id: str | None = None,
) -> ApiEnvelope[PersonalCorrectionsData]:
    actor = require_actor(request)
    uid = actor.user.user_id
    scope = resolve_project_scope(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        pid = db.scalar(
            select(ChatSession.project_id).filter_by(session_id=session_id, owner_user_id=uid)
        )
        if not pid or (scope and pid != scope):
            raise missing()
        require_permission(actor, "ask:chat", project_id=pid)
        stmt = (
            select(Mention, Feedback)
            .join(Feedback)
            .where(
                Feedback.project_id == pid,
                Feedback.channel == "correction",
                Mention.user_id == uid,
                ~Mention.source_ref.startswith("mcp_corr:", autoescape=True),
                Mention.source_ref.in_(
                    select(ChatRun.message_id).filter_by(
                        session_id=session_id,
                        project_id=pid,
                        user_id=uid,
                        status="completed",
                        is_evaluation=False,
                    )
                ),
            )
            .order_by(Mention.created_at, Mention.fingerprint)
        )
        if message_ids is not None:
            ids = {mid for group in message_ids for mid in group.split(",")}
            if len(ids) > 200:
                raise invalid()
            stmt = stmt.where(Mention.source_ref.in_(ids))
        return reply(
            request,
            PersonalCorrectionsData(
                items=[_personal_receipt(db, m, row) for m, row in db.execute(stmt)]
            ),
        )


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
    source_kind: Literal["mcp_supplement", "mcp_gap", "web_gap"] | None = None,
    offset: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
) -> ApiEnvelope[FeedbackPage]:
    authorized(request, project_id)
    query = queue(project_id, channel)
    if source_kind:
        if channel != "gaps":
            raise invalid()
        query = query.where(Feedback.details["source_kind"].as_string() == source_kind)
    if status:
        query = query.where(Feedback.status == status)
    if keyword.strip():
        question = Feedback.details["question"].as_string()
        if channel == "conversation":
            # Keyword matches must not reveal private text hidden by the item projection.
            legacy = (Feedback.details["source_kind"].as_string() == "interaction") & (
                func.coalesce(Feedback.details["trace_id"].as_string(), "") == ""
            )
            question = case((legacy, INTERACTION_LABEL), else_=question)
        query = query.where(
            question.contains(keyword.strip(), autoescape=True)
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
        if row.status == "closed":
            raise AppError.conflict("FEEDBACK_CLOSED", "该反馈已关闭")
        if row.status == "open" or row.details["proposal_id"]:
            raise AppError.conflict("FEEDBACK_BUSY", "当前任务已入队或已有草稿")
        hint = payload.expert_hint.strip()
        gap = is_traditional_gap(channel, row.details)
        if gap and not hint:
            raise AppError.invalid("GAP_HINT_REQUIRED", "请补充业务口径或核对依据后再起草")
        row.details = dict(row.details, expert_hint=checked(hint, multiline=gap) if hint else "")
        if gap:
            row.details.update(requires_manual_review=True, remaining=[])
        enqueue(db, row, actor.user.user_id, retry=True)
        return reply(request, item(row))
