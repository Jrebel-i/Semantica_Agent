"""One personal submission per confirmed validation version."""

import sqlalchemy as sa
from alembic import op

revision = "0046_query_executions"
down_revision = "0045_eval_cases"


def upgrade():
    op.create_table(
        "query_executions",
        sa.Column("query_exec_id", sa.String(32), primary_key=True),
        sa.Column(
            "slot",
            sa.String(64),
            sa.ForeignKey("query_plans.slot", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version", sa.String(32), nullable=False, unique=True),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("job_id", sa.String(64), nullable=False, unique=True),
        sa.Column("validation", sa.JSON(), nullable=False),
        sa.Column("credential_digest", sa.String(64), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("query_key", sa.String(128)),
        sa.Column("error_code", sa.String(64)),
        sa.Column("row_count", sa.BigInteger()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_execution_slot", "query_executions", ["slot", "created_at"])


def downgrade():
    op.drop_table("query_executions")
