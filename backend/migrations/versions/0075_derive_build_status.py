"""Read delivery status from actual build jobs and releases."""

import sqlalchemy as sa
from alembic import op

revision = "0075_derive_build_status"
down_revision = "0074_unified_proposal_and_trace_hardening"


def upgrade():
    op.drop_column("dtb_pull_batches", "build_status")


def downgrade():
    op.add_column(
        "dtb_pull_batches",
        sa.Column("build_status", sa.String(24), nullable=False, server_default="not_triggered"),
    )
    op.execute("UPDATE dtb_pull_batches SET build_status='queued' WHERE build_job_id IS NOT NULL")
