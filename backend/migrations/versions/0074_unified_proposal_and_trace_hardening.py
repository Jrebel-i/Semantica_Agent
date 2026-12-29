"""Harden trace RLS, add structured synthesis blockers, and make feedback job_id nullable."""

import sqlalchemy as sa
from alembic import op

revision = "0074_unified_proposal_and_trace_hardening"
down_revision = "0073_fixed_review_policy"


def upgrade():
    pg = op.get_context().dialect.name == "postgresql"
    inspector = sa.inspect(op.get_bind())

    run_cols = {c["name"] for c in inspector.get_columns("distillation_synthesis_runs")}
    for name, col in (
        ("blocker_kind", sa.Column("blocker_kind", sa.String(32), nullable=True)),
        ("blocker_code", sa.Column("blocker_code", sa.String(64), nullable=True)),
        ("blocker_details", sa.Column("blocker_details", sa.JSON, nullable=True)),
    ):
        if name not in run_cols:
            op.add_column("distillation_synthesis_runs", col)

    op.create_index(
        "ix_synthesis_blocker_kind",
        "distillation_synthesis_runs",
        ["project_id", "source", "phase", "blocker_kind"],
        if_not_exists=True,
    )

    if pg:
        op.alter_column("feedback_items", "job_id", existing_type=sa.String(64), nullable=True)
    else:
        with op.batch_alter_table("feedback_items") as batch:
            batch.alter_column("job_id", existing_type=sa.String(64), nullable=True)

    # Clean up obsolete placeholder intake jobs created only to satisfy non-null job_id.
    op.execute(
        sa.text(
            "UPDATE feedback_items SET job_id = NULL "
            "WHERE job_id IN (SELECT job_id FROM background_jobs WHERE kind = 'feedback.intake')"
        )
    )
    op.execute(sa.text("DELETE FROM background_jobs WHERE kind = 'feedback.intake'"))

    if pg:
        op.execute("DROP POLICY IF EXISTS interaction_scope ON public.interaction_traces")
        op.execute("DROP POLICY IF EXISTS interaction_select ON public.interaction_traces")
        op.execute("DROP POLICY IF EXISTS interaction_insert ON public.interaction_traces")
        op.execute("DROP POLICY IF EXISTS interaction_update ON public.interaction_traces")
        op.execute("DROP POLICY IF EXISTS interaction_delete ON public.interaction_traces")
        op.execute(
            """CREATE POLICY interaction_select ON public.interaction_traces
            FOR SELECT
            USING (
                current_user = 'semantica_runtime'
                AND project_id = NULLIF(current_setting('semantica.project_id', true), '')
                AND expires_at > statement_timestamp()
                AND (
                    current_setting('semantica.trace_scope', true) = 'review'
                    OR current_setting('semantica.trace_scope', true) = 'owner:' || user_id
                )
            )"""
        )
        op.execute(
            """CREATE POLICY interaction_insert ON public.interaction_traces
            FOR INSERT
            WITH CHECK (
                current_user = 'semantica_runtime'
                AND project_id = NULLIF(current_setting('semantica.project_id', true), '')
                AND current_setting('semantica.trace_scope', true) = 'owner:' || user_id
            )"""
        )
        op.execute(
            """CREATE POLICY interaction_update ON public.interaction_traces
            FOR UPDATE
            USING (
                current_user = 'semantica_runtime'
                AND project_id = NULLIF(current_setting('semantica.project_id', true), '')
                AND expires_at > statement_timestamp()
                AND current_setting('semantica.trace_scope', true) = 'owner:' || user_id
            )
            WITH CHECK (
                current_user = 'semantica_runtime'
                AND project_id = NULLIF(current_setting('semantica.project_id', true), '')
                AND current_setting('semantica.trace_scope', true) = 'owner:' || user_id
            )"""
        )
        op.execute(
            """CREATE POLICY interaction_delete ON public.interaction_traces
            FOR DELETE
            USING (
                current_user = 'semantica_runtime'
                AND project_id = NULLIF(current_setting('semantica.project_id', true), '')
                AND expires_at <= statement_timestamp()
                AND current_setting('semantica.trace_scope', true) = 'purge'
            )"""
        )


def downgrade():
    pg = op.get_context().dialect.name == "postgresql"
    if pg:
        op.execute("DROP POLICY IF EXISTS interaction_select ON public.interaction_traces")
        op.execute("DROP POLICY IF EXISTS interaction_insert ON public.interaction_traces")
        op.execute("DROP POLICY IF EXISTS interaction_update ON public.interaction_traces")
        op.execute("DROP POLICY IF EXISTS interaction_delete ON public.interaction_traces")
        op.execute(
            """CREATE POLICY interaction_scope ON public.interaction_traces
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
            )"""
        )
    op.drop_index("ix_synthesis_blocker_kind", table_name="distillation_synthesis_runs")
    for name in ("blocker_details", "blocker_code", "blocker_kind"):
        op.drop_column("distillation_synthesis_runs", name)
