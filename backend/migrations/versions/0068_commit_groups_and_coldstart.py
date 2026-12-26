"""Commit groups and coldstart."""

import sqlalchemy as sa
from alembic import op

revision = "0068_commit_groups_and_coldstart"
down_revision = "0067_evolution_cases_and_clues"
_SCHEMA = "semantica_evolution"
_TABLES = ("zone_c_commit_groups", "zone_c_commit_group_members", "coldstart_sql_templates")
_BUILDER = {
    "zone_c_commit_groups": (
        "project_id, group_id, state, base_c_commit, committed_sha, sealed_digest, member_count"
    ),
    "zone_c_commit_group_members": (
        "project_id, group_id, proposal_id, revision, revision_id, decision_id, "
        "approved_by_user_id, manifest_sha256, evidence_sha256, state"
    ),
}


_PARENT_INDEXES = (
    ("uq_background_jobs_project_job", "background_jobs", ["project_id", "job_id"]),
    ("uq_dtb_pull_batches_project_batch", "dtb_pull_batches", ["project_id", "batch_id"]),
)
_BUDGET_POLICIES = (
    ("project_evolution_policies", "budget_runtime_policy_read", "SELECT"),
    ("project_daily_budgets", "budget_runtime_ledger", "ALL"),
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
        "zone_c_commit_groups",
        sa.Column("group_id", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey(public + "projects.project_id"),
            nullable=False,
        ),
        sa.Column("state", sa.String(24), nullable=False),
        sa.Column("requested_by_user_id", sa.String(64), nullable=False),
        sa.Column("idempotency_key", sa.String(128), nullable=False),
        sa.Column("request_digest", sa.String(64), nullable=False),
        sa.Column("delivery_mode", sa.String(24), nullable=False),
        sa.Column("base_c_commit", sa.String(64), nullable=False),
        sa.Column("prepared_commit_oid", sa.String(64), nullable=True),
        sa.Column("committed_sha", sa.String(64), nullable=True),
        sa.Column("commit_job_id", sa.String(64), nullable=True),
        sa.Column("member_count", sa.Integer, server_default="0", nullable=False),
        sa.Column("sealed_digest", sa.String(64), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("sealed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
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
            [public + "background_jobs.project_id", public + "background_jobs.job_id"],
        ),
        **options,
    )
    op.create_table(
        "zone_c_commit_group_members",
        sa.Column("project_id", sa.String(64), primary_key=True),
        sa.Column("group_id", sa.String(64), primary_key=True),
        sa.Column("proposal_id", sa.String(64), primary_key=True),
        sa.Column("revision", sa.Integer, primary_key=True),
        sa.Column("revision_id", sa.String(64), nullable=False),
        sa.Column("decision_id", sa.String(64), nullable=False),
        sa.Column("approved_by_user_id", sa.String(64), nullable=False),
        sa.Column("manifest_sha256", sa.String(64), nullable=False),
        sa.Column("evidence_sha256", sa.String(64), nullable=False),
        sa.Column("write_set_json", sa.Text, server_default="[]", nullable=False),
        sa.Column("read_set_json", sa.Text, server_default="[]", nullable=False),
        sa.Column("state", sa.String(24), server_default="HELD", nullable=False),
        sa.Column("added_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("revision > 0", name="revision"),
        sa.CheckConstraint("state IN ('HELD', 'SEALED', 'COMMITTED', 'ABORTED')", name="state"),
        sa.ForeignKeyConstraint(
            ["project_id", "group_id"],
            [local + "zone_c_commit_groups.project_id", local + "zone_c_commit_groups.group_id"],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id", "revision", "revision_id"],
            [
                public + "distillation_revisions.project_id",
                public + "distillation_revisions.proposal_id",
                public + "distillation_revisions.revision",
                public + "distillation_revisions.revision_id",
            ],
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "proposal_id", "revision", "decision_id"],
            [
                public + "distillation_decisions.project_id",
                public + "distillation_decisions.proposal_id",
                public + "distillation_decisions.revision",
                public + "distillation_decisions.decision_id",
            ],
        ),
        **options,
    )
    op.create_table(
        "coldstart_sql_templates",
        sa.Column("template_id", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey(public + "projects.project_id"),
            nullable=False,
        ),
        sa.Column("b_batch_id", sa.String(64), nullable=False),
        sa.Column("pattern_hash", sa.String(64), nullable=False),
        sa.Column("normalized_template", sa.Text, nullable=False),
        sa.Column("tables_json", sa.Text, server_default="[]", nullable=False),
        sa.Column("columns_json", sa.Text, server_default="[]", nullable=False),
        sa.Column("joins_json", sa.Text, server_default="[]", nullable=False),
        sa.Column("filters_json", sa.Text, server_default="[]", nullable=False),
        sa.Column("aggregations_json", sa.Text, server_default="[]", nullable=False),
        sa.Column("distinct_source_count", sa.Integer, server_default="1", nullable=False),
        sa.Column("source_hashes_json", sa.Text, server_default="[]", nullable=False),
        sa.Column("status", sa.String(24), server_default="DISCOVERED", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("distinct_source_count > 0", name="distinct_source_count"),
        sa.CheckConstraint(
            "status IN ('DISCOVERED', 'MAPPED', 'PROMOTED', 'IGNORED')", name="status"
        ),
        sa.UniqueConstraint(
            "project_id", "b_batch_id", "pattern_hash", name="uq_coldstart_sql_template"
        ),
        sa.ForeignKeyConstraint(
            ["project_id", "b_batch_id"],
            [public + "dtb_pull_batches.project_id", public + "dtb_pull_batches.batch_id"],
        ),
        **options,
    )
    if pg:
        _secure_tables()
        predicate = (
            "project_id = NULLIF(current_setting('semantica.project_id', true), '') "
            "AND current_setting('semantica.budget_scope', true) = 'job_budget' "
            "AND current_user = 'semantica_runtime'"
        )
        for table, policy, command in _BUDGET_POLICIES:
            name = f"{_SCHEMA}.{table}"
            op.execute(f"DROP POLICY IF EXISTS {policy} ON {name}")
            check = f" WITH CHECK ({predicate})" if command == "ALL" else ""
            op.execute(f"CREATE POLICY {policy} ON {name} FOR {command} USING ({predicate}){check}")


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
    for table, columns in _BUILDER.items():
        name = f"{_SCHEMA}.{table}"
        op.execute(f"DROP POLICY IF EXISTS evolution_builder_read ON {name}")
        op.execute(
            f"CREATE POLICY evolution_builder_read ON {name} "
            f"FOR SELECT USING ({scope} AND current_user = 'semantica_builder')"
        )
        op.execute(f"""
            DO $$ BEGIN
              IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'semantica_builder') THEN
                GRANT SELECT ({columns}) ON {name} TO semantica_builder;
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
    if pg:
        for table, policy, _ in _BUDGET_POLICIES:
            op.execute(f"DROP POLICY IF EXISTS {policy} ON {_SCHEMA}.{table}")
    for table in reversed(_TABLES):
        op.drop_table(table, schema=_SCHEMA if pg else None, if_exists=True)
    for name, table, _ in reversed(_PARENT_INDEXES):
        op.drop_index(name, table_name=table, schema="public" if pg else None, if_exists=True)
