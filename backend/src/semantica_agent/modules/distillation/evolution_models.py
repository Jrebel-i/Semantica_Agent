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
            "table_fqn",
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
    grain_contract_hash: Mapped[str | None] = mapped_column(sa.String(64))
    scope_epoch: Mapped[int] = mapped_column(server_default="1")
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
        sa.CheckConstraint("auto_alignment_daily_cap >= 0", name="alignment_cap"),
        sa.CheckConstraint(
            "NOT auto_alignment_enabled OR auto_alignment_actor_user_id IS NOT NULL",
            name="alignment_actor",
        ),
        sa.CheckConstraint("policy_version > 0", name="policy_version"),
        {"schema": SCHEMA},
    )
    project_id: Mapped[str] = mapped_column(
        sa.String(64), sa.ForeignKey("projects.project_id"), primary_key=True
    )
    approval_mode: Mapped[str] = mapped_column(sa.String(24), server_default="manual_all")
    auto_alignment_on_b_drift: Mapped[bool] = mapped_column(server_default=sa.false())
    auto_alignment_enabled: Mapped[bool] = mapped_column(server_default=sa.false())
    auto_alignment_actor_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    auto_alignment_daily_cap: Mapped[int] = mapped_column(server_default="10")
    tier0_auto_enabled: Mapped[bool] = mapped_column(server_default=sa.false())
    allow_mcp_knowledge_contributions: Mapped[bool] = mapped_column(
        sa.Boolean, nullable=False, default=False, server_default=sa.false()
    )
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


class EvolutionCase(Base):
    __tablename__ = "evolution_cases"
    __table_args__ = (
        sa.CheckConstraint(
            "state IN ('OPEN', 'INVESTIGATING', 'NEEDS_REVIEW', 'CONFLICTED', 'APPROVED', "
            "'COMMITTED', 'PUBLISHED_UNVERIFIED', 'VERIFIED_RESOLVED', 'REGRESSED', "
            "'DEFERRED', 'CLOSED')",
            name="state",
        ),
        sa.CheckConstraint("priority IN ('P0', 'P1', 'P2', 'P3')", name="priority"),
        sa.CheckConstraint("generation > 0", name="generation"),
        sa.CheckConstraint("signal_count >= 0", name="signal_count"),
        sa.CheckConstraint("distinct_user_count >= 0", name="distinct_user_count"),
        sa.UniqueConstraint("project_id", "case_id", name="uq_evolution_cases_project_case"),
        sa.ForeignKeyConstraint(
            ["project_id", "active_proposal_id"],
            ["distillation_proposals.project_id", "distillation_proposals.proposal_id"],
        ),
        sa.Index(
            "uq_active_evolution_case",
            "project_id",
            "subject_key",
            unique=True,
            sqlite_where=sa.text("state NOT IN ('VERIFIED_RESOLVED', 'CLOSED')"),
            postgresql_where=sa.text("state NOT IN ('VERIFIED_RESOLVED', 'CLOSED')"),
        ),
        {"schema": SCHEMA},
    )
    case_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("projects.project_id"))
    subject_key: Mapped[str] = mapped_column(sa.String(128))
    target_ref: Mapped[str | None] = mapped_column(sa.String(255))
    target_kind: Mapped[str | None] = mapped_column(sa.String(48))
    domain_key: Mapped[str | None] = mapped_column(sa.String(128))
    effective_from: Mapped[str | None] = mapped_column(sa.String(32))
    effective_to: Mapped[str | None] = mapped_column(sa.String(32))
    state: Mapped[str] = mapped_column(sa.String(32))
    priority: Mapped[str] = mapped_column(sa.String(8), server_default="P2")
    generation: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    owner_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    active_proposal_id: Mapped[str | None] = mapped_column(sa.String(64))
    disposition: Mapped[str | None] = mapped_column(sa.String(32))
    disposition_reason: Mapped[str | None] = mapped_column(sa.Text)
    signal_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    distinct_user_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    conflict_flag: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.false())
    last_signal_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class EvolutionVerificationRun(Base):
    __tablename__ = "evolution_verification_runs"
    __table_args__ = (
        sa.CheckConstraint(
            "status IN ('PUBLISHED_UNVERIFIED','VERIFIED_RESOLVED','REGRESSED')", name="status"
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "case_id"],
            [f"{SCHEMA}.evolution_cases.project_id", f"{SCHEMA}.evolution_cases.case_id"],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id"],
            ["distillation_proposals.project_id", "distillation_proposals.proposal_id"],
        ),
        sa.CheckConstraint("recurrence_count >= 0", name="recurrence_count"),
        sa.ForeignKeyConstraint(
            ["project_id", "release_id"],
            ["knowledge_builds.project_id", "knowledge_builds.release_id"],
        ),
        sa.Index("ix_verification_history", "project_id", "case_id", "created_at"),
        {"schema": SCHEMA},
    )
    verification_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64))
    case_id: Mapped[str] = mapped_column(sa.String(64))
    release_id: Mapped[str] = mapped_column(sa.String(32))
    proposal_id: Mapped[str | None] = mapped_column(sa.String(40))
    status: Mapped[str] = mapped_column(sa.String(32))
    verified_by_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    basis: Mapped[str | None] = mapped_column(sa.Text)
    recurrence_count: Mapped[int] = mapped_column(server_default="0")
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), default=_now)
    verified_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class EvolutionGovernanceAudit(Base):
    __tablename__ = "evolution_governance_audits"
    __table_args__ = (
        sa.Index("ix_governance_actions", "project_id", "action", "created_at"),
        {"schema": SCHEMA},
    )
    audit_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("projects.project_id"))
    actor_user_id: Mapped[str] = mapped_column(sa.String(64))
    action: Mapped[str] = mapped_column(sa.String(64))
    target_key: Mapped[str] = mapped_column(sa.String(128))
    details_json: Mapped[str] = mapped_column(sa.Text, server_default="{}")
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True), default=_now)


