"""Durable, ordered per-turn replay and revocable run credentials."""

import sqlalchemy as sa
from alembic import op

revision = "0036_chat_runs"
down_revision = "0035_query_plans"


def upgrade():
    op.create_table(
        "chat_runs",
        sa.Column("run_id", sa.String(32), primary_key=True),
        sa.Column(
            "session_id",
            sa.String(64),
            sa.ForeignKey("chat_sessions.session_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("active_slot", sa.String(64), unique=True),
        sa.Column("message_id", sa.String(32), unique=True, nullable=False),
        *[
            sa.Column(key, sa.String(size), nullable=False)
            for key, size in {
                "login_session_id": 64,
                "client_request_id": 64,
                "fingerprint": 64,
                "content": 512,
                "user_id": 64,
                "project_id": 48,
                "release_id": 32,
                "backend": 16,
                "agent_runner": 64,
                "model_id": 256,
                "mcp_hash": 64,
                "model_hash": 64,
                "status": 16,
            }.items()
        ],
        sa.Column("thinking_level", sa.String(32)),
        sa.Column("dialect", sa.String(16)),
        sa.Column("search_done", sa.Boolean(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("session_id", "client_request_id"),
    )
    op.create_table(
        "chat_events",
        sa.Column(
            "run_id",
            sa.String(32),
            sa.ForeignKey("chat_runs.run_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("seq", sa.Integer(), primary_key=True),
        sa.Column("event", sa.String(32), nullable=False),
        sa.Column("payload", sa.JSON(), nullable=False),
    )


def downgrade():
    op.drop_table("chat_events")
    op.drop_table("chat_runs")
