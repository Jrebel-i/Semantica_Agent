"""Persist the authenticated CLI context and its issued references, never bearer credentials."""

import sqlalchemy as sa
from alembic import op

revision = "0033_mcp_sessions"
down_revision = "0032_pg_builds"


def upgrade():
    op.create_table(
        "mcp_sessions",
        sa.Column("session_hash", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column(
            "sa_id",
            sa.String(64),
            sa.ForeignKey("mcp_service_accounts.sa_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("protocol", sa.String(16), nullable=False),
        sa.Column("initialized", sa.Boolean(), nullable=False),
        sa.Column("release_id", sa.String(32)),
        sa.Column("backend", sa.String(16)),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("mcp_sessions")
