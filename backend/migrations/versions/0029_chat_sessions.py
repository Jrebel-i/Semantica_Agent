"""Personal chat sessions scoped to a project."""

import sqlalchemy as sa
from alembic import op

revision = "0029_chat_sessions"
down_revision = "0028_release_rollbacks"


def upgrade():
    op.create_table(
        "chat_sessions",
        sa.Column("session_id", sa.String(64), primary_key=True),
        sa.Column(
            "owner_user_id", sa.String(64), sa.ForeignKey("iam_users.user_id"), nullable=False
        ),
        sa.Column(
            "project_id", sa.String(48), sa.ForeignKey("projects.project_id"), nullable=False
        ),
        sa.Column("title", sa.String(128), nullable=False),
        sa.Column("agent_runner", sa.String(64), nullable=False),
        sa.Column("model_id", sa.String(256), nullable=False),
        sa.Column("dialect", sa.String(16)),
        sa.Column("thinking_level", sa.String(32)),
        sa.Column("lifecycle", sa.String(16), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_chat_sessions_history",
        "chat_sessions",
        ["owner_user_id", "project_id", "lifecycle", "updated_at", "session_id"],
    )


def downgrade():
    op.drop_table("chat_sessions")
