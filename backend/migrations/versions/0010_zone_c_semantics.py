"""Add Zone C files, entities, reviewable drafts, and commit history tables.

Revision ID: 0010_zone_c_semantics
Revises: 0009_zone_a_documents
Create Date: 2026-12-14 14:15:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0010_zone_c_semantics"
down_revision: str | Sequence[str] | None = "0009_zone_a_documents"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "zone_c_files",
        sa.Column("file_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("file_path", sa.String(length=256), nullable=False),
        sa.Column("layer", sa.String(length=24), nullable=False),
        sa.Column("template_version", sa.Integer(), nullable=False),
        sa.Column("yaml_content", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("updated_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "file_path", name="uq_zone_c_files_project_path"),
    )
    op.create_index("ix_zone_c_files_project_id", "zone_c_files", ["project_id"])

    op.create_table(
        "zone_c_entities",
        sa.Column("entity_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("entity_ref", sa.String(length=192), nullable=False),
        sa.Column("entity_kind", sa.String(length=24), nullable=False),
        sa.Column("sub_type", sa.String(length=32), nullable=True),
        sa.Column("display_name", sa.String(length=256), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("file_path", sa.String(length=256), nullable=False),
        sa.Column("layer", sa.String(length=24), nullable=False),
        sa.Column("origin", sa.String(length=24), nullable=False),
        sa.Column("binding_status", sa.String(length=24), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "entity_ref", name="uq_zone_c_entities_project_ref"),
    )
    op.create_index("ix_zone_c_entities_project_id", "zone_c_entities", ["project_id"])
    op.create_index("ix_zone_c_entities_file_path", "zone_c_entities", ["project_id", "file_path"])

    op.create_table(
        "zone_c_drafts",
        sa.Column("draft_id", sa.String(length=64), primary_key=True),
        sa.Column("proposal_id", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default="1"),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("file_path", sa.String(length=256), nullable=False),
        sa.Column("operation", sa.String(length=16), nullable=False),
        sa.Column("layer", sa.String(length=24), nullable=False),
        sa.Column("template_version", sa.Integer(), nullable=False),
        sa.Column("base_commit", sa.String(length=64), nullable=True),
        sa.Column("yaml_content", sa.Text(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("diff_text", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="pending_review"),
        sa.Column("source", sa.String(length=24), nullable=False, server_default="manual"),
        sa.Column("batch_manifest_sha256", sa.String(length=64), nullable=True),
        sa.Column("review_items_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("stripped_states_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("commit_message", sa.String(length=256), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "project_id",
            "proposal_id",
            "revision",
            name="uq_zone_c_drafts_project_proposal_rev",
        ),
    )
    op.create_index("ix_zone_c_drafts_project_id", "zone_c_drafts", ["project_id"])

    op.create_table(
        "zone_c_commits",
        sa.Column("commit_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("commit_sha", sa.String(length=64), nullable=False),
        sa.Column("proposal_id", sa.String(length=64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("file_path", sa.String(length=256), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("commit_message", sa.String(length=256), nullable=False),
        sa.Column("committed_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_zone_c_commits_project_id", "zone_c_commits", ["project_id"])


def downgrade() -> None:
    op.drop_index("ix_zone_c_commits_project_id", table_name="zone_c_commits")
    op.drop_table("zone_c_commits")
    op.drop_index("ix_zone_c_drafts_project_id", table_name="zone_c_drafts")
    op.drop_table("zone_c_drafts")
    op.drop_index("ix_zone_c_entities_file_path", table_name="zone_c_entities")
    op.drop_index("ix_zone_c_entities_project_id", table_name="zone_c_entities")
    op.drop_table("zone_c_entities")
    op.drop_index("ix_zone_c_files_project_id", table_name="zone_c_files")
    op.drop_table("zone_c_files")
