"""Add background_jobs and job_business_effects tables for recoverable execution.

Revision ID: 0003_background_jobs
Revises: 0002_system_events
Create Date: 2026-12-14 03:40:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003_background_jobs"
down_revision: str | Sequence[str] | None = "0002_system_events"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "background_jobs",
        sa.Column("job_id", sa.String(length=64), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("dedupe_key", sa.String(length=128), nullable=False),
        sa.Column("state", sa.String(length=32), nullable=False),
        sa.Column("attempt", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="3"),
        sa.Column("idempotent", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("lease_token", sa.String(length=64), nullable=True),
        sa.Column("lease_until", sa.DateTime(timezone=True), nullable=True),
        sa.Column("user_id", sa.String(length=64), nullable=False),
        sa.Column("input_version", sa.String(length=64), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("result_json", sa.Text(), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("dispatched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("job_id", name=op.f("pk_background_jobs")),
    )
    op.create_index(
        op.f("ix_background_jobs_project_id"), "background_jobs", ["project_id"], unique=False
    )
    op.create_index(op.f("ix_background_jobs_state"), "background_jobs", ["state"], unique=False)
    op.create_index(
        op.f("ix_background_jobs_lease_until"), "background_jobs", ["lease_until"], unique=False
    )
    op.create_index(
        op.f("ix_background_jobs_created_at"), "background_jobs", ["created_at"], unique=False
    )
    op.create_index(
        "uq_background_jobs_active_dedupe",
        "background_jobs",
        ["project_id", "kind", "dedupe_key"],
        unique=True,
        sqlite_where=sa.text(
            "state IN ('pending_dispatch', 'queued', 'running', 'needs_reconcile')"
        ),
        postgresql_where=sa.text(
            "state IN ('pending_dispatch', 'queued', 'running', 'needs_reconcile')"
        ),
    )

    op.create_table(
        "job_business_effects",
        sa.Column("effect_id", sa.String(length=64), nullable=False),
        sa.Column("job_id", sa.String(length=64), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("kind", sa.String(length=64), nullable=False),
        sa.Column("dedupe_key", sa.String(length=128), nullable=False),
        sa.Column("outcome_json", sa.Text(), nullable=False),
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["background_jobs.job_id"],
            name=op.f("fk_job_business_effects_job_id_background_jobs"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("effect_id", name=op.f("pk_job_business_effects")),
        sa.UniqueConstraint("job_id", name=op.f("uq_job_business_effects_job_id")),
    )
    op.create_index(
        op.f("ix_job_business_effects_project_id"),
        "job_business_effects",
        ["project_id"],
        unique=False,
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_job_business_effects_project_id"), table_name="job_business_effects")
    op.drop_table("job_business_effects")
    op.drop_index("uq_background_jobs_active_dedupe", table_name="background_jobs")
    op.drop_index(op.f("ix_background_jobs_created_at"), table_name="background_jobs")
    op.drop_index(op.f("ix_background_jobs_lease_until"), table_name="background_jobs")
    op.drop_index(op.f("ix_background_jobs_state"), table_name="background_jobs")
    op.drop_index(op.f("ix_background_jobs_project_id"), table_name="background_jobs")
    op.drop_table("background_jobs")
