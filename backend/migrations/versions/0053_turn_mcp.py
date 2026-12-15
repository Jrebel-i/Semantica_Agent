"""Separate live Web contexts from SA-owned CLI sessions."""

import sqlalchemy as sa
from alembic import op

revision = "0053_turn_mcp"
down_revision = "0052_audit_scope"


def upgrade():
    op.create_table(
        "turn_mcp_sessions",
        sa.Column("session_hash", sa.String(64), primary_key=True),
        sa.Column(
            "run_id",
            sa.String(32),
            sa.ForeignKey("chat_runs.run_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("grant_hash", sa.String(64), nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("protocol", sa.String(16), nullable=False),
        sa.Column("initialized", sa.Boolean(), nullable=False),
        sa.Column("searched_release", sa.String(32)),
        sa.Column("release_id", sa.String(32), nullable=False),
        sa.Column("backend", sa.String(16), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("decision", sa.JSON()),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.UniqueConstraint("run_id", "grant_hash", name="uq_turn_grant"),
    )


def downgrade():
    op.drop_table("turn_mcp_sessions")
