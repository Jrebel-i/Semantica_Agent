"""Add Zone A parser v2 fields, dual-model checkpoint columns, and concept mentions table.

Revision ID: 0017_zone_a_dual_model_migration
Revises: 0016_zone_b_table_snapshots
Create Date: 2026-12-14 21:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0017_zone_a_dual_model_migration"
down_revision: str | Sequence[str] | None = "0016_zone_b_table_snapshots"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "zone_a_document_versions",
        sa.Column("outbound_hints_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "zone_a_document_versions",
        sa.Column("parser_warnings_json", sa.Text(), nullable=False, server_default="[]"),
    )

    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("failure_stage", sa.String(length=32), nullable=True),
    )
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("completed_stages_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("generate_model", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("verify_model", sa.String(length=128), nullable=True),
    )
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("generated_payload_json", sa.Text(), nullable=True),
    )
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("verification_payload_json", sa.Text(), nullable=True),
    )
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("candidate_manifest_sha256", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("stale_ignored", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "zone_a_migration_tasks",
        sa.Column("requires_human_review", sa.Boolean(), nullable=False, server_default=sa.true()),
    )

    op.create_table(
        "zone_a_concept_mentions",
        sa.Column("mention_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "doc_id",
            sa.String(length=64),
            sa.ForeignKey("zone_a_documents.doc_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "version_id",
            sa.String(length=64),
            sa.ForeignKey("zone_a_document_versions.version_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("parser_version", sa.String(length=32), nullable=False),
        sa.Column("section_id", sa.String(length=64), nullable=False),
        sa.Column("start_line", sa.Integer(), nullable=False),
        sa.Column("end_line", sa.Integer(), nullable=False),
        sa.Column("normalized_term", sa.String(length=256), nullable=False),
        sa.Column("triage_category", sa.String(length=32), nullable=False),
        sa.Column("mention_role", sa.String(length=48), nullable=False),
        sa.Column("summary_claim", sa.Text(), nullable=False),
        sa.Column("unresolved_terms_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("business_domain", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("applicable_scope", sa.String(length=128), nullable=False, server_default=""),
        sa.Column("effective_from", sa.String(length=64), nullable=True),
        sa.Column("effective_to", sa.String(length=64), nullable=True),
        sa.Column("statement_type", sa.String(length=64), nullable=False, server_default=""),
        sa.Column("source_authority", sa.String(length=128), nullable=True),
        sa.Column("matched_entity_ref", sa.String(length=256), nullable=True),
        sa.Column("claim_sha256", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_zone_a_concept_mentions_project_term",
        "zone_a_concept_mentions",
        ["project_id", "normalized_term"],
    )
    op.create_index(
        "ix_zone_a_concept_mentions_project_version",
        "zone_a_concept_mentions",
        ["project_id", "version_id"],
    )


def downgrade() -> None:
    op.drop_index(
        "ix_zone_a_concept_mentions_project_version",
        table_name="zone_a_concept_mentions",
    )
    op.drop_index(
        "ix_zone_a_concept_mentions_project_term",
        table_name="zone_a_concept_mentions",
    )
    op.drop_table("zone_a_concept_mentions")

    op.drop_column("zone_a_migration_tasks", "requires_human_review")
    op.drop_column("zone_a_migration_tasks", "stale_ignored")
    op.drop_column("zone_a_migration_tasks", "candidate_manifest_sha256")
    op.drop_column("zone_a_migration_tasks", "verification_payload_json")
    op.drop_column("zone_a_migration_tasks", "generated_payload_json")
    op.drop_column("zone_a_migration_tasks", "verify_model")
    op.drop_column("zone_a_migration_tasks", "generate_model")
    op.drop_column("zone_a_migration_tasks", "completed_stages_json")
    op.drop_column("zone_a_migration_tasks", "failure_stage")

    op.drop_column("zone_a_document_versions", "parser_warnings_json")
    op.drop_column("zone_a_document_versions", "outbound_hints_json")
