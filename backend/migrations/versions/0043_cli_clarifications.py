"""CLI clarification cards and the current decision for an authenticated MCP session."""

import sqlalchemy as sa
from alembic import op

revision = "0043_cli_clarifications"
down_revision = "0042_chat_clarifications"


def upgrade():
    op.add_column("mcp_sessions", sa.Column("decision", sa.JSON(), nullable=True))
    op.add_column("mcp_sessions", sa.Column("active_clarification", sa.String(32), nullable=True))
    op.create_table(
        "cli_clarifications",
        sa.Column("clarification_id", sa.String(32), primary_key=True),
        sa.Column(
            "session_hash",
            sa.String(64),
            sa.ForeignKey("mcp_sessions.session_hash", ondelete="CASCADE"),
            nullable=False,
            index=True,
        ),
        sa.Column("fingerprint", sa.String(64), nullable=False, unique=True),
        sa.Column("question", sa.String(512), nullable=False),
        sa.Column("options", sa.JSON(), nullable=False),
        sa.Column("selected_option_key", sa.String(160)),
        sa.Column("revision", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("cli_clarifications")
    op.drop_column("mcp_sessions", "active_clarification")
    op.drop_column("mcp_sessions", "decision")
