"""Add Zone C atomic Git commit runs, parent tracking, and S11 commit/build status columns (#36).

Revision ID: 0020_zone_c_git_atomic_commits
Revises: 0019_multifile_revision_evidence_freeze
Create Date: 2026-12-15 00:05:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0020_zone_c_git_atomic_commits"
down_revision: str | Sequence[str] | None = "0019_multifile_revision_evidence_freeze"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "zone_c_commit_runs",
        sa.Column("commit_run_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("proposal_id", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=True),
        sa.Column("parent_commit_sha", sa.String(length=64), nullable=True),
        sa.Column("base_c_commit", sa.String(length=64), nullable=True),
        sa.Column("manifest_version", sa.String(length=16), nullable=False, server_default="v1"),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column("evidence_sha256", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("file_paths_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("commit_message", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("commit_job_id", sa.String(length=64), nullable=True),
        sa.Column("build_job_id", sa.String(length=64), nullable=True),
        sa.Column(
            "recovered_from_git",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("conflict_details_json", sa.Text(), nullable=True),
        sa.Column("committed_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("committed_by_username", sa.String(length=128), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=True),
        sa.UniqueConstraint(
            "project_id",
            "proposal_id",
            "revision",
            name="uq_zone_c_commit_runs_project_proposal_rev",
        ),
    )
    op.create_index("ix_zone_c_commit_runs_project_id", "zone_c_commit_runs", ["project_id"])
    op.create_index("ix_zone_c_commit_runs_proposal_id", "zone_c_commit_runs", ["proposal_id"])

    op.add_column(
        "zone_c_commits",
        sa.Column("manifest_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "zone_c_commits",
        sa.Column("parent_commit_sha", sa.String(length=64), nullable=True),
    )

    op.add_column(
        "distillation_proposals",
        sa.Column("commit_status", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "distillation_proposals",
        sa.Column("committed_sha", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "distillation_proposals",
        sa.Column("committed_revision", sa.Integer(), nullable=True),
    )
    op.add_column(
        "distillation_proposals",
        sa.Column("committed_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "distillation_proposals",
        sa.Column("commit_job_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "distillation_proposals",
        sa.Column("build_job_id", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "distillation_proposals",
        sa.Column("commit_error_code", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "distillation_proposals",
        sa.Column("commit_error_message", sa.Text(), nullable=True),
    )
    op.add_column(
        "distillation_proposals",
        sa.Column("commit_conflict_json", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    for col in (
        "commit_conflict_json",
        "commit_error_message",
        "commit_error_code",
        "build_job_id",
        "commit_job_id",
        "committed_at",
        "committed_revision",
        "committed_sha",
        "commit_status",
    ):
        op.drop_column("distillation_proposals", col)

    op.drop_column("zone_c_commits", "parent_commit_sha")
    op.drop_column("zone_c_commits", "manifest_sha256")

    op.drop_index("ix_zone_c_commit_runs_proposal_id", table_name="zone_c_commit_runs")
    op.drop_index("ix_zone_c_commit_runs_project_id", table_name="zone_c_commit_runs")
    op.drop_table("zone_c_commit_runs")
