"""Owner-approved summary snapshots and independent private copies."""

import sqlalchemy as sa
from alembic import op

revision = "0038_chat_shares"
down_revision = "0037_chat_context"


def upgrade():
    op.add_column("chat_sessions", sa.Column("shared_summary", sa.JSON(), nullable=True))
    op.create_table(
        "chat_shares",
        sa.Column("share_id", sa.String(32), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(32),
            sa.ForeignKey("chat_runs.run_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("question_summary", sa.String(160), nullable=False),
        sa.Column("answer_summary", sa.String(400), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_chat_shares_run_id", "chat_shares", ["run_id"])


def downgrade():
    op.drop_table("chat_shares")
    op.drop_column("chat_sessions", "shared_summary")