class EvolutionSignal(Base):
    __tablename__ = "evolution_signals"
    __table_args__ = (
        sa.CheckConstraint(
            "evidence_role IN ('BUSINESS_DEFINITION', 'BUSINESS_EXCEPTION', 'USAGE_HINT', "
            "'PHYSICAL_EXISTENCE', 'LINEAGE_SUPPORT', 'GRAIN_PROOF', 'JOIN_PROOF', "
            "'HUMAN_CONFIRMATION')",
            name="evidence_role",
        ),
        sa.UniqueConstraint("project_id", "source_key", name="uq_evolution_signals_source"),
        sa.UniqueConstraint("project_id", "signal_id", name="uq_evolution_signals_project_signal"),
        {"schema": SCHEMA},
    )
    signal_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("projects.project_id"))
    source_key: Mapped[str] = mapped_column(sa.String(128))
    channel: Mapped[str] = mapped_column(sa.String(32))
    source_ref: Mapped[str | None] = mapped_column(sa.String(255))
    actor_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    evidence_role: Mapped[str] = mapped_column(sa.String(32))
    payload_json: Mapped[str] = mapped_column(sa.Text, server_default="{}")
    redacted_summary: Mapped[str | None] = mapped_column(sa.Text)
    target_ref: Mapped[str | None] = mapped_column(sa.String(255))
    subject_key: Mapped[str | None] = mapped_column(sa.String(128))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class EvolutionCaseSignal(Base):
    __tablename__ = "evolution_case_signals"
    __table_args__ = (
        sa.ForeignKeyConstraint(
            ["project_id", "case_id"],
            [f"{SCHEMA}.evolution_cases.project_id", f"{SCHEMA}.evolution_cases.case_id"],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "signal_id"],
            [
                f"{SCHEMA}.evolution_signals.project_id",
                f"{SCHEMA}.evolution_signals.signal_id",
            ],
        ),
        {"schema": SCHEMA},
    )
    project_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    case_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    signal_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    linked_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class EvolutionRevisionSource(Base):
    __tablename__ = "evolution_revision_sources"
    __table_args__ = (
        sa.CheckConstraint("consent_version > 0", name="consent_version"),
        sa.UniqueConstraint(
            "project_id", "revision_id", "source_type", "source_id", name="uq_evolution_rev_source"
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id", "revision_id"],
            [
                "distillation_revisions.project_id",
                "distillation_revisions.proposal_id",
                "distillation_revisions.revision_id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "signal_id"],
            [f"{SCHEMA}.evolution_signals.project_id", f"{SCHEMA}.evolution_signals.signal_id"],
        ),
        {"schema": SCHEMA},
    )
    id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64))
    proposal_id: Mapped[str] = mapped_column(sa.String(64))
    revision_id: Mapped[str] = mapped_column(sa.String(64))
    signal_id: Mapped[str | None] = mapped_column(sa.String(64))
    source_type: Mapped[str] = mapped_column(sa.String(32))
    source_id: Mapped[str] = mapped_column(sa.String(128))
    source_version: Mapped[str] = mapped_column(sa.String(128), server_default="")
    consent_version: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    evidence_role: Mapped[str] = mapped_column(sa.String(32))
    required: Mapped[bool] = mapped_column(sa.Boolean, server_default=sa.true())
    frozen_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class EvolutionRejection(Base):
    __tablename__ = "evolution_rejections"
    __table_args__ = (
        sa.Index("ix_evolution_rejections_key", "project_id", "rejection_key"),
        sa.ForeignKeyConstraint(
            ["project_id", "case_id"],
            [f"{SCHEMA}.evolution_cases.project_id", f"{SCHEMA}.evolution_cases.case_id"],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id"],
            ["distillation_proposals.project_id", "distillation_proposals.proposal_id"],
        ),
        {"schema": SCHEMA},
    )
    rejection_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("projects.project_id"))
    rejection_key: Mapped[str] = mapped_column(sa.String(128))
    operation_digest: Mapped[str] = mapped_column(sa.String(64))
    case_id: Mapped[str | None] = mapped_column(sa.String(64))
    proposal_id: Mapped[str | None] = mapped_column(sa.String(64))
    reason: Mapped[str] = mapped_column(sa.Text)
    rejected_by_user_id: Mapped[str] = mapped_column(sa.String(64))
    rejected_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    expires_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))


