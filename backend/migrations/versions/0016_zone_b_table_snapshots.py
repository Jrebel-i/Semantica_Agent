"""Add Zone B single-table schema snapshot, partition, policy, and diagnostic ledger.

Revision ID: 0016_zone_b_table_snapshots
Revises: 0015_distillation_review_queue
Create Date: 2026-12-14 20:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0016_zone_b_table_snapshots"
down_revision: str | Sequence[str] | None = "0015_distillation_review_queue"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "zone_b_table_snapshots",
        sa.Column("snapshot_table_id", sa.String(length=40), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=64),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "batch_id",
            sa.String(length=64),
            sa.ForeignKey("dtb_pull_batches.batch_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("previous_batch_id", sa.String(length=64), nullable=True),
        sa.Column("catalog_name", sa.String(length=128), nullable=False),
        sa.Column("database_name", sa.String(length=128), nullable=False),
        sa.Column("table_name", sa.String(length=128), nullable=False),
        sa.Column("table_fqn", sa.String(length=384), nullable=False),
        sa.Column("table_layer", sa.String(length=32), nullable=False, server_default=""),
        sa.Column("table_comment", sa.Text(), nullable=False, server_default=""),
        sa.Column("output_task_id", sa.String(length=128), nullable=True),
        sa.Column("query_policy", sa.String(length=24), nullable=False),
        sa.Column("policy_reason", sa.Text(), nullable=False, server_default=""),
        sa.Column("policy_evidence_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("columns_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("partition_columns_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("unknown_seq_columns_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("grain_candidates_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("field_diffs_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("diagnostics_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("b1_ossie_yaml", sa.Text(), nullable=False),
        sa.Column("b1_sha256", sa.String(length=64), nullable=False),
        sa.Column("schema_core_hash", sa.String(length=64), nullable=False),
        sa.Column("schema_meta_hash", sa.String(length=64), nullable=False),
        sa.Column("cross_table_candidates_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("batch_id", "table_fqn", name="uq_zone_b_batch_table_fqn"),
    )
    op.create_index(
        "ix_zone_b_table_snapshots_project_batch_fqn",
        "zone_b_table_snapshots",
        ["project_id", "batch_id", "table_fqn"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_zone_b_table_snapshots_project_batch_fqn",
        table_name="zone_b_table_snapshots",
    )
    op.drop_table("zone_b_table_snapshots")
