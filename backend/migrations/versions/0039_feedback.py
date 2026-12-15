"""Separate immutable mentions from the grouped review queue."""

import sqlalchemy as sa
from alembic import op

revision = "0039_feedback"
down_revision = "0038_chat_shares"


def upgrade():
    op.add_column("mcp_sessions", sa.Column("searched_release", sa.String(32)))
    op.create_table(
        "feedback_items",
        sa.Column("item_id", sa.String(40), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False, index=True),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("scope_key", sa.String(64), nullable=False, unique=True),
        sa.Column("release_id", sa.String(32), nullable=False),
        sa.Column("job_id", sa.String(64), sa.ForeignKey("background_jobs.job_id"), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("trigger_count", sa.Integer, nullable=False),
        sa.Column("details", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_table(
        "feedback_mentions",
        sa.Column("fingerprint", sa.String(64), primary_key=True),
        sa.Column(
            "item_id",
            sa.String(40),
            sa.ForeignKey("feedback_items.item_id"),
            nullable=False,
            index=True,
        ),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("source_ref", sa.String(64), nullable=False),
        sa.Column("fields", sa.JSON, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("feedback_mentions")
    op.drop_table("feedback_items")
    op.drop_column("mcp_sessions", "searched_release")
