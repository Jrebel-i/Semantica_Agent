"""Frozen evaluation batches and per-revision work items."""

import sqlalchemy as sa
from alembic import op

revision = "0054_eval_runs"
down_revision = "0053_turn_mcp"


def upgrade():
    op.create_table(
        "eval_runs",
        sa.Column("run_id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("login_id", sa.String(64), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("snapshot", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_eval_history", "eval_runs", ["project_id", "user_id", "created_at"])
    op.create_table(
        "eval_tasks",
        sa.Column("run_id", sa.String(32), sa.ForeignKey("eval_runs.run_id"), primary_key=True),
        sa.Column("case_id", sa.String(40), primary_key=True),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False, unique=True),
        sa.Column("turn_id", sa.String(32), nullable=False, unique=True),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("report", sa.JSON(), nullable=False),
        sa.Column("execution_ids", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("eval_tasks")
    op.drop_table("eval_runs")
