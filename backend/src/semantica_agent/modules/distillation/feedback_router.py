"""Private message corrections and the permission-scoped source queue."""

from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel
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
    Mention,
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
    from semantica_agent.modules.builds.delivery import revision_delivery
    from semantica_agent.modules.builds.models import CurrentRelease, Rollback
    from semantica_agent.modules.iam.usecases import _as_utc

    from .models import DistillationProposal

    adoption = mention.personal_disposition or "undecided"
    release = mention.adopted_release_id
    pid = row.project_id
    proposal_id = (
        mention.fields.get("approved_proposal_id")
        or mention.fields.get("reviewed_proposal_id")
        or row.details.get("proposal_id")
    )
    approved_revision = mention.fields.get(
        "approved_revision", mention.fields.get("reviewed_revision")
    )
    proposal = db.get(DistillationProposal, proposal_id) if proposal_id else None
    if proposal and proposal.project_id != pid:
        raise missing()
    status = "in_review" if proposal else "submitted"
    if adoption in ("unrelated", "rejected"):
        status = "not_adopted"
        release = None
    elif adoption in ("accepted", "partially_accepted"):
        if (
            proposal
            and proposal.approved_revision == approved_revision
            and proposal.approved_revision
        ):
            commit_sha = proposal.committed_sha
            if proposal.commit_status == "evidence_only":
                from .models import DistillationRevision

                commit_sha = db.scalar(
                    select(DistillationRevision.base_c_commit).filter_by(
                        project_id=pid,
                        proposal_id=proposal.proposal_id,
                        revision=proposal.approved_revision,
                    )
                )
            delivery = revision_delivery(
                db,
                pid,
                proposal.build_job_id or proposal.commit_job_id,
                commit_sha,
                b_version=None,
                affected=[],
            )
            release = (
                release
                or delivery.published_release
                or (delivery.current_release if delivery.effective else None)
            )
            if release and not mention.adopted_release_id:
                from sqlalchemy import update

                db.execute(
                    update(Mention)
                    .where(
                        Mention.fingerprint == mention.fingerprint,
                        Mention.adopted_release_id.is_(None),
                        Mention.personal_disposition == adoption,
                        Mention.fields == mention.fields
                        if db.get_bind().dialect.name == "sqlite"
                        else Mention.fields["approved_revision"].as_integer() == approved_revision,
                    )
                    .values(adopted_release_id=release)
                    .execution_options(synchronize_session=False)
                )
            if delivery.effective:
                status = "adopted_effective"
            elif delivery.waiting_reason == "release_rolled_back":
                status = "rolled_back"
            elif delivery.waiting_reason == "release_superseded":
                status = "superseded"
        elif release:
            current = db.get(CurrentRelease, pid)
            if current and current.release_id == release:
                status = "adopted_effective"
            elif current and db.scalar(
                select(Rollback.rollback_id).filter_by(
                    project_id=pid, previous=release, target=current.release_id
                )
            ):
                status = "rolled_back"
            else:
                status = "superseded"
        elif proposal and proposal.current_revision != approved_revision:
            status = "superseded"
    elif proposal and proposal.committed_sha:
        delivery = revision_delivery(
            db,
            pid,
            proposal.build_job_id or proposal.commit_job_id,
            proposal.committed_sha,
            b_version=None,
            affected=[],
        )
        if delivery.effective:
            status = "topic_updated"
    return dict(
        receipt_id=mention.receipt_id or mention.fingerprint,
        message_id=mention.source_ref,
        item_id=row.item_id,
        target_entity_ref=mention.fields.get("target_entity_ref") or None,
        registration_kind=mention.registration_kind or "created",
        adoption=adoption,
        status=status,
        adopted_release_id=release,
        created_at=_as_utc(mention.created_at),
        updated_at=max(_as_utc(mention.created_at), _as_utc(proposal.updated_at))
        if proposal
        else _as_utc(mention.created_at),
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
