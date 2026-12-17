"""Capture bounded, explicitly selected business fields, never a transcript or result set."""

import hashlib
import json
import re
import unicodedata
from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, DateTime, ForeignKey, String, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.documents.parser import ParsedLine, scan_sensitive_content
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session
from semantica_agent.modules.projects.models import Project

from .usecases import EvidenceAnchorInput

Channel = Literal["correction", "gaps", "conversation", "coldstart"]
PREFIXES = {"correction": "COR-", "gaps": "GAP-", "conversation": "CHAT-", "coldstart": "SQL-"}
KIND = "feedback.draft"


class Feedback(Base):
    __tablename__ = "feedback_items"
    item_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    channel: Mapped[str] = mapped_column(String(16))
    scope_key: Mapped[str] = mapped_column(String(64), unique=True)
    release_id: Mapped[str] = mapped_column(String(32))
    job_id: Mapped[str] = mapped_column(ForeignKey("background_jobs.job_id"))
    status: Mapped[str] = mapped_column(String(32))
    trigger_count: Mapped[int]
    details: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Mention(Base):
    __tablename__ = "feedback_mentions"
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    item_id: Mapped[str] = mapped_column(ForeignKey("feedback_items.item_id"), index=True)
    user_id: Mapped[str] = mapped_column(String(64))
    source_ref: Mapped[str] = mapped_column(String(64))
    fields: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Correction(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message_id: str = Field(min_length=1, max_length=32)
    target_entity_ref: str | None = Field(default=None, max_length=160)
    reason: str = Field(min_length=1, max_length=400)
    expected_definition: str = Field(min_length=1, max_length=512)


class FeedbackReceipt(BaseModel):
    item_id: str
    channel: Channel
    auto_draft_triggered: bool


class FeedbackBudget(BaseModel):
    model: str
    version: str
    window: int
    input_limit: int
    output_reserve: int
    input_tokens: int
    output_tokens: int
    unknown: int
    rounds: int
    calls: int
    elapsed_ms: int


class FeedbackItem(BaseModel):
    budget: FeedbackBudget | None = None
    source_kind: str = ""
    source_refs: list[str] = Field(default_factory=list)
    item_id: str
    channel: Channel
    question: str
    reason: str
    expected_definition: str
    target_entity_ref: str
    release_id: str
    expert_hint: str
    status: str
    created_at: datetime
    missing_concepts: list[str]
    searched_scope: list[str]
    candidate_b_tables: list[str]
    evidence_refs: list[str]
    evidence_items: list[EvidenceAnchorInput] = Field(default_factory=list)
    remaining: list[str]
    alternatives: list[str] = Field(default_factory=list)
    proposal_id: str | None
    trigger_count: int
    rounds: int
    calls: int
    elapsed_ms: int


class FeedbackPage(PaginatedData[FeedbackItem]):
    pass


class Retry(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expert_hint: str = Field(max_length=400)


def invalid():
    return AppError(
        status_code=422, code="INVALID_FEEDBACK", message="请提供脱敏的问题、缺失项和已检索范围"
    )


def checked(value, limit=512):
    text = unicodedata.normalize("NFKC", value).strip()
    if (
        not text
        or len(text) > limit
        or not text.isprintable()
        or re.search(r"(姓名|工号|身份证|手机号|客户编号|账号)\s*:", text)
        or re.search(
            r"(?i)(?<![a-z])(?:select|insert|update|delete|drop|alter|truncate)(?![a-z])", text
        )
        or re.search(r"(?i)\.(?:csv|xlsx|zip|parquet|png)(?![a-z])", text)
        or scan_sensitive_content([ParsedLine(1, text, "feedback")])
        or re.search(
            r"(?i)https?://|bearer\s|sk-|token\s*[:=]|密码|密钥|凭据|[|\t]|"
            r"\d{11,}|[a-z0-9_-]{32,}|[^,]+,[^,]+,\s*\d",
            text,
        )
    ):
        raise invalid()
    return text


def digest(*parts):
    return hashlib.sha256(
        json.dumps(parts, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def project_lock(db, pid, uid, permission, *additional):
    project = db.get(Project, pid, with_for_update=True)
    if not project or project.status != "active":
        raise invalid()
    actor = resolve_job_actor(db, user_id=uid, job_id="feedback")
    for required in (permission, *additional):
        require_permission(actor, required, project_id=pid)
    return project


def enqueue(db, row, uid, *, retry=False):
    job = submit_job_in_session(
        db,
        SubmitJobInput(
            project_id=row.project_id,
            kind=KIND,
            dedupe_key=row.item_id,
            input_version=str(row.trigger_count),
            max_attempts=1,
            payload={"item_id": row.item_id, "retry": retry},
        ),
        user_id=uid,
    )
    row.job_id = job.job_id
    row.status = "open"


def record(
    db,
    *,
    project,
    uid,
    channel,
    ref,
    release,
    backend,
    question,
    target="",
    reason="",
    expected="",
    missing=(),
    searched=(),
    tables=(),
    scope_version=None,
):
    pid = project.project_id
    build = db.scalar(
        select(Build).where(
            Build.project_id == pid, Build.release_id == release, Build.storage_backend == backend
        )
    )
    if not release or not build or (tables and project.project_type == "knowledge_only"):
        raise invalid()
    if len(missing) > 12 or len(tables) > 12:
        raise invalid()
    fields = dict(
        question=checked(question),
        target_entity_ref=target or "",
        reason=checked(reason) if reason else "",
        expected_definition=checked(expected) if expected else "",
        missing_concepts=sorted({checked(term, 120) for term in missing}),
        searched_scope=[checked(value) for value in searched],
        candidate_b_tables=sorted({checked(table, 160) for table in tables}),
    )
    # Never infer equivalence across differently scoped questions from a term alone.
    scope = digest(
        pid,
        channel,
        release,
        fields["question"],
        fields["target_entity_ref"],
        fields["missing_concepts"],
    )
    if scope_version:
        scope = digest(scope, scope_version)
    fingerprint = digest(scope, uid, ref, fields)
    row = db.scalar(select(Feedback).where(Feedback.scope_key == scope))
    if db.get(Mention, fingerprint):
        return row
    now = _utc_now()
    if not row:
        row = Feedback(
            item_id=PREFIXES[channel] + uuid4().hex,
            project_id=pid,
            channel=channel,
            scope_key=scope,
            release_id=release,
            trigger_count=1,
            created_at=now,
            details=dict(
                **fields,
                frozen=dict(
                    project_id=pid,
                    release_id=release,
                    project_type=project.project_type,
                    backend=backend,
                    a_snapshot_ref=build.a_version,
                    b_snapshot_ref=build.b_version,
                    base_c_commit=build.c_commit,
                    manifest_digest=build.published_digest,
                ),
                expert_hint="",
                proposal_id=None,
                evidence_refs=[],
                remaining=[],
                rounds=0,
                calls=0,
                elapsed_ms=0,
            ),
        )
        enqueue(db, row, uid)
        db.add(row)
        db.flush()
    else:
        row.trigger_count += 1
        updated = dict(row.details)
        for key in ("searched_scope", "candidate_b_tables"):
            updated[key] = sorted(set(updated[key] + fields[key]))
        if expected and updated["expected_definition"] != fields["expected_definition"]:
            updated["alternatives"] = sorted(
                set(updated.get("alternatives", []) + [fields["expected_definition"]])
            )
        if any(
            len(updated.get(k, [])) > 48
            for k in ("alternatives", "candidate_b_tables", "searched_scope")
        ):
            raise invalid()
        if updated != row.details and row.status != "open":
            # Keep old revisions readable but fence them from approval after evidence changes.
            updated.update(
                proposal_id=None, expert_hint="", remaining=["收到新增反馈，正在重新核对。"]
            )
            enqueue(db, row, uid)
        row.details = updated
    db.add(
        Mention(
            fingerprint=fingerprint,
            item_id=row.item_id,
            user_id=uid,
            source_ref=ref,
            fields=fields,
            created_at=now,
        )
    )
    return row


def item(row, *, detail=True):
    evidence = {}
    if detail:
        for attempt in reversed(row.details.get("attempts", [])):
            for anchor in attempt["evidence"]:
                evidence.setdefault(anchor["evidence_id"], anchor)
            if len(evidence) >= 96:
                break
    return FeedbackItem(
        item_id=row.item_id,
        channel=row.channel,
        status=row.status,
        release_id=row.release_id,
        trigger_count=row.trigger_count,
        created_at=_as_utc(row.created_at),
        evidence_items=list(evidence.values())[:96],
        **row.details,
    )


def gap(db, context, args):
    if not context.release_id or context.searched_release != context.release_id:
        raise invalid()
    project = project_lock(db, context.project_id, context.user_id, "ask:chat")
    row = record(
        db,
        project=project,
        uid=context.user_id,
        channel="gaps",
        ref=context.session_hash,
        release=context.release_id,
        backend=context.backend,
        question=args["user_question"],
        missing=args["missing_concepts"],
        searched=[args["searched_scope"]],
        tables=args.get("candidate_b_tables", []),
    )
    return dict(
        gap_id=row.item_id,
        channel="gaps",
        status="open",
        auto_draft_triggered=True,
        user_facing_notice=f"已登记至知识缺口队列 {row.item_id}，待知识维护者审校。",
    )


def check_scan_sources(db, row, *, require_current=True):
    if row.channel not in {"conversation", "coldstart"}:
        return
    from semantica_agent.modules.builds.usecases import current_id

    if require_current and current_id(db, row.project_id) != row.release_id:
        raise invalid()
    if row.channel == "conversation":
        from .conversations import still_valid

        refs = db.execute(
            select(Mention.user_id, Mention.source_ref).where(Mention.item_id == row.item_id)
        ).all()
        if not refs or not all(
            still_valid(
                db,
                uid=uid,
                pid=row.project_id,
                release_id=row.release_id,
                source_ref=ref,
                require_current=require_current,
            )
            for uid, ref in refs
        ):
            raise invalid()
