"""Add Zone B B2 lineage edges, task snapshots, and B3 redacted SQL columns (#37).

Revision ID: 0021_zone_b_lineage_and_b3
Revises: 0020_zone_c_git_atomic_commits
Create Date: 2026-12-15 00:35:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0021_zone_b_lineage_and_b3"
down_revision: str | Sequence[str] | None = "0020_zone_c_git_atomic_commits"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "zone_b_task_snapshots",
        sa.Column("snapshot_task_id", sa.String(length=40), primary_key=True),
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
        sa.Column("source_system", sa.String(length=64), nullable=False, server_default="dtb"),
        sa.Column("source_project_name", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("task_id", sa.String(length=128), nullable=False),
        sa.Column("version_id", sa.String(length=64), nullable=False, server_default="1"),
        sa.Column("task_identity_key", sa.String(length=384), nullable=False),
        sa.Column("task_name", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("task_type", sa.String(length=32), nullable=False, server_default="unknown"),
        sa.Column("dialect", sa.String(length=32), nullable=False, server_default="unknown"),
        sa.Column("parse_status", sa.String(length=24), nullable=False, server_default="unknown"),
        sa.Column("output_table_raw", sa.String(length=384), nullable=True),
        sa.Column("output_table_fqn", sa.String(length=384), nullable=True),
        sa.Column("upstream_task_ids_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("resolved_variables_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("unresolved_variables_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("temp_views_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("b3_statements_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("b3_redacted_sql", sa.Text(), nullable=False, server_default=""),
        sa.Column("diagnostics_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("raw_static_hash", sa.String(length=64), nullable=False),
        sa.Column("etl_ast_hash", sa.String(length=64), nullable=True),
        sa.Column("modified_time_raw", sa.String(length=64), nullable=True),
        sa.Column("schedule_cron", sa.String(length=64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "batch_id",
            "task_identity_key",
            name="uq_zone_b_batch_task_identity",
        ),
    )
    op.create_index(
        "ix_zone_b_task_snapshots_project_batch",
        "zone_b_task_snapshots",
        ["project_id", "batch_id"],
    )

    op.create_table(
        "zone_b_lineage_edges",
        sa.Column("edge_id", sa.String(length=40), primary_key=True),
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
        sa.Column(
            "snapshot_task_id",
            sa.String(length=40),
            sa.ForeignKey("zone_b_task_snapshots.snapshot_task_id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("edge_level", sa.String(length=16), nullable=False),
        sa.Column("evidence_source", sa.String(length=32), nullable=False),
        sa.Column("source_raw_ref", sa.String(length=384), nullable=False),
        sa.Column("source_table_fqn", sa.String(length=384), nullable=True),
        sa.Column("source_column", sa.String(length=128), nullable=True),
        sa.Column("target_raw_ref", sa.String(length=384), nullable=False),
        sa.Column("target_table_fqn", sa.String(length=384), nullable=True),
        sa.Column("target_column", sa.String(length=128), nullable=True),
        sa.Column("expression_redacted", sa.Text(), nullable=True),
        sa.Column("parse_status", sa.String(length=24), nullable=False, server_default="parsed"),
        sa.Column(
            "source_resolution_status",
            sa.String(length=24),
            nullable=False,
            server_default="unresolved",
        ),
        sa.Column(
            "target_resolution_status",
            sa.String(length=24),
            nullable=False,
            server_default="unresolved",
        ),
        sa.Column("resolution_warning", sa.Text(), nullable=True),
        sa.Column("statement_index", sa.Integer(), nullable=True),
        sa.Column(
            "proves_join_key_uniqueness",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "proves_synonym_field",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column(
            "proves_online_join",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_zone_b_lineage_edges_project_batch",
        "zone_b_lineage_edges",
        ["project_id", "batch_id"],
    )
    op.create_index(
        "ix_zone_b_lineage_edges_target",
        "zone_b_lineage_edges",
        ["project_id", "batch_id", "target_table_fqn"],
    )
    op.create_index(
        "ix_zone_b_lineage_edges_source",
        "zone_b_lineage_edges",
        ["project_id", "batch_id", "source_table_fqn"],
    )

    op.add_column(
        "zone_b_table_snapshots",
        sa.Column(
            "lineage_collected",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "zone_b_table_snapshots",
        sa.Column("lineage_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "zone_b_table_snapshots",
        sa.Column("etl_ast_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "zone_b_table_snapshots",
        sa.Column("raw_static_hash", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "zone_b_table_snapshots",
        sa.Column("b2_lineage_json", sa.Text(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "zone_b_table_snapshots",
        sa.Column("b3_etl_sql", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "zone_b_table_snapshots",
        sa.Column("lineage_diagnostics_json", sa.Text(), nullable=False, server_default="[]"),
    )


def downgrade() -> None:
    for col in (
        "lineage_diagnostics_json",
        "b3_etl_sql",
        "b2_lineage_json",
        "raw_static_hash",
        "etl_ast_hash",
        "lineage_hash",
        "lineage_collected",
    ):
        op.drop_column("zone_b_table_snapshots", col)

    op.drop_index("ix_zone_b_lineage_edges_source", table_name="zone_b_lineage_edges")
    op.drop_index("ix_zone_b_lineage_edges_target", table_name="zone_b_lineage_edges")
    op.drop_index("ix_zone_b_lineage_edges_project_batch", table_name="zone_b_lineage_edges")
    op.drop_table("zone_b_lineage_edges")

    op.drop_index(
        "ix_zone_b_task_snapshots_project_batch",
        table_name="zone_b_task_snapshots",
    )
    op.drop_table("zone_b_task_snapshots")
