"""Only a deliberate, separate summary is shared. No projection of private event bodies."""

import re
import unicodedata
from datetime import datetime, timedelta
from typing import Literal
from uuid import uuid4

from sqlalchemy import DateTime, ForeignKey, String, select
from sqlalchemy.orm import Mapped, load_only, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.projects.models import Project

from .models import ChatEvent, ChatRun, ChatSession, SharedSummary, ShareItem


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
    return AppError(status_code=404, code="CHAT_SHARE_UNAVAILABLE", message="分享不存在或已失效")


def _safe(value, originals):
    text = unicodedata.normalize("NFKC", value)
    if (
        not text.isprintable()
        or text in originals
        or text.count(":") >= 2
        or re.search(r"(姓名|工号|客户编号|身份证|手机号|账号)\s*:", text)
        or scan_sensitive_content([ParsedLine(1, text, "summary")])
        or re.search(r"[^,]+,[^,]+,\s*\d", text)
        or re.search(
            r"(?i)https?:|www\.|[\\/@`|=<>\[\]{}]|[a-z0-9_-]{20,}|\d{7,}|"
            r"bearer\s|sk-|token|secret|密钥|口令|密码|凭据|"
            r"(?<![a-z])(?:select|insert|update|delete|drop|alter|create|merge|truncate)(?![a-z])|"
            r"\.(?:csv|png|md|txt|xlsx|zip|parquet|pdf|json)(?![a-z])",
            text,
        )
    ):
        raise AppError(
            status_code=422,
            code="CHAT_SHARE_UNSAFE",
            message="请改写为简短摘要，去除链接、明细、SQL 和敏感信息",
        )
    return value


def create(db, chat, payload):
    source = db.execute(
        select(ChatRun.run_id, ChatRun.content).where(
            ChatRun.message_id == payload.message_id,
            ChatRun.session_id == chat.session_id,
            ChatRun.user_id == chat.owner_user_id,
            ChatRun.project_id == chat.project_id,
            ChatRun.status == "completed",
            ChatRun.is_evaluation.is_(False),
        )
    ).first()
    if not source or chat.lifecycle != "active":
        raise unavailable()
    run_id, question = source
    deltas = db.scalars(
        select(ChatEvent.payload)
        .where(ChatEvent.run_id == run_id, ChatEvent.event == "message.delta")
        .order_by(ChatEvent.seq)
    )
    answer = "".join(part["delta"] for part in deltas)
    originals = {unicodedata.normalize("NFKC", raw.strip()) for raw in (question, answer)}
    now = _utc_now()
    db.add(
        ChatShare(
            share_id=uuid4().hex,
            run_id=run_id,
            question_summary=_safe(payload.question_summary, originals),
            answer_summary=_safe(payload.answer_summary, originals),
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


def owned(db, chat):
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
            principal = resolve_job_actor(db, user_id=uid, job_id=key)
            require_permission(principal, "ask:chat", project_id=source.project_id)
    except AppError:
        raise unavailable() from None
    if revoke:
        db.delete(share)
    return _item(share, run), source


def copy_summary(item):
    return SharedSummary(
        question_summary=item.question_summary,
        answer_summary=item.answer_summary,
        release_id=item.release_id,
    ).model_dump()
