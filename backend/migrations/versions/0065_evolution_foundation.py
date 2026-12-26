"""Project-scoped evolution governance and personal feedback receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0065_evolution_foundation"
down_revision = "0064_user_directory"

_SCHEMA = "semantica_evolution"
_GRAIN = "zone_b_grain_declarations"
_POLICY = "project_evolution_policies"
_BUDGET = "project_daily_budgets"
_TABLES = (_GRAIN, _POLICY, _BUDGET)
_INDEXES = (
    ("uq_feedback_mentions_receipt_id", "feedback_mentions", ["receipt_id"]),
    ("uq_distillation_project_revision", "distillation_revisions", ["project_id", "revision_id"]),
    ("uq_zone_b_project_snapshot", "zone_b_table_snapshots", ["project_id", "snapshot_table_id"]),
)


def _columns():
    return {
        "feedback_items": (
            sa.Column("content_version", sa.Integer, nullable=False, server_default="1"),
            sa.Column("budget_epoch", sa.Integer, nullable=False, server_default="0"),
            sa.Column("error_code", sa.String(64)),
        ),
        "feedback_mentions": (
            sa.Column("receipt_id", sa.String(64)),
            sa.Column("registration_kind", sa.String(24)),
            sa.Column("auto_draft_triggered", sa.Boolean),
            sa.Column("personal_disposition", sa.String(32)),
            sa.Column("adopted_release_id", sa.String(64)),
        ),
        "ticket_transfers": (sa.Column("feedback_id", sa.String(64)),),
    }


def _create_tables(schema):
    def project(*, primary=False):
        return sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey("projects.project_id"),
            primary_key=primary,
            nullable=False,
        )

    def required(name, kind, default=None):
        return sa.Column(name, kind, nullable=False, server_default=default)

    options = dict(schema=schema, if_not_exists=True)
    op.create_table(
        _GRAIN,
        sa.Column("declaration_id", sa.String(64), primary_key=True),
        project(),
        required("batch_id", sa.String(64)),
        required("table_fqn", sa.String(255)),
        required("scope_hash", sa.String(64)),
        required("schema_core_hash", sa.String(64)),
        required("grain_columns_json", sa.Text),
        required("grain_digest", sa.String(64)),
        sa.Column("business_meaning", sa.Text),
        required("evidence_refs_json", sa.Text, "[]"),
        required("state", sa.String(24)),
        required("version", sa.Integer, "1"),
        required("confirmed_by_user_id", sa.String(64)),
        required("confirmed_at", sa.DateTime(timezone=True)),
        sa.Column("revoked_by_user_id", sa.String(64)),
        sa.Column("revoked_at", sa.DateTime(timezone=True)),
        sa.Column("supersedes_id", sa.String(64)),
        sa.CheckConstraint("state IN ('CONFIRMED','REVOKED','STALE','SUPERSEDED')", name="state"),
        sa.CheckConstraint("version > 0", name="version"),
        **options,
    )
    live = sa.text("state = 'CONFIRMED'")
    op.create_index(
        "uq_live_grain_declaration",
        _GRAIN,
        ["project_id", "batch_id", "table_fqn", "scope_hash", "schema_core_hash"],
        unique=True,
        sqlite_where=live,
        postgresql_where=live,
        **options,
    )
    op.create_table(
        _POLICY,
        project(primary=True),
        required("approval_mode", sa.String(24), "manual_all"),
        required("auto_alignment_on_b_drift", sa.Boolean, sa.false()),
        required("daily_llm_call_budget", sa.Integer, "200"),
        required("budget_timezone", sa.String(64), "Asia/Shanghai"),
        required("policy_version", sa.Integer, "1"),
        sa.Column("updated_by_user_id", sa.String(64)),
        required("updated_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("approval_mode IN ('manual_all','tiered_auto')", name="approval_mode"),
        sa.CheckConstraint("daily_llm_call_budget >= 0", name="daily_budget"),
        sa.CheckConstraint("policy_version > 0", name="policy_version"),
        **options,
    )
    op.create_table(
        _BUDGET,
        project(primary=True),
        sa.Column("budget_date", sa.String(16), primary_key=True),
        required("settled_calls", sa.Integer, "0"),
        required("reserved_calls", sa.Integer, "0"),
        required("unknown_calls", sa.Integer, "0"),
        required("p0_reserved_floor", sa.Integer, "10"),
        required("reservations", sa.JSON, "{}"),
        required("updated_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint(
            "settled_calls >= 0 AND reserved_calls >= 0 AND unknown_calls >= 0 "
            "AND p0_reserved_floor >= 0",
            name="nonnegative",
        ),
        **options,
    )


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
    op.execute(
        "DROP POLICY IF EXISTS evolution_builder_read ON "
        "semantica_evolution.zone_b_grain_declarations"
    )
    op.execute(
        "CREATE POLICY evolution_builder_read ON semantica_evolution.zone_b_grain_declarations "
        f"FOR SELECT USING ({scope} AND current_user = 'semantica_builder')"
    )
    op.execute("""
        DO $$ BEGIN
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'semantica_runtime') THEN
            GRANT USAGE ON SCHEMA semantica_evolution TO semantica_runtime;
            GRANT SELECT, INSERT, UPDATE ON semantica_evolution.zone_b_grain_declarations,
              semantica_evolution.project_evolution_policies,
              semantica_evolution.project_daily_budgets TO semantica_runtime;
          END IF;
          IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'semantica_builder') THEN
            GRANT USAGE ON SCHEMA semantica_evolution TO semantica_builder;
            REVOKE ALL ON semantica_evolution.zone_b_grain_declarations,
              semantica_evolution.project_evolution_policies,
              semantica_evolution.project_daily_budgets FROM semantica_builder;
            GRANT SELECT (project_id, declaration_id, batch_id, table_fqn, scope_hash,
              schema_core_hash, grain_digest, state, version)
              ON semantica_evolution.zone_b_grain_declarations TO semantica_builder;
          END IF;
        END $$
    """)


def upgrade():
    pg = op.get_context().dialect.name == "postgresql"
    if pg:
        op.execute("CREATE SCHEMA IF NOT EXISTS semantica_evolution")
    _create_tables(_SCHEMA if pg else None)
    if pg:
        _secure_tables()
    for table, columns in _columns().items():
        existing = (
            set() if pg else {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        )
        for column in columns:
            if column.name not in existing:
                op.add_column(table, column, if_not_exists=pg)
    for name, table, columns in _INDEXES:
        op.create_index(name, table, columns, unique=True, if_not_exists=True)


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


def _guard_columns(table, pg):
    # The same guard must also work when replaying a partially completed downgrade.
    if pg:
        op.execute(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE")
    else:
        existing = {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
    for column in _columns()[table]:
        key = column.name
        predicate = {"content_version": "!= 1", "budget_epoch": "!= 0"}.get(key, "IS NOT NULL")
        if pg:
            op.execute(f"""
                DO $$ BEGIN
                  IF EXISTS (SELECT FROM pg_attribute WHERE attrelid = '{table}'::regclass
                             AND attname = '{key}' AND NOT attisdropped) THEN
                    IF EXISTS (SELECT FROM {table} WHERE {key} {predicate}) THEN
                      RAISE EXCEPTION 'Cannot downgrade: {table}.{key} contains governance data';
                    END IF;
                  END IF;
                END $$
            """)
        elif key in existing and op.get_bind().scalar(
            sa.select(sa.literal(1))
            .select_from(sa.table(table))
            .where(sa.text(f"{key} {predicate}"))
            .limit(1)
        ):
            raise RuntimeError(f"Cannot downgrade: {table}.{key} contains governance data")


def downgrade():
    pg = op.get_context().dialect.name == "postgresql"
    if not pg and not op.get_bind().connection.driver_connection.in_transaction:
        op.get_bind().exec_driver_sql("BEGIN IMMEDIATE")
    for table in (*_TABLES, *_columns()):
        try:
            if table in _TABLES:
                _guard_empty(table, pg)
            else:
                _guard_columns(table, pg)
        except sa.exc.DBAPIError as exc:
            if "contains governance data" in str(exc.orig):
                raise RuntimeError(f"Cannot downgrade: {table} contains governance data") from exc
            raise
    for name, table, _ in reversed(_INDEXES):
        op.drop_index(name, table_name=table, if_exists=True)
    for table, columns in reversed(_columns().items()):
        existing = (
            set() if pg else {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}
        )
        for column in reversed(columns):
            if pg or column.name in existing:
                op.drop_column(table, column.name, if_exists=pg)
    for table in reversed(_TABLES):
        op.drop_table(table, schema=_SCHEMA if pg else None, if_exists=True)
    if pg:
        op.execute("DROP SCHEMA IF EXISTS semantica_evolution")
