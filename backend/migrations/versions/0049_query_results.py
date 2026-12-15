"""Keep the verified result manifest and retention deadline on its owning execution."""

import sqlalchemy as sa
from alembic import op

revision = "0049_query_results"
down_revision = "0048_regeneration"


def upgrade():
    op.create_table(
        "query_result_cleanup",
        sa.Column("token", sa.String(32), primary_key=True),
        sa.Column("query_exec_id", sa.String(32), nullable=False),
        sa.Column("due", sa.DateTime(timezone=True), nullable=False, index=True),
    )
    op.add_column("query_executions", sa.Column("result_manifest", sa.JSON(), nullable=True))
    op.add_column(
        "query_executions",
        sa.Column("result_expires_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_execution_expiry", "query_executions", ["result_expires_at"])


def downgrade():
    op.drop_table("query_result_cleanup")
    op.drop_index("ix_execution_expiry", table_name="query_executions")
    op.drop_column("query_executions", "result_expires_at")
    op.drop_column("query_executions", "result_manifest")
