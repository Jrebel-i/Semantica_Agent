"""Evolution cases and clues."""

import sqlalchemy as sa
from alembic import op

revision = "0067_evolution_cases_and_clues"
down_revision = "0066_grain_declaration_rls"
_SCHEMA = "semantica_evolution"
_TABLES = (
    "evolution_cases",
    "evolution_signals",
    "evolution_case_signals",
    "evolution_revision_sources",
    "evolution_rejections",
    "domain_assignments",
    "cli_evolution_clues",
)


_PARENT_INDEXES = (
    (
        "uq_distillation_proposals_project_proposal",
        "distillation_proposals",
        ["project_id", "proposal_id"],
    ),
    (
        "uq_distillation_revisions_proj_prop_rev_id",
        "distillation_revisions",
        ["project_id", "proposal_id", "revision_id"],
    ),
    (
        "uq_distillation_revisions_proj_prop_num_id",
        "distillation_revisions",
        ["project_id", "proposal_id", "revision", "revision_id"],
    ),
    (
        "uq_distillation_decisions_proj_prop_num_id",
        "distillation_decisions",
        ["project_id", "proposal_id", "revision", "decision_id"],
    ),
)


def upgrade():
    pg = op.get_context().dialect.name == "postgresql"
    schema = _SCHEMA if pg else None
    public = "public." if pg else ""
    local = f"{schema}." if pg else ""
    options = dict(schema=schema, if_not_exists=True)
    for name, table, columns in _PARENT_INDEXES:
        op.create_index(
            name, table, columns, schema="public" if pg else None, unique=True, if_not_exists=True
        )
    op.create_table(
        "evolution_cases",
        sa.Column("case_id", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey(public + "projects.project_id"),
            nullable=False,
        ),
        sa.Column("subject_key", sa.String(128), nullable=False),
        sa.Column("target_ref", sa.String(255), nullable=True),
        sa.Column("target_kind", sa.String(48), nullable=True),
        sa.Column("domain_key", sa.String(128), nullable=True),
        sa.Column("effective_from", sa.String(32), nullable=True),
        sa.Column("effective_to", sa.String(32), nullable=True),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("priority", sa.String(8), server_default="P2", nullable=False),
        sa.Column("generation", sa.Integer, server_default="1", nullable=False),
        sa.Column("owner_user_id", sa.String(64), nullable=True),
        sa.Column("active_proposal_id", sa.String(64), nullable=True),
        sa.Column("disposition", sa.String(32), nullable=True),
        sa.Column("disposition_reason", sa.Text, nullable=True),
        sa.Column("signal_count", sa.Integer, server_default="0", nullable=False),
        sa.Column("distinct_user_count", sa.Integer, server_default="0", nullable=False),
        sa.Column("conflict_flag", sa.Boolean, server_default=sa.false(), nullable=False),
        sa.Column("last_signal_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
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
            [
                public + "distillation_proposals.project_id",
                public + "distillation_proposals.proposal_id",
            ],
        ),
        **options,
    )
    active = sa.text("state NOT IN ('VERIFIED_RESOLVED', 'CLOSED')")
    op.create_index(
        "uq_active_evolution_case",
        "evolution_cases",
        ["project_id", "subject_key"],
        unique=True,
        sqlite_where=active,
        postgresql_where=active,
        **options,
    )
    op.create_table(
        "evolution_signals",
        sa.Column("signal_id", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey(public + "projects.project_id"),
            nullable=False,
        ),
        sa.Column("source_key", sa.String(128), nullable=False),
        sa.Column("channel", sa.String(32), nullable=False),
        sa.Column("source_ref", sa.String(255), nullable=True),
        sa.Column("actor_user_id", sa.String(64), nullable=True),
        sa.Column("evidence_role", sa.String(32), nullable=False),
        sa.Column("payload_json", sa.Text, server_default="{}", nullable=False),
        sa.Column("redacted_summary", sa.Text, nullable=True),
        sa.Column("target_ref", sa.String(255), nullable=True),
        sa.Column("subject_key", sa.String(128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "evidence_role IN ('BUSINESS_DEFINITION', 'BUSINESS_EXCEPTION', 'USAGE_HINT', "
            "'PHYSICAL_EXISTENCE', 'LINEAGE_SUPPORT', 'GRAIN_PROOF', 'JOIN_PROOF', "
            "'HUMAN_CONFIRMATION')",
            name="evidence_role",
        ),
        sa.UniqueConstraint("project_id", "source_key", name="uq_evolution_signals_source"),
        sa.UniqueConstraint("project_id", "signal_id", name="uq_evolution_signals_project_signal"),
        **options,
    )
    op.create_table(
        "evolution_case_signals",
        sa.Column("project_id", sa.String(64), primary_key=True),
        sa.Column("case_id", sa.String(64), primary_key=True),
        sa.Column("signal_id", sa.String(64), primary_key=True),
        sa.Column("linked_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["project_id", "case_id"],
            [local + "evolution_cases.project_id", local + "evolution_cases.case_id"],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "signal_id"],
            [local + "evolution_signals.project_id", local + "evolution_signals.signal_id"],
        ),
        **options,
    )
    op.create_table(
        "evolution_revision_sources",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("proposal_id", sa.String(64), nullable=False),
        sa.Column("revision_id", sa.String(64), nullable=False),
        sa.Column("signal_id", sa.String(64), nullable=True),
        sa.Column("source_type", sa.String(32), nullable=False),
        sa.Column("source_id", sa.String(128), nullable=False),
        sa.Column("source_version", sa.String(128), server_default="", nullable=False),
        sa.Column("consent_version", sa.Integer, server_default="1", nullable=False),
        sa.Column("evidence_role", sa.String(32), nullable=False),
        sa.Column("required", sa.Boolean, server_default=sa.true(), nullable=False),
        sa.Column("frozen_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("consent_version > 0", name="consent_version"),
        sa.UniqueConstraint(
            "project_id", "revision_id", "source_type", "source_id", name="uq_evolution_rev_source"
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id", "revision_id"],
            [
                public + "distillation_revisions.project_id",
                public + "distillation_revisions.proposal_id",
                public + "distillation_revisions.revision_id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "signal_id"],
            [local + "evolution_signals.project_id", local + "evolution_signals.signal_id"],
        ),
        **options,
    )
    op.create_table(
        "evolution_rejections",
        sa.Column("rejection_id", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey(public + "projects.project_id"),
            nullable=False,
        ),
        sa.Column("rejection_key", sa.String(128), nullable=False),
        sa.Column("operation_digest", sa.String(64), nullable=False),
        sa.Column("case_id", sa.String(64), nullable=True),
        sa.Column("proposal_id", sa.String(64), nullable=True),
        sa.Column("reason", sa.Text, nullable=False),
        sa.Column("rejected_by_user_id", sa.String(64), nullable=False),
        sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["project_id", "case_id"],
            [local + "evolution_cases.project_id", local + "evolution_cases.case_id"],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id"],
            [
                public + "distillation_proposals.project_id",
                public + "distillation_proposals.proposal_id",
            ],
        ),
        **options,
    )
    op.create_index(
        "ix_evolution_rejections_key",
        "evolution_rejections",
        ["project_id", "rejection_key"],
        **options,
    )
    op.create_table(
        "domain_assignments",
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey(public + "projects.project_id"),
            primary_key=True,
        ),
        sa.Column("domain_key", sa.String(128), primary_key=True),
        sa.Column("ontology_file_path", sa.String(255), nullable=False),
        sa.Column("owner_user_id", sa.String(64), nullable=True),
        sa.Column("description", sa.Text, nullable=True),
        sa.Column("updated_by_user_id", sa.String(64), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        **options,
    )
    op.create_table(
        "cli_evolution_clues",
        sa.Column("clue_id", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey(public + "projects.project_id"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("mcp_session_hash", sa.String(128), nullable=True),
        sa.Column("turn_id", sa.String(64), nullable=True),
        sa.Column("release_id", sa.String(64), nullable=True),
        sa.Column("question_redacted", sa.Text, nullable=False),
        sa.Column("selected_option_key", sa.String(128), nullable=True),
        sa.Column("selected_ref", sa.String(255), nullable=True),
        sa.Column("context_json", sa.Text, server_default="{}", nullable=False),
        sa.Column("consent_version", sa.Integer, server_default="1", nullable=False),
        sa.Column("state", sa.String(24), server_default="ACTIVE", nullable=False),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_by_user_id", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("consent_version > 0", name="consent_version"),
        sa.CheckConstraint("state IN ('ACTIVE', 'REVOKED')", name="state"),
        **options,
    )
    op.create_index(
        "ix_cli_evolution_clues_user",
        "cli_evolution_clues",
        ["project_id", "user_id", "state"],
        **options,
    )
    if pg:
        _secure_tables()


def _secure_tables():
    scope = (
        "project_id = NULLIF(current_setting('semantica.project_id', true), '') "
        "AND current_setting('semantica.evolution_scope', true) = 'authorized'"
    )
    runtime = f"{scope} AND current_user = 'semantica_runtime'"
    for table in _TABLES:
        name = f"{_SCHEMA}.{table}"
        op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS evolution_project_scope ON {name}")
        op.execute(
            f"CREATE POLICY evolution_project_scope ON {name} "
            f"USING ({runtime}) WITH CHECK ({runtime})"
        )

        op.execute(f"""
            DO $$ BEGIN
              IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'semantica_runtime') THEN
                GRANT SELECT, INSERT, UPDATE ON {name} TO semantica_runtime;
              END IF;
              IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'semantica_builder') THEN
                REVOKE ALL ON {name} FROM semantica_builder;
              END IF;
            END $$
        """)


def _guard_empty(table, pg):
    if pg:
        # The owner is subject to FORCE too. Keep the exclusive lock until DROP and
        # restore FORCE before reporting a refusal, even when the caller catches it.
        name = f"{_SCHEMA}.{table}"
        op.execute(f"""
            DO $$ DECLARE populated boolean; BEGIN
              IF to_regclass('{name}') IS NOT NULL THEN
                ALTER TABLE {name} NO FORCE ROW LEVEL SECURITY;
                SELECT EXISTS (SELECT FROM {name}) INTO populated;
                ALTER TABLE {name} FORCE ROW LEVEL SECURITY;
                IF populated THEN
                  RAISE EXCEPTION 'Cannot downgrade: {name} contains governance data';
                END IF;
              END IF;
            END $$
        """)
    elif sa.inspect(op.get_bind()).has_table(table) and op.get_bind().scalar(
        sa.select(sa.literal(1)).select_from(sa.table(table)).limit(1)
    ):
        raise RuntimeError(f"Cannot downgrade: {table} contains governance data")


def downgrade():
    pg = op.get_context().dialect.name == "postgresql"
    if not pg and not op.get_bind().connection.driver_connection.in_transaction:
        op.get_bind().exec_driver_sql("BEGIN IMMEDIATE")
    for table in _TABLES:
        try:
            _guard_empty(table, pg)
        except sa.exc.DBAPIError as exc:
            if "contains governance data" in str(exc.orig):
                raise RuntimeError(f"Cannot downgrade: {table} contains governance data") from exc
            raise
    for table in reversed(_TABLES):
        op.drop_table(table, schema=_SCHEMA if pg else None, if_exists=True)
    for name, table, _ in reversed(_PARENT_INDEXES):
        op.drop_index(name, table_name=table, schema="public" if pg else None, if_exists=True)
