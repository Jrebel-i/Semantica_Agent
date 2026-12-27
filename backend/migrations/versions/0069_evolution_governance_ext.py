"""Project governance controls, verification history and audit trail."""

import sqlalchemy as sa
from alembic import op

revision = "0069_evolution_governance_ext"
down_revision = "0068_commit_groups_and_coldstart"
_SCHEMA = "semantica_evolution"
_POLICY = "project_evolution_policies"
_RUNS = "evolution_verification_runs"
_AUDITS = "evolution_governance_audits"


def _columns():
    # updated_by_user_id already belongs to 0065.
    return (
        sa.Column("auto_alignment_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
        sa.Column("auto_alignment_actor_user_id", sa.String(64)),
        sa.Column("auto_alignment_daily_cap", sa.Integer, nullable=False, server_default="10"),
        sa.Column("tier0_auto_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
    )


def upgrade():
    pg = op.get_context().dialect.name == "postgresql"
    schema = _SCHEMA if pg else None
    public = "public." if pg else ""
    local = f"{_SCHEMA}." if pg else ""
    existing = set() if pg else {c["name"] for c in sa.inspect(op.get_bind()).get_columns(_POLICY)}
    for column in _columns():
        if column.name not in existing:
            op.add_column(_POLICY, column, schema=schema, if_not_exists=pg)
    if not pg:
        op.create_index(
            "uq_build_project_release",
            "knowledge_builds",
            ["project_id", "release_id"],
            unique=True,
            if_not_exists=True,
        )
    checks = {
        c["name"] for c in sa.inspect(op.get_bind()).get_check_constraints(_POLICY, schema=schema)
    }
    with op.batch_alter_table(_POLICY, schema=schema) as batch:
        for name, condition in [
            ("alignment_cap", "auto_alignment_daily_cap >= 0"),
            (
                "alignment_actor",
                "NOT auto_alignment_enabled OR auto_alignment_actor_user_id IS NOT NULL",
            ),
        ]:
            if f"ck_{_POLICY}_{name}" not in checks:
                batch.create_check_constraint(name, condition)
    options = dict(schema=schema, if_not_exists=True)
    op.create_table(
        _RUNS,
        sa.Column("verification_id", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("case_id", sa.String(64), nullable=False),
        sa.Column("release_id", sa.String(32), nullable=False),
        sa.Column("proposal_id", sa.String(40)),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("verified_by_user_id", sa.String(64)),
        sa.Column("basis", sa.Text),
        sa.Column("recurrence_count", sa.Integer, nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("verified_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("recurrence_count >= 0", name="recurrence_count"),
        sa.ForeignKeyConstraint(
            ["project_id", "release_id"],
            [public + "knowledge_builds.project_id", public + "knowledge_builds.release_id"],
        ),
        sa.CheckConstraint(
            "status IN ('PUBLISHED_UNVERIFIED','VERIFIED_RESOLVED','REGRESSED')", name="status"
        ),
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
        "ix_verification_history", _RUNS, ["project_id", "case_id", "created_at"], **options
    )
    op.create_table(
        _AUDITS,
        sa.Column("audit_id", sa.String(64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey(public + "projects.project_id"),
            nullable=False,
        ),
        sa.Column("actor_user_id", sa.String(64), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("target_key", sa.String(128), nullable=False),
        sa.Column("details_json", sa.Text, nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        **options,
    )
    op.create_index(
        "ix_governance_actions", _AUDITS, ["project_id", "action", "created_at"], **options
    )
    if pg:
        predicate = (
            "project_id = NULLIF(current_setting('semantica.project_id', true), '') "
            "AND current_setting('semantica.evolution_scope', true) = 'authorized' "
            "AND current_user = 'semantica_runtime'"
        )
        for table in (_RUNS, _AUDITS):
            name = f"{_SCHEMA}.{table}"
            op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")
            op.execute(f"ALTER TABLE {name} FORCE ROW LEVEL SECURITY")
            op.execute(f"DROP POLICY IF EXISTS evolution_project_scope ON {name}")
            op.execute(
                f"CREATE POLICY evolution_project_scope ON {name} "
                f"USING ({predicate}) WITH CHECK ({predicate})"
            )
            op.execute(f"""DO $$ BEGIN
                REVOKE ALL ON {name} FROM PUBLIC;
                IF EXISTS (SELECT FROM pg_roles WHERE rolname='semantica_runtime') THEN
                    GRANT SELECT, INSERT, UPDATE ON {name} TO semantica_runtime;
                END IF;
                IF EXISTS (SELECT FROM pg_roles WHERE rolname='semantica_builder') THEN
                    REVOKE ALL ON {name} FROM semantica_builder;
                END IF;
            END $$""")


def downgrade():
    pg = op.get_context().dialect.name == "postgresql"
    schema = _SCHEMA if pg else None
    db = op.get_bind()
    if not pg and not db.connection.driver_connection.in_transaction:
        db.exec_driver_sql("BEGIN IMMEDIATE")
    for table in (_POLICY, _RUNS, _AUDITS):
        predicate = (
            (
                "auto_alignment_enabled OR auto_alignment_actor_user_id IS NOT NULL "
                "OR auto_alignment_daily_cap <> 10 OR tier0_auto_enabled"
            )
            if table == _POLICY
            else "true"
        )
        if pg:
            name = f"{_SCHEMA}.{table}"
            # FORCE also hides rows from the migration owner. Hold the DDL lock through DROP.
            try:
                op.execute(f"""DO $$ DECLARE populated boolean; BEGIN
                    ALTER TABLE {name} NO FORCE ROW LEVEL SECURITY;
                    SELECT EXISTS(SELECT FROM {name} WHERE {predicate}) INTO populated;
                    ALTER TABLE {name} FORCE ROW LEVEL SECURITY;
                    IF populated THEN
                        RAISE EXCEPTION 'Cannot downgrade: {name} contains governance data';
                    END IF;
                END $$""")
            except sa.exc.DBAPIError as exc:
                if "contains governance data" in str(exc.orig):
                    raise RuntimeError(
                        f"Cannot downgrade: {name} contains governance data"
                    ) from exc
                raise
        elif db.scalar(
            sa.select(sa.literal(1)).select_from(sa.table(table)).where(sa.text(predicate)).limit(1)
        ):
            raise RuntimeError(f"Cannot downgrade: {table} contains governance data")
    for table in (_RUNS, _AUDITS):
        op.drop_table(table, schema=schema)
    if not pg:
        op.drop_index("uq_build_project_release", table_name="knowledge_builds")
    with op.batch_alter_table(_POLICY, schema=schema) as batch:
        batch.drop_constraint("alignment_cap", type_="check")
        batch.drop_constraint("alignment_actor", type_="check")
        for column in _columns():
            batch.drop_column(column.name)
