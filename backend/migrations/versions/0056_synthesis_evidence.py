"""Frozen runs, unique locations and append-only review history."""

import sqlalchemy as sa
from alembic import op

revision = "0056_synthesis_evidence"
down_revision = "0055_budget_ledger"


def upgrade():
    op.create_table(
        "distillation_synthesis_runs",
        sa.Column("run_id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("task_id", sa.String(128), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("target", sa.String(256), nullable=False),
        sa.Column("frozen", sa.JSON(), nullable=False),
        sa.Column("config", sa.JSON(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("phase", sa.String(32), nullable=False),
        sa.Column("usage", sa.JSON(), nullable=False),
        sa.Column("blocker", sa.String(256)),
        sa.Column("proposal_id", sa.String(40)),
        sa.Column("revision", sa.Integer()),
        sa.Column("previous_id", sa.String(32)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_synthesis_task", "distillation_synthesis_runs", ["project_id", "task_id"])
    op.create_index(
        "ix_synthesis_proposal", "distillation_synthesis_runs", ["project_id", "proposal_id"]
    )
    op.create_table(
        "distillation_synthesis_evidence",
        sa.Column(
            "run_id",
            sa.String(32),
            sa.ForeignKey("distillation_synthesis_runs.run_id"),
            primary_key=True,
        ),
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("anchor", sa.JSON(), nullable=False),
        sa.Column("mentions", sa.JSON(), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("required", sa.Boolean(), nullable=False),
        sa.Column("reason", sa.String(512), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_synthesis_state", "distillation_synthesis_evidence", ["run_id", "status", "fingerprint"]
    )
    op.create_table(
        "distillation_evidence_decisions",
        sa.Column("run_id", sa.String(32), primary_key=True),
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("reason", sa.String(512), nullable=False),
        sa.Column("rules", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(
            ["run_id", "fingerprint"],
            [
                "distillation_synthesis_evidence.run_id",
                "distillation_synthesis_evidence.fingerprint",
            ],
        ),
    )


def downgrade():
    op.drop_table("distillation_evidence_decisions")
    op.drop_table("distillation_synthesis_evidence")
    op.drop_table("distillation_synthesis_runs")
