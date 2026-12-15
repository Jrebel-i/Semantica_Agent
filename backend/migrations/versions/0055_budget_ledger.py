"""Freeze task, concept and investigation limits and retain individual reservations."""

import sqlalchemy as sa
from alembic import op

revision = "0055_budget_ledger"
down_revision = "0054_eval_runs"


def upgrade():
    op.create_table(
        "distillation_budgets",
        sa.Column("project_id", sa.String(64), primary_key=True),
        sa.Column("task_id", sa.String(128), primary_key=True),
        sa.Column("concept_id", sa.String(128), primary_key=True),
        sa.Column("attempt_id", sa.String(128), primary_key=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("limits", sa.JSON(), nullable=False),
        sa.Column("usage", sa.JSON(), nullable=False),
    )
    op.create_table(
        "distillation_reservations",
        sa.Column("project_id", sa.String(64), primary_key=True),
        sa.Column("task_id", sa.String(128), primary_key=True),
        sa.Column("request_id", sa.String(128), primary_key=True),
        sa.Column("concept_id", sa.String(128), nullable=False),
        sa.Column("attempt_id", sa.String(128), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("reserved", sa.JSON(), nullable=False),
        sa.Column("actual", sa.JSON(none_as_null=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("settled_at", sa.DateTime(timezone=True)),
        sa.ForeignKeyConstraint(
            ["project_id", "task_id", "concept_id", "attempt_id"],
            [
                "distillation_budgets." + name
                for name in ("project_id", "task_id", "concept_id", "attempt_id")
            ],
        ),
    )
    op.create_index(
        "ix_budget_expiry",
        "distillation_reservations",
        ["project_id", "task_id", "status", "expires_at"],
    )


def downgrade():
    op.drop_table("distillation_reservations")
    op.drop_table("distillation_budgets")