class DomainAssignment(Base):
    __tablename__ = "domain_assignments"
    __table_args__ = {"schema": SCHEMA}
    project_id: Mapped[str] = mapped_column(
        sa.String(64), sa.ForeignKey("projects.project_id"), primary_key=True
    )
    domain_key: Mapped[str] = mapped_column(sa.String(128), primary_key=True)
    ontology_file_path: Mapped[str] = mapped_column(sa.String(255))
    owner_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    description: Mapped[str | None] = mapped_column(sa.Text)
    updated_by_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class CliEvolutionClue(Base):
    __tablename__ = "cli_evolution_clues"
    __table_args__ = (
        sa.CheckConstraint("consent_version > 0", name="consent_version"),
        sa.CheckConstraint("state IN ('ACTIVE', 'REVOKED')", name="state"),
        sa.Index("ix_cli_evolution_clues_user", "project_id", "user_id", "state"),
        {"schema": SCHEMA},
    )
    clue_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("projects.project_id"))
    user_id: Mapped[str] = mapped_column(sa.String(64))
    mcp_session_hash: Mapped[str | None] = mapped_column(sa.String(128))
    turn_id: Mapped[str | None] = mapped_column(sa.String(64))
    release_id: Mapped[str | None] = mapped_column(sa.String(64))
    question_redacted: Mapped[str] = mapped_column(sa.Text)
    selected_option_key: Mapped[str | None] = mapped_column(sa.String(128))
    selected_ref: Mapped[str | None] = mapped_column(sa.String(255))
    context_json: Mapped[str] = mapped_column(sa.Text, server_default="{}")
    consent_version: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    state: Mapped[str] = mapped_column(sa.String(24), server_default="ACTIVE")
    revoked_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    revoked_by_user_id: Mapped[str | None] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class ZoneCCommitGroup(Base):
    __tablename__ = "zone_c_commit_groups"
    __table_args__ = (
        sa.CheckConstraint(
            "state IN ('OPEN', 'SEALED', 'COMMITTING', 'COMMITTED', 'ABORTED', 'NEEDS_RECONCILE')",
            name="state",
        ),
        sa.CheckConstraint(
            "delivery_mode IN ('approve_handoff', 'approve_commit', 'approve_publish', 'none')",
            name="delivery_mode",
        ),
        sa.CheckConstraint("member_count >= 0", name="member_count"),
        sa.UniqueConstraint(
            "project_id",
            "requested_by_user_id",
            "idempotency_key",
            name="uq_commit_group_idempotency",
        ),
        sa.UniqueConstraint("project_id", "group_id", name="uq_commit_group_project_group"),
        sa.ForeignKeyConstraint(
            ["project_id", "commit_job_id"],
            ["background_jobs.project_id", "background_jobs.job_id"],
        ),
        {"schema": SCHEMA},
    )
    group_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("projects.project_id"))
    state: Mapped[str] = mapped_column(sa.String(24))
    requested_by_user_id: Mapped[str] = mapped_column(sa.String(64))
    idempotency_key: Mapped[str] = mapped_column(sa.String(128))
    request_digest: Mapped[str] = mapped_column(sa.String(64))
    delivery_mode: Mapped[str] = mapped_column(sa.String(24))
    base_c_commit: Mapped[str] = mapped_column(sa.String(64))
    prepared_commit_oid: Mapped[str | None] = mapped_column(sa.String(64))
    committed_sha: Mapped[str | None] = mapped_column(sa.String(64))
    commit_job_id: Mapped[str | None] = mapped_column(sa.String(64))
    member_count: Mapped[int] = mapped_column(sa.Integer, server_default="0")
    sealed_digest: Mapped[str | None] = mapped_column(sa.String(64))
    error_code: Mapped[str | None] = mapped_column(sa.String(64))
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    sealed_at: Mapped[datetime | None] = mapped_column(sa.DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class ZoneCCommitGroupMember(Base):
    __tablename__ = "zone_c_commit_group_members"
    __table_args__ = (
        sa.CheckConstraint("revision > 0", name="revision"),
        sa.CheckConstraint("state IN ('HELD', 'SEALED', 'COMMITTED', 'ABORTED')", name="state"),
        sa.ForeignKeyConstraint(
            ["project_id", "group_id"],
            [
                f"{SCHEMA}.zone_c_commit_groups.project_id",
                f"{SCHEMA}.zone_c_commit_groups.group_id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id", "revision", "revision_id"],
            [
                "distillation_revisions.project_id",
                "distillation_revisions.proposal_id",
                "distillation_revisions.revision",
                "distillation_revisions.revision_id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id", "revision", "decision_id"],
            [
                "distillation_decisions.project_id",
                "distillation_decisions.proposal_id",
                "distillation_decisions.revision",
                "distillation_decisions.decision_id",
            ],
        ),
        {"schema": SCHEMA},
    )
    project_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    group_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    proposal_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    revision: Mapped[int] = mapped_column(sa.Integer, primary_key=True)
    revision_id: Mapped[str] = mapped_column(sa.String(64))
    decision_id: Mapped[str] = mapped_column(sa.String(64))
    approved_by_user_id: Mapped[str] = mapped_column(sa.String(64))
    manifest_sha256: Mapped[str] = mapped_column(sa.String(64))
    evidence_sha256: Mapped[str] = mapped_column(sa.String(64))
    write_set_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    read_set_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    state: Mapped[str] = mapped_column(sa.String(24), server_default="HELD")
    added_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))


