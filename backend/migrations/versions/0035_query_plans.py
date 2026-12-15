"""Keep one replaceable validation per authenticated message or CLI session."""

import sqlalchemy as sa
from alembic import op

revision = "0035_query_plans"
down_revision = "0034_document_policy"


def upgrade():
    op.create_table(
        "query_plans",
        sa.Column("slot", sa.String(64), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("release_id", sa.String(32), nullable=False),
        sa.Column(
            "mcp_session",
            sa.String(64),
            sa.ForeignKey("mcp_sessions.session_hash", ondelete="CASCADE"),
            unique=True,
        ),
        sa.Column(
            "chat_session",
            sa.String(64),
            sa.ForeignKey("chat_sessions.session_id", ondelete="CASCADE"),
        ),
        sa.Column("message_id", sa.String(64)),
        sa.Column("selected_refs", sa.JSON(), nullable=False),
        sa.Column("validation", sa.JSON()),
        sa.Column("revision", sa.Integer(), nullable=False),
    )


def downgrade():
    op.drop_table("query_plans")
