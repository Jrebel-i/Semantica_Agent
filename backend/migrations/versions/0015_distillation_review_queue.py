"""Add S11 distillation review queue tables.

Revision ID: 0015_distillation_review_queue
Revises: 0014_platform_operations_infra
Create Date: 2026-12-14 19:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0015_distillation_review_queue"
down_revision: str | Sequence[str] | None = "0014_platform_operations_infra"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "distillation_proposals",
        sa.Column("proposal_id", sa.String(length=40), primary_key=True),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("source", sa.String(length=32), nullable=False),
        sa.Column(
            "status",
            sa.String(length=24),
            nullable=False,
            server_default="pending_review",
        ),
        sa.Column("current_revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("title", sa.String(length=256), nullable=False),
        sa.Column("summary", sa.Text(), nullable=False, server_default=""),
        sa.Column("linked_draft_id", sa.String(length=40), nullable=True),
        sa.Column("evidence_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("evidence_refs_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("field_pairs_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("affected_metrics_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("ambiguous_candidates_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("clarifications_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_by_user_id", sa.String(length=64), nullable=False),
        sa.Column("created_by_username", sa.String(length=128), nullable=False),
        sa.Column("approved_revision", sa.Integer(), nullable=True),
        sa.Column("approved_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("approved_by_username", sa.String(length=128), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejected_revision", sa.Integer(), nullable=True),
        sa.Column("rejected_by_user_id", sa.String(length=64), nullable=True),
        sa.Column("rejected_by_username", sa.String(length=128), nullable=True),
        sa.Column("rejected_reason", sa.Text(), nullable=True),
        sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_distillation_proposals_project_id",
        "distillation_proposals",
        ["project_id"],
    )
    op.create_index(
        "ix_distillation_proposals_evidence_fingerprint",
        "distillation_proposals",
        ["evidence_fingerprint"],
    )

    op.create_table(
        "distillation_revisions",
        sa.Column("revision_id", sa.String(length=40), primary_key=True),
        sa.Column(
            "proposal_id",
            sa.String(length=40),
            sa.ForeignKey("distillation_proposals.proposal_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column("base_commits_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("files_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("summary_note", sa.Text(), nullable=False, server_default=""),
        sa.Column("edited_by_user_id", sa.String(length=64), nullable=False),
        sa.Column("edited_by_username", sa.String(length=128), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("proposal_id", "revision", name="uq_distillation_revision_num"),
    )
    op.create_index(
        "ix_distillation_revisions_proposal_id",
        "distillation_revisions",
        ["proposal_id"],
    )
    op.create_index(
        "ix_distillation_revisions_project_id",
        "distillation_revisions",
        ["project_id"],
    )

    op.create_table(
        "distillation_decisions",
        sa.Column("decision_id", sa.String(length=40), primary_key=True),
        sa.Column(
            "proposal_id",
            sa.String(length=40),
            sa.ForeignKey("distillation_proposals.proposal_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("action", sa.String(length=24), nullable=False),
        sa.Column("reviewer_user_id", sa.String(length=64), nullable=False),
        sa.Column("reviewer_username", sa.String(length=128), nullable=False),
        sa.Column("comment", sa.Text(), nullable=False, server_default=""),
        sa.Column("manifest_sha256", sa.String(length=64), nullable=False),
        sa.Column("base_commits_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_distillation_decisions_proposal_id",
        "distillation_decisions",
        ["proposal_id"],
    )
    op.create_index(
        "ix_distillation_decisions_project_id",
        "distillation_decisions",
        ["project_id"],
    )


def downgrade() -> None:
    op.drop_index("ix_distillation_decisions_project_id", table_name="distillation_decisions")
    op.drop_index("ix_distillation_decisions_proposal_id", table_name="distillation_decisions")
    op.drop_table("distillation_decisions")

    op.drop_index("ix_distillation_revisions_project_id", table_name="distillation_revisions")
    op.drop_index("ix_distillation_revisions_proposal_id", table_name="distillation_revisions")
    op.drop_table("distillation_revisions")

    op.drop_index(
        "ix_distillation_proposals_evidence_fingerprint", table_name="distillation_proposals"
    )
    op.drop_index("ix_distillation_proposals_project_id", table_name="distillation_proposals")
    op.drop_table("distillation_proposals")
