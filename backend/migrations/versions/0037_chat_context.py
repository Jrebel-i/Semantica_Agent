"""Disposable session drafts and immutable run input metadata."""

import sqlalchemy as sa
from alembic import op

revision = "0037_chat_context"
down_revision = "0036_chat_runs"


def upgrade():
    op.add_column("chat_runs", sa.Column("context_manifest", sa.JSON(), nullable=True))
    op.create_table(
        "chat_attachments",
        sa.Column("attachment_id", sa.String(32), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(64),
            sa.ForeignKey("chat_sessions.session_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("filename", sa.String(128), nullable=False),
        sa.Column("media_type", sa.String(32), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("sha256", sa.String(64), nullable=False),
        sa.Column("content", sa.LargeBinary(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_chat_attachments_session_id", "chat_attachments", ["session_id"])


def downgrade():
    op.drop_table("chat_attachments")
    op.drop_column("chat_runs", "context_manifest")
