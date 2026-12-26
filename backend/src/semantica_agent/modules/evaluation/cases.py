"""A run can only pin an approved revision. Transitions append and never modify gold."""

from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import JSON, DateTime, Index, String, case, func, select
from sqlalchemy.orm import Mapped, load_only, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.documents.models import ZoneADocument
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now

from .gold import Gold, numeric_document

Status = Literal["pending_review", "approved", "disabled"]


class CaseRevision(Base):
    __tablename__ = "eval_case_revisions"
    __table_args__ = (Index("ix_eval_project_revision", "project_id", "case_id", "revision"),)
    case_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    revision: Mapped[int] = mapped_column(primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    ticket_id: Mapped[str | None] = mapped_column(String(40))
    gold: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(24))
    actor_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reviewer_id: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class CaseItem(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    case_id: str
    revision: int
    project_id: str
    ticket_id: str | None
    gold: Gold
    status: Status
    created_at: datetime
    updated_at: datetime
    reviewer_id: str | None
    reviewed_at: datetime | None

    @field_validator("created_at", "updated_at", "reviewed_at")
    @classmethod
    def utc(cls, value):
        return _as_utc(value) if value else None


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(strict=True, ge=1)
    action: Literal["edit", "approve", "enable", "disable"]
    gold: Gold | None = None


def _heads(pid, case_ids):
    r = CaseRevision
    query = select(r.case_id, func.max(r.revision).label("revision")).where(r.project_id == pid)
    if case_ids is not None:
        query = query.where(r.case_id.in_(case_ids))
    return query.group_by(r.case_id)


def latest(pid, case_ids=None):
    r = CaseRevision
    heads = _heads(pid, case_ids).subquery()
    return (
        select(r)
        .join(heads, (heads.c.case_id == r.case_id) & (heads.c.revision == r.revision))
        .where(r.project_id == pid)
    )


def _current(db, pid, key, *, keys_only=False):
    r = CaseRevision
    query = select(r).filter_by(project_id=pid, case_id=key).order_by(r.revision.desc()).limit(1)
    return db.scalar(query.options(load_only(r.status)) if keys_only else query)


def select_enabled(db, pid, case_ids, *, batch_limit=None):
    if case_ids is not None and (not case_ids or len(case_ids) != len(set(case_ids))):
        raise invalid()
    r = CaseRevision
    if case_ids and len(case_ids) == 1:
        row = _current(db, pid, next(iter(case_ids)), keys_only=batch_limit is not None)
        if not row or row.status != "approved":
            raise invalid()
        return [row]
    if batch_limit is None:
        query = latest(pid, case_ids).where(r.status == "approved")
        rows = db.scalars(query.order_by(r.case_id)).all()
    else:
        # The newest approved revision must also be the newest revision of any status.
        approved = func.max(case((r.status == "approved", r.revision)))
        keys = _heads(pid, case_ids).having(func.max(r.revision) == approved)
        # One extra key distinguishes an overflowing batch from an exactly full one.
        rows = db.execute(keys.order_by(r.case_id).limit(batch_limit + 1)).all()
    if case_ids is not None and len(rows) != len(case_ids):
        raise invalid()
    return rows


def invalid():
    return AppError.invalid("INVALID_CASE", "请检查题目、金标与项目类型")


def create(db, pid, uid, gold, *, ticket=None):
    now = _utc_now()
    row = CaseRevision(
        case_id=ticket.case_id if ticket else "CASE-" + uuid4().hex,
        project_id=pid,
        ticket_id=ticket.ticket_id if ticket else None,
        revision=1,
        actor_id=uid,
        created_at=now,
        updated_at=now,
        status="pending_review",
        gold=gold.model_dump(mode="json"),
    )
    db.add(row)
    return row


def project_documents(db, pid, drafts):
    refs = {ref for gold in drafts for ref in gold.references if numeric_document(ref)}
    if not refs:
        return frozenset()
    doc = ZoneADocument
    query = select(doc.doc_id).where(doc.project_id == pid, doc.doc_id.in_(refs))
    return frozenset(db.scalars(query))


def promote(db, project, uid, ticket):
    refs = sorted(set(ticket.references + ticket.tables))
    if len(refs) > 32 or any(not 0 < len(ref.strip()) <= 200 for ref in refs):
        refs = []
    try:
        gold = Gold(
            question=ticket.question,
            references=refs,
            clarifications=[ticket.clarification] if ticket.clarification else [],
        )
        documents = project_documents(db, project.project_id, [gold])
        gold.validate_scope(project.project_type, document_ids=documents)
    except ValueError:
        raise invalid() from None
    create(db, project.project_id, uid, gold, ticket=ticket)


def change(db, project, uid, key, payload):
    row = _current(db, project.project_id, key)
    if not row:
        raise AppError.not_found("CASE_NOT_FOUND", "题目不存在")
    action = payload.action
    required = {"approve": "pending_review", "enable": "disabled", "disable": "approved"}
    if row.revision != payload.expected_revision or required.get(action, row.status) != row.status:
        raise AppError.conflict("CASE_CHANGED", "题目版本或状态已变化，请刷新")
    if (action == "edit") != (payload.gold is not None):
        raise invalid()
    try:
        gold = payload.gold or Gold.model_validate(row.gold)
        documents = project_documents(db, project.project_id, [gold])
        gold.validate_scope(
            project.project_type, approve=action in ("approve", "enable"), document_ids=documents
        )
    except ValueError:
        raise invalid() from None
    now = _utc_now()
    reviewer, reviewed = row.reviewer_id, row.reviewed_at
    if action == "edit":
        reviewer = reviewed = None
    elif action == "approve":
        reviewer, reviewed = uid, now
    status = {"edit": "pending_review", "disable": "disabled"}.get(action, "approved")
    updated = CaseRevision(
        case_id=key,
        revision=row.revision + 1,
        project_id=row.project_id,
        ticket_id=row.ticket_id,
        created_at=row.created_at,
        updated_at=now,
        actor_id=uid,
        status=status,
        gold=gold.model_dump(mode="json"),
        reviewer_id=reviewer,
        reviewed_at=reviewed,
    )
    db.add(updated)
    return updated
