"""Persist the aggregate and fence interrupted attempts on the owning execution."""

import sqlalchemy as sa
from alembic import op

revision = "0051_query_analysis"
down_revision = "0050_cli_grant"


def upgrade():
    op.add_column("query_executions", sa.Column("analysis", sa.JSON(), nullable=True))


def downgrade():
    op.drop_column("query_executions", "analysis")