class ColdstartSqlTemplate(Base):
    __tablename__ = "coldstart_sql_templates"
    __table_args__ = (
        sa.CheckConstraint("distinct_source_count > 0", name="distinct_source_count"),
        sa.CheckConstraint(
            "status IN ('DISCOVERED', 'MAPPED', 'PROMOTED', 'IGNORED')", name="status"
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "b_batch_id"],
            ["dtb_pull_batches.project_id", "dtb_pull_batches.batch_id"],
        ),
        sa.UniqueConstraint(
            "project_id", "b_batch_id", "pattern_hash", name="uq_coldstart_sql_template"
        ),
        {"schema": SCHEMA},
    )
    template_id: Mapped[str] = mapped_column(sa.String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(sa.String(64), sa.ForeignKey("projects.project_id"))
    b_batch_id: Mapped[str] = mapped_column(sa.String(64))
    pattern_hash: Mapped[str] = mapped_column(sa.String(64))
    normalized_template: Mapped[str] = mapped_column(sa.Text)
    tables_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    columns_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    joins_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    filters_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    aggregations_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    distinct_source_count: Mapped[int] = mapped_column(sa.Integer, server_default="1")
    source_hashes_json: Mapped[str] = mapped_column(sa.Text, server_default="[]")
    status: Mapped[str] = mapped_column(sa.String(24), server_default="DISCOVERED")
    created_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(sa.DateTime(timezone=True))
