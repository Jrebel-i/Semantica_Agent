"""Track scheduled slots, approval and immutable Zone B manifests."""

import sqlalchemy as sa
from alembic import op

revision = "0025_zone_b_publication"
down_revision = "0024_personal_model_pool"


def upgrade():
    op.add_column(
        "dtb_pull_configs",
        sa.Column("max_deletions", sa.Integer(), nullable=False, server_default="0"),
    )
    op.add_column(
        "dtb_pull_configs",
        sa.Column("baseline_pending", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("dtb_pull_batches", sa.Column("execution_id", sa.String(32)))
    op.add_column("dtb_pull_configs", sa.Column("last_scheduled_at", sa.DateTime(timezone=True)))
    op.add_column("dtb_pull_configs", sa.Column("approved_scope_hash", sa.String(64)))
    op.add_column("dtb_pull_batches", sa.Column("manifest_json", sa.Text()))
    op.add_column("dtb_pull_batches", sa.Column("manifest_sha256", sa.String(64)))
    op.add_column("dtb_pull_batches", sa.Column("build_job_id", sa.String(64)))
    op.add_column("dtb_pull_batches", sa.Column("changes_json", sa.Text()))
    op.add_column("dtb_pull_batches", sa.Column("execution_until", sa.DateTime(timezone=True)))


def downgrade():
    for column in (
        "execution_id",
        "execution_until",
        "changes_json",
        "build_job_id",
        "manifest_sha256",
        "manifest_json",
    ):
        op.drop_column("dtb_pull_batches", column)
    for column in ("baseline_pending", "approved_scope_hash", "last_scheduled_at", "max_deletions"):
        op.drop_column("dtb_pull_configs", column)
