"""Project the release policy for history without fetching document bodies."""

import sqlalchemy as sa
from alembic import op

revision = "0034_document_policy"
down_revision = "0033_mcp_sessions"


def upgrade():
    op.add_column("knowledge_builds", sa.Column("document_mode", sa.String(16)))
    op.add_column("knowledge_builds", sa.Column("online_recall", sa.Boolean()))


def downgrade():
    op.drop_column("knowledge_builds", "online_recall")
    op.drop_column("knowledge_builds", "document_mode")
