"""Owner-only approval tied to one MCP validation generation."""

import sqlalchemy as sa
from alembic import op

revision = "0050_cli_grant"
down_revision = "0049_query_results"


def upgrade():
    op.add_column("query_plans", sa.Column("cli_request", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("query_plans", "cli_request")
