"""Project governance tables in the evolution schema."""

from datetime import UTC, datetime

import sqlalchemy as sa
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base

SCHEMA = "semantica_evolution"


@sa.event.listens_for(sa.Engine, "engine_connect")
def _sqlite_evolution_schema(connection):
    if connection.dialect.name == "sqlite":
        mapping = connection.get_execution_options().get("schema_translate_map") or {}
        if SCHEMA not in mapping:
            connection.execution_options(schema_translate_map={**mapping, SCHEMA: None})


def _now():
    return datetime.now(UTC)


class ZoneBGrainDeclaration(Base):
    __tablename__ = "zone_b_grain_declarations"
    __table_args__ = (
        sa.CheckConstraint("state IN ('CONFIRMED','REVOKED','STALE','SUPERSEDED')", name="state"),
        sa.CheckConstraint("version > 0", name="version"),
        sa.Index(
            "uq_live_grain_declaration",
            "project_id",
            "batch_id",
            "table_fqn",
            "scope_hash",
            "schema_core_hash",
            unique=True,
            sqlite_where=sa.text("state = 'CONFIRMED'"),
            postgresql_where=sa.text("state = 'CONFIRMED'"),
        ),
        {"schema": SCHEMA},
    )
    declaration_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("projects.project_id"))
    batch_id: Mapped[str] = mapped_column(sa.String(64))
    table_fqn: Mapped[str] = mapped_column(sa.String(255))
    scope_hash: Mapped[str] = mapped_column(sa.String(64))
    schema_core_hash: Mapped[str] = mapped_column(sa.String(64))
    grain_columns_json: Mapped[str] = mapped_column(sa.Text)
    grain_digest: Mapped[str] = mapped_column(sa.String(64))
    business_meaning: Mapped[str | None] = mapped_column(sa.Text)
    evidence_refs_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    state: Mapped[str] = mapped_column(sa.String(24))
    version: Mapped[int] = mapped_column(server_default="1")
    confirmed_by_user_id: Mapped[str] = mapped_column(sa.String(64))
    confirmed_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    revoked_by_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    supersedes_id: Mapped[str | None] = mapped_column(sa.String(64))


class ProjectEvolutionPolicy(Base):
    __tablename__ = "project_evolution_policies"
    __table_args__ = (
        sa.CheckConstraint("approval_mode IN ('manual_all','tiered_auto')", name="approval_mode"),
        sa.CheckConstraint("daily_llm_call_budget >= 0", name="daily_budget"),
        sa.CheckConstraint("policy_version > 0", name="policy_version"),
        {"schema": SCHEMA},
    )
    project_id: Mapped[str] = mapped_column(
        sa.String(64), sa.ForeignKey("projects.project_id"), primary_key=True
    )
    approval_mode: Mapped[str] = mapped_column(sa.String(24), server_default="manual_all")
    auto_alignment_on_b_drift: Mapped[bool] = mapped_column(server_default=sa.false())
    daily_llm_call_budget: Mapped[int] = mapped_column(server_default="200")
    budget_timezone: Mapped[str] = mapped_column(sa.String(64), server_default="Asia/Shanghai")
    policy_version: Mapped[int] = mapped_column(server_default="1")
    updated_by_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, onupdate=_now
    )


class ProjectDailyBudget(Base):
    __tablename__ = "project_daily_budgets"
    __table_args__ = (
        sa.CheckConstraint(
            "settled_calls >= 0 AND reserved_calls >= 0 AND unknown_calls >= 0 "
            "AND p0_reserved_floor >= 0",
            name="nonnegative",
        ),
        {"schema": SCHEMA},
    )
    project_id: Mapped[str] = mapped_column(
        sa.String(64), sa.ForeignKey("projects.project_id"), primary_key=True
    )
    budget_date: Mapped[str] = mapped_column(sa.String(16), primary_key=True)
    settled_calls: Mapped[int] = mapped_column(server_default="0")
    reserved_calls: Mapped[int] = mapped_column(server_default="0")
    unknown_calls: Mapped[int] = mapped_column(server_default="0")
    p0_reserved_floor: Mapped[int] = mapped_column(server_default="10")
    reservations: Mapped[dict] = mapped_column(sa.JSON, server_default="{}")
    updated_at: Mapped[datetime] = mapped_column(
        sa.DateTime(timezone=True), default=_now, onupdate=_now
    )
