"""Add Zone B DTB metadata pull configuration and batch tracking tables.

Revision ID: 0013_zone_b_dtb_pulls
Revises: 0012_mcp_service_accounts
Create Date: 2026-12-14 17:30:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0013_zone_b_dtb_pulls"
down_revision: str | Sequence[str] | None = "0012_mcp_service_accounts"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "dtb_pull_configs",
        sa.Column(
            "project_id",
            sa.String(length=64),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("cron_expr", sa.String(length=64), nullable=False, server_default="0 2 * * *"),
        sa.Column("timezone", sa.String(length=64), nullable=False, server_default="UTC"),
        sa.Column(
            "catalog_whitelist_json",
            sa.Text(),
            nullable=False,
            server_default='["hive"]',
        ),
        sa.Column("include_lineage", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sync_dim_index", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("dim_index_source", sa.String(length=128), nullable=True),
        sa.Column("scope_hash", sa.String(length=64), nullable=False),
        sa.Column("updated_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )

    op.create_table(
        "dtb_pull_batches",
        sa.Column("batch_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=64),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("trigger_mode", sa.String(length=16), nullable=False),
        sa.Column("triggered_by_user_id", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False),
        sa.Column("current_stage", sa.String(length=32), nullable=False),
        sa.Column("failure_stage", sa.String(length=32), nullable=True),
        sa.Column("failure_category", sa.String(length=48), nullable=True),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("scope_snapshot_json", sa.Text(), nullable=False),
        sa.Column("scope_hash", sa.String(length=64), nullable=False),
        sa.Column("scope_changed", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column(
            "deletion_inference_allowed",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("table_query_key", sa.String(length=128), nullable=True),
        sa.Column("task_query_key", sa.String(length=128), nullable=True),
        sa.Column("table_row_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("table_expected_total", sa.Integer(), nullable=True),
        sa.Column("table_pages_received", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("table_pages_expected", sa.Integer(), nullable=True),
        sa.Column("task_row_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("task_expected_total", sa.Integer(), nullable=True),
        sa.Column("task_pages_received", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("task_pages_expected", sa.Integer(), nullable=True),
        sa.Column("table_artifact_sha256", sa.String(length=64), nullable=True),
        sa.Column("table_artifact_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("task_artifact_sha256", sa.String(length=64), nullable=True),
        sa.Column("task_artifact_bytes", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("changed_table_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("table_fqns_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("raw_tables_json", sa.Text(), nullable=True),
        sa.Column("raw_tasks_json", sa.Text(), nullable=True),
        sa.Column("integrity_checks_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column(
            "snapshot_status", sa.String(length=24), nullable=False, server_default="not_staged"
        ),
        sa.Column(
            "build_status",
            sa.String(length=24),
            nullable=False,
            server_default="not_triggered",
        ),
        sa.Column("deadline_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_dtb_pull_batches_project_created",
        "dtb_pull_batches",
        ["project_id", "created_at"],
    )
    op.create_index(
        "ix_dtb_pull_batches_project_status",
        "dtb_pull_batches",
        ["project_id", "status"],
    )


def downgrade() -> None:
    op.drop_index("ix_dtb_pull_batches_project_status", table_name="dtb_pull_batches")
    op.drop_index("ix_dtb_pull_batches_project_created", table_name="dtb_pull_batches")
    op.drop_table("dtb_pull_batches")
    op.drop_table("dtb_pull_configs")
