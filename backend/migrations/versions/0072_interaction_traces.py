"""Private web and explicitly delegated client interactions."""

import sqlalchemy as sa
from alembic import op

revision = "0072_interaction_traces"
down_revision = "0071_zone_bc_reconcile_schema"

TABLE = "interaction_traces"
SA = "mcp_service_accounts"
FLAG = "allow_interaction_upload"


def upgrade():
    pg = op.get_context().dialect.name == "postgresql"
    for table, schema in (
        (SA, None),
        ("project_evolution_policies", "semantica_evolution" if pg else None),
    ):
        if pg or FLAG not in {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}:
            op.add_column(
                table,
                sa.Column(FLAG, sa.Boolean, nullable=False, server_default=sa.false()),
                schema=schema,
                if_not_exists=pg,
            )
    op.create_table(
        TABLE,
        sa.Column("trace_id", sa.String(32), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(64),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "user_id",
            sa.String(64),
            sa.ForeignKey("iam_users.user_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("session_id", sa.String(64), nullable=False),
        sa.Column("turn_id", sa.String(96), nullable=False),
        sa.Column("version", sa.Integer, nullable=False),
        sa.Column("release_id", sa.String(32)),
        sa.Column(
            "run_id",
            sa.String(32),
            sa.ForeignKey("chat_runs.run_id", ondelete="CASCADE"),
            unique=True,
        ),
        sa.Column("sa_id", sa.String(64)),
        sa.Column("fingerprint", sa.String(64)),
        sa.Column("question", sa.Text),
        sa.Column("answer", sa.Text),
        sa.Column("sql_attempts", sa.JSON),
        sa.Column("references_json", sa.JSON, nullable=False),
        sa.Column("complete", sa.Boolean, nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("sa_id", "turn_id", "version", name="uq_trace_upload"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_trace_project", TABLE, ["project_id", "completed_at", "trace_id"], if_not_exists=True
    )
    op.create_index("ix_trace_expiry", TABLE, ["expires_at"], if_not_exists=True)
    if pg:
        op.execute("ALTER TABLE public.interaction_traces ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE public.interaction_traces FORCE ROW LEVEL SECURITY")
        op.execute("DROP POLICY IF EXISTS interaction_scope ON public.interaction_traces")
        op.execute("""CREATE POLICY interaction_scope ON public.interaction_traces
        USING (
            current_user = 'semantica_runtime'
            AND project_id = NULLIF(current_setting('semantica.project_id', true), '')
            AND (
                (expires_at > statement_timestamp() AND (
                    current_setting('semantica.trace_scope', true) = 'review'
                    OR current_setting('semantica.trace_scope', true) = 'owner:' || user_id
                ))
                OR (expires_at <= statement_timestamp()
                    AND current_setting('semantica.trace_scope', true) = 'purge')
            )
        )
        WITH CHECK (
            current_user = 'semantica_runtime'
            AND project_id = NULLIF(current_setting('semantica.project_id', true), '')
            AND current_setting('semantica.trace_scope', true) = 'owner:' || user_id
        )""")
        op.execute("""DO $$ BEGIN
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'semantica_runtime') THEN
                GRANT SELECT, INSERT, UPDATE, DELETE ON public.interaction_traces
                    TO semantica_runtime;
            END IF;
            IF EXISTS (SELECT FROM pg_roles WHERE rolname = 'semantica_builder') THEN
                REVOKE ALL ON public.interaction_traces FROM semantica_builder;
            END IF;
        END $$""")


def downgrade():
    if op.get_context().dialect.name == "postgresql":
        op.execute("ALTER TABLE public.interaction_traces NO FORCE ROW LEVEL SECURITY")
        op.execute("""DO $$ BEGIN
            IF EXISTS (SELECT FROM public.interaction_traces) THEN
                RAISE EXCEPTION 'interaction_traces contains private turns';
            END IF;
        END $$""")
    elif op.get_bind().scalar(sa.text("SELECT 1 FROM interaction_traces LIMIT 1")):
        raise RuntimeError("interaction_traces contains private turns")
    op.drop_table(TABLE)
    op.drop_column(SA, FLAG)
    schema = "semantica_evolution" if op.get_context().dialect.name == "postgresql" else None
    op.drop_column("project_evolution_policies", FLAG, schema=schema)
