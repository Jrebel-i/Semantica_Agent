"""Reviewer records never double as the online retrieval corpus."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.iam.usecases import _as_utc

Status = Literal["pending", "approved", "removed"]


class Snapshot:
    ticket_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), index=True)
    release_id: Mapped[str] = mapped_column(String(32))
    backend: Mapped[str] = mapped_column(String(16))
    question: Mapped[str] = mapped_column(Text)
    clarification: Mapped[str] = mapped_column(Text)
    references: Mapped[list[str]] = mapped_column(JSON)
    verified_sql: Mapped[str | None] = mapped_column(Text)
    verified_dialect: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Ticket(Snapshot, Base):
    __tablename__ = "success_tickets"
    __table_args__ = (UniqueConstraint("project_id", "message_id"),)
    message_id: Mapped[str] = mapped_column(String(32))
    voter_id: Mapped[str] = mapped_column(String(64))
    voter: Mapped[str] = mapped_column(String(128))
    tables: Mapped[list[str]] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16))
    reviewer_id: Mapped[str | None] = mapped_column(String(64))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    removed_by: Mapped[str | None] = mapped_column(String(64))
    removed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    case_id: Mapped[str | None] = mapped_column(String(40))
    evolution_id: Mapped[str | None] = mapped_column(String(40))


class Recall(Snapshot, Base):
    __tablename__ = "ticket_recall"
    variant_key: Mapped[str] = mapped_column(String(64))
    __table_args__ = (
        ForeignKeyConstraint(["ticket_id"], ["success_tickets.ticket_id"], ondelete="CASCADE"),
    )


class Transfer(Base):
    __tablename__ = "ticket_transfers"
    __table_args__ = (UniqueConstraint("ticket_id", "kind"),)
    transfer_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    feedback_id: Mapped[str | None] = mapped_column(String(64))
    ticket_id: Mapped[str] = mapped_column(ForeignKey("success_tickets.ticket_id"))
    project_id: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    status: Mapped[str] = mapped_column(String(24))
    created_by: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class TicketReceipt(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    ticket_id: str
    status: Status


class TicketItem(TicketReceipt):
    project_id: str
    release_id: str
    voter: str
    created_at: datetime
    question: str
    clarification: str
    references: list[str]
    tables: list[str]
    verified_sql: str | None
    verified_dialect: str | None
    case_id: str | None
    evolution_id: str | None

    @field_validator("created_at")
    @classmethod
    def utc(cls, value):
        return _as_utc(value)


def bind_recall(db, project_id, release_id, backend):
    """Call only after authorizing the actor in this project and transaction."""
    if db.get_bind().dialect.name != "postgresql":
        return
    expected = (
        "("
        + " AND ".join(
            f"(({column})::text = NULLIF("
            f"current_setting('semantica.{setting}'::text, true), ''::text))"
            for column, setting in (
                ("project_id", "project_id"),
                ("release_id", "release_id"),
                ("backend", "ticket_backend"),
            )
        )
        + ")"
    )
    ok = db.scalar(
        text("""
        SELECT c.relrowsecurity AND c.relforcerowsecurity AND row_security_active(c.oid)
         AND (SELECT count(*) FROM pg_policy p WHERE p.polrelid=c.oid)=1
         AND EXISTS (SELECT FROM pg_policy p WHERE p.polrelid=c.oid AND p.polname='ticket_scope'
            AND p.polcmd='*' AND p.polpermissive
            AND pg_get_expr(p.polqual,p.polrelid)=:expected
            AND pg_get_expr(p.polwithcheck,p.polrelid)=:expected)
        FROM pg_class c WHERE c.oid='public.ticket_recall'::regclass
    """),
        {"expected": expected},
    )
    if not ok:
        raise AppError.unavailable("TICKET_SCOPE_UNAVAILABLE", "工单隔离策略不可用")
    from semantica_agent.modules.projects.pg_scope import _bind_project

    _bind_project(db, project_id)
    db.execute(
        text("""SELECT set_config('semantica.release_id',:rid,true),
        set_config('semantica.ticket_backend',:backend,true)"""),
        dict(rid=release_id, backend=backend),
    )
