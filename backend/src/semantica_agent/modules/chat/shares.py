"""Only a deliberate, separate summary is shared. No projection of private event bodies."""

import hmac
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy import DateTime, ForeignKey, String, select
from sqlalchemy.orm import Mapped, load_only, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project

from . import journal, share_preview
from .models import ChatRun, ChatSession, SharedSummary, ShareItem


class ChatShare(Base):
    __tablename__ = "chat_shares"
    share_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("chat_runs.run_id", ondelete="CASCADE"), index=True
    )
    question_summary: Mapped[str] = mapped_column(String(160))
    answer_summary: Mapped[str] = mapped_column(String(400))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def unavailable():
    return AppError.not_found("CHAT_SHARE_UNAVAILABLE", "分享不存在或已失效")


def _source(db, chat, message_id):
    source = db.scalar(
        select(ChatRun).where(
            ChatRun.message_id == message_id,
            ChatRun.session_id == chat.session_id,
            ChatRun.user_id == chat.owner_user_id,
            ChatRun.project_id == chat.project_id,
            ChatRun.status == "completed",
            ChatRun.is_evaluation.is_(False),
        )
    )
    if not source or chat.lifecycle != "active":
        raise unavailable()
    return source


def preview(db, chat, message_id, settings):
    return share_preview.generate(db, _source(db, chat, message_id), settings)


def create(db, chat, payload, settings):
    run = _source(db, chat, payload.message_id)
    try:
        item = share_preview.generate(db, run, settings)
    except AppError as error:
        if error.code != "CHAT_SHARE_UNSAFE":
            raise
        item = None
    if not item or not _share_visible(db, run, {}) or not hmac.compare_digest(
        item.preview_digest.encode(), payload.preview_digest.encode()
    ):
        raise AppError.conflict("CHAT_SHARE_PREVIEW_STALE", "分享内容已变化，请重新核对预览")
    now = _utc_now()
    db.add(
        ChatShare(
            share_id=uuid4().hex,
            run_id=run.run_id,
            question_summary=item.question_summary,
            answer_summary=item.answer_summary,
            created_at=now,
            expires_at=now + timedelta(days=payload.expires_days),
        )
    )
    db.flush()


def _item(share, run):
    return ShareItem(
        share_id=share.share_id,
        project_id=run.project_id,
        release_id=run.release_id,
        question_summary=share.question_summary,
        answer_summary=share.answer_summary,
        created_at=_as_utc(share.created_at),
        expires_at=_as_utc(share.expires_at),
    )


def _documents_visible(db, pid, release_id, cache):
    from ..builds.policy import baseline
    from ..builds.visibility import online_policy

    key = pid, release_id
    if key not in cache:
        try:
            view = baseline(db, pid, release_id)
            cache[key] = not online_policy(db, view, release_id)[1]
        except (AppError, KeyError, ValueError):
            cache[key] = False
    return cache[key]


def _share_visible(db, run, cache):
    if _documents_visible(db, run.project_id, run.release_id, cache):
        return True
    return not journal.document_answer(db, run)


def visible_summary(db, pid, summary, cache=None):
    # Clones outlive their source and share. Legacy copies lack provenance and
    # must be treated as potentially document-derived when the project freezes.
    if not summary:
        return None
    if summary.get("_document_answer") is not False and not _documents_visible(
        db, pid, summary["release_id"], {} if cache is None else cache
    ):
        return None
    return {key: summary[key] for key in SharedSummary.model_fields}


def owned(db, chat):
    cache = {}
    return [
        _item(s, r)
        for s, r in db.execute(
            select(ChatShare, ChatRun)
            .options(load_only(ChatRun.project_id, ChatRun.release_id))
            .join(ChatRun)
            .where(
                ChatRun.session_id == chat.session_id,
                ChatRun.user_id == chat.owner_user_id,
                ChatRun.project_id == chat.project_id,
                ChatShare.expires_at > _utc_now(),
            )
            .order_by(ChatShare.created_at.desc(), ChatShare.share_id)
        )
        if _share_visible(db, r, cache)
    ]


def access(db, actor, key, pid, *, operation: Literal["read", "clone", "revoke"] = "read"):
    revoke = operation == "revoke"
    query = (
        select(ChatShare, ChatRun, ChatSession)
        .options(
            load_only(ChatRun.project_id, ChatRun.release_id),
            load_only(ChatSession.session_id, ChatSession.project_id, ChatSession.owner_user_id),
        )
        .join(ChatRun, ChatRun.run_id == ChatShare.run_id)
        .join(ChatSession, ChatSession.session_id == ChatRun.session_id)
        .where(
            ChatShare.share_id == key,
            ChatRun.status == "completed",
            ChatRun.is_evaluation.is_(False),
            ChatRun.user_id == ChatSession.owner_user_id,
            ChatRun.project_id == ChatSession.project_id,
        )
    )
    row = db.execute(query.with_for_update(of=ChatShare) if operation != "read" else query).first()
    if not row:
        raise unavailable()
    share, run, source = row
    if (pid is not None and pid != source.project_id) or _as_utc(share.expires_at) <= _utc_now():
        raise unavailable()
    if revoke and source.owner_user_id != actor.user.user_id:
        raise unavailable()
    project = db.get(Project, source.project_id)
    if not project or (project.status != "active" and not revoke):
        raise unavailable()
    try:
        for uid in {actor.user.user_id, source.owner_user_id}:
            principal = resolve_job_actor(db, user_id=uid, job_id=key, project_id=source.project_id)
            require_permission(principal, "ask:chat", project_id=source.project_id)
    except AppError:
        raise unavailable() from None
    item = _item(share, run)
    if not _share_visible(db, run, {}):
        if not revoke:
            raise unavailable()
        item.question_summary = item.answer_summary = "原分享依据当前不可见。"
    if revoke:
        db.delete(share)
    return item, source, run


def copy_summary(db, item: ShareItem, run):
    summary = item.model_dump(include=set(SharedSummary.model_fields))
    summary["_document_answer"] = journal.document_answer(db, run)
    return summary
