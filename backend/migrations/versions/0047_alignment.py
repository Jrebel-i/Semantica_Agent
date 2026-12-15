"""Persist S11 alignment evidence, retry cursor and scan receipts."""

import sqlalchemy as sa
from alembic import op

revision = "0047_alignment"
down_revision = "0046_query_executions"


def upgrade():
    op.create_table(
        "alignment_targets",
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("target", sa.Text(), nullable=False),
        sa.Column("basis", sa.String(64), nullable=False),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("patch_digest", sa.String(64), nullable=False),
        sa.Column("proposal_id", sa.String(40), unique=True),
        sa.Column("item", sa.JSON(), nullable=False),
        sa.Column("failed", sa.Boolean(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_alignment_targets", "alignment_targets", ["project_id", "basis"])
    op.create_table(
        "alignment_scans",
        sa.Column("project_id", sa.String(64), primary_key=True),
        sa.Column("inputs", sa.JSON(), nullable=False),
        sa.Column("budget", sa.Integer(), nullable=False),
        sa.Column("receipt", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("alignment_scans")
    op.drop_table("alignment_targets")
