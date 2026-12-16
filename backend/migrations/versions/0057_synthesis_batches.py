"""Fence synthesis attempts, command replay and reviewed preview adoption."""

import sqlalchemy as sa
from alembic import op

revision = "0057_synthesis_batches"
down_revision = "0056_synthesis_evidence"


def upgrade():
    op.create_table(
        "distillation_synthesis_operations",
        sa.Column("id", sa.String(32), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(32),
            sa.ForeignKey("distillation_synthesis_runs.run_id"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("action", sa.String(32), nullable=False),
        sa.Column("key", sa.String(128), nullable=False),
        sa.Column("expected_version", sa.Integer(), nullable=False),
        sa.Column("retry_uncertain", sa.Boolean(), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.UniqueConstraint("run_id", "user_id", "key"),
    )
    op.create_table(
        "distillation_map_batches",
        sa.Column(
            "run_id",
            sa.String(32),
            sa.ForeignKey("distillation_synthesis_runs.run_id"),
            primary_key=True,
        ),
        sa.Column("stage", sa.String(16), primary_key=True),
        sa.Column("digest", sa.String(64), primary_key=True),
        sa.Column("ordinal", sa.Integer(), nullable=False),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("result", sa.JSON(), nullable=False),
        sa.Column("checksum", sa.String(64), nullable=False),
        sa.Column("attempts", sa.JSON(), nullable=False),
        sa.Column("usage", sa.JSON(), nullable=False),
    )
    op.create_table(
        "distillation_synthesis_previews",
        sa.Column("sequence", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("preview_id", sa.String(32), unique=True, nullable=False),
        sa.Column(
            "run_id",
            sa.String(32),
            sa.ForeignKey("distillation_synthesis_runs.run_id"),
            nullable=False,
        ),
        sa.Column("run_version", sa.Integer(), nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column(
            "proposal_id",
            sa.String(40),
            sa.ForeignKey("distillation_proposals.proposal_id"),
            nullable=False,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("draft", sa.JSON(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
        sa.Column("adopted_revision", sa.Integer()),
        sa.UniqueConstraint("run_id", "run_version"),
    )
    op.create_index(
        "ix_synthesis_preview",
        "distillation_synthesis_previews",
        ["proposal_id", "revision", "sequence"],
    )


def downgrade():
    op.drop_table("distillation_synthesis_previews")
    op.drop_table("distillation_map_batches")
    op.drop_table("distillation_synthesis_operations")
