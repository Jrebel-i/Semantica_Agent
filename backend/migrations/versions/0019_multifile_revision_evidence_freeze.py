"""Freeze multi-file revision evidence, snapshots, conflicts, and impact for S11.5 (#77).

Revision ID: 0019_multifile_revision_evidence_freeze
Revises: 0018_agent_runners_and_model_probes
Create Date: 2026-12-14 23:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0019_multifile_revision_evidence_freeze"
down_revision: str | Sequence[str] | None = "0018_agent_runners_and_model_probes"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "distillation_revisions",
        sa.Column("manifest_version", sa.String(length=16), nullable=False, server_default="v1"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("base_c_commit", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("a_snapshot_ref", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("b_snapshot_ref", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("config_version", sa.Integer(), nullable=True),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("evidence_refs_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("evidence_items_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("evidence_sha256", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("pending_items_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("conflicts_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("impact_summary_json", sa.Text(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("field_pairs_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("ambiguous_candidates_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("clarifications_json", sa.Text(), nullable=False, server_default="{}"),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("decision_rationale", sa.Text(), nullable=False, server_default=""),
    )
    op.add_column(
        "distillation_revisions",
        sa.Column("legacy_source_manifest_sha256", sa.String(length=64), nullable=True),
    )

    op.add_column(
        "distillation_decisions",
        sa.Column("manifest_version", sa.String(length=16), nullable=False, server_default="v1"),
    )
    op.add_column(
        "distillation_decisions",
        sa.Column("evidence_sha256", sa.String(length=64), nullable=False, server_default=""),
    )
    op.add_column(
        "distillation_decisions",
        sa.Column("base_c_commit", sa.String(length=64), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("distillation_decisions", "base_c_commit")
    op.drop_column("distillation_decisions", "evidence_sha256")
    op.drop_column("distillation_decisions", "manifest_version")

    for col in (
        "legacy_source_manifest_sha256",
        "decision_rationale",
        "clarifications_json",
        "ambiguous_candidates_json",
        "field_pairs_json",
        "impact_summary_json",
        "conflicts_json",
        "pending_items_json",
        "evidence_sha256",
        "evidence_items_json",
        "evidence_refs_json",
        "config_version",
        "b_snapshot_ref",
        "a_snapshot_ref",
        "base_c_commit",
        "manifest_version",
    ):
        op.drop_column("distillation_revisions", col)
