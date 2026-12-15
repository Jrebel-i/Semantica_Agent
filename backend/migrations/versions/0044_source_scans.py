"""Keep scan receipts separate from grouped evidence and proposal revisions."""

import sqlalchemy as sa
from alembic import op

revision = "0044_source_scans"
down_revision = "0043_cli_clarifications"


def upgrade():
    op.create_table(
        "source_scans",
        sa.Column("scan_id", sa.String(32), primary_key=True),
        sa.Column("project_id", sa.String(64), nullable=False),
        sa.Column("channel", sa.String(16), nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("receipt", sa.JSON(), nullable=False),
    )
    op.create_index(
        "ix_source_scan_recent", "source_scans", ["project_id", "channel", "created_at"]
    )


def downgrade():
    op.drop_table("source_scans")
