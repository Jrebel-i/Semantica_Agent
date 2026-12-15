"""A run can only pin an approved revision. Transitions append and never modify gold."""

from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import JSON, DateTime, Index, String, func, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now

from .gold import Gold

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


def latest(pid):
    r = CaseRevision
    heads = (
        select(r.case_id, func.max(r.revision).label("rev"))
        .where(r.project_id == pid)
        .group_by(r.case_id)
        .subquery()
    )
    return (
        select(r)
        .join(heads, (heads.c.case_id == r.case_id) & (heads.c.rev == r.revision))
        .where(r.project_id == pid)
    )


def select_enabled(db, pid, case_ids):
    query = latest(pid).where(CaseRevision.status == "approved")
    if case_ids is not None:
        if not case_ids or len(case_ids) != len(set(case_ids)):
            raise invalid()
        query = query.where(CaseRevision.case_id.in_(case_ids))
    rows = list(db.scalars(query.order_by(CaseRevision.case_id)))
    if case_ids is not None and len(rows) != len(case_ids):
        raise invalid()
    return rows


def invalid():
    return AppError(status_code=422, code="INVALID_CASE", message="请检查题目、金标与项目类型")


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
        gold.validate_scope(project.project_type)
    except ValueError:
        raise invalid() from None
    create(db, project.project_id, uid, gold, ticket=ticket)


def change(db, project, uid, key, payload):
    row = db.scalar(latest(project.project_id).where(CaseRevision.case_id == key))
    if not row:
        raise AppError(status_code=404, code="CASE_NOT_FOUND", message="题目不存在")
    action = payload.action
    required = {"approve": "pending_review", "enable": "disabled", "disable": "approved"}
    if row.revision != payload.expected_revision or required.get(action, row.status) != row.status:
        raise AppError(status_code=409, code="CASE_CHANGED", message="题目版本或状态已变化，请刷新")
    if (action == "edit") != (payload.gold is not None):
        raise invalid()
    try:
        gold = payload.gold or Gold.model_validate(row.gold)
        gold.validate_scope(project.project_type, approve=action in ("approve", "enable"))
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
