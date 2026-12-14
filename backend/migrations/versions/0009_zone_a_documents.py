"""Add Zone A folders, versioned documents, normalized text snapshots, and migration tasks.

Revision ID: 0009_zone_a_documents
Revises: 0008_credential_vault
Create Date: 2026-12-14 08:00:00+00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0009_zone_a_documents"
down_revision: str | Sequence[str] | None = "0008_credential_vault"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "zone_a_folders",
        sa.Column("folder_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("folder_path", sa.String(length=256), nullable=False),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("project_id", "folder_path", name="uq_zone_a_folders_project_path"),
    )
    op.create_index("ix_zone_a_folders_project_id", "zone_a_folders", ["project_id"])

    op.create_table(
        "zone_a_documents",
        sa.Column("doc_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("folder_path", sa.String(length=256), nullable=False, server_default=""),
        sa.Column("filename", sa.String(length=200), nullable=False),
        sa.Column("title", sa.String(length=256), nullable=False),
        sa.Column("file_format", sa.String(length=16), nullable=False),
        sa.Column("latest_version_id", sa.String(length=64), nullable=True),
        sa.Column("latest_version_number", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("published_version_id", sa.String(length=64), nullable=True),
        sa.Column(
            "migration_status", sa.String(length=24), nullable=False, server_default="pending"
        ),
        sa.Column("is_deprecated", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("is_frozen", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("latest_task_id", sa.String(length=64), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "project_id",
            "folder_path",
            "filename",
            name="uq_zone_a_doc_project_folder_file",
        ),
    )
    op.create_index("ix_zone_a_documents_project_id", "zone_a_documents", ["project_id"])

    op.create_table(
        "zone_a_document_versions",
        sa.Column("version_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "doc_id",
            sa.String(length=64),
            sa.ForeignKey("zone_a_documents.doc_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "project_id",
            sa.String(length=48),
            sa.ForeignKey("projects.project_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("version_number", sa.Integer(), nullable=False),
        sa.Column("content_sha256", sa.String(length=64), nullable=False),
        sa.Column("file_format", sa.String(length=16), nullable=False),
        sa.Column("file_size_bytes", sa.Integer(), nullable=False),
        sa.Column("parser_version", sa.String(length=32), nullable=False),
        sa.Column("normalized_text", sa.Text(), nullable=False),
        sa.Column("lines_json", sa.Text(), nullable=False),
        sa.Column("sections_json", sa.Text(), nullable=False),
        sa.Column(
            "migration_status", sa.String(length=24), nullable=False, server_default="pending"
        ),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("doc_id", "version_number", name="uq_zone_a_ver_doc_num"),
        sa.UniqueConstraint(
            "doc_id",
            "content_sha256",
            "parser_version",
            name="uq_zone_a_ver_doc_hash_parser",
        ),
    )
    op.create_index("ix_zone_a_document_versions_doc_id", "zone_a_document_versions", ["doc_id"])
    op.create_index(
        "ix_zone_a_document_versions_project_id", "zone_a_document_versions", ["project_id"]
    )

    op.create_table(
        "zone_a_migration_tasks",
        sa.Column("task_id", sa.String(length=64), primary_key=True),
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
        sa.Column("job_id", sa.String(length=64), nullable=True),
        sa.Column("dedupe_key", sa.String(length=160), nullable=False, unique=True),
        sa.Column("status", sa.String(length=24), nullable=False, server_default="pending"),
        sa.Column("stage", sa.String(length=32), nullable=False, server_default="queued"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("error_code", sa.String(length=64), nullable=True),
        sa.Column("error_detail", sa.Text(), nullable=True),
        sa.Column("created_by", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_zone_a_migration_tasks_project_id", "zone_a_migration_tasks", ["project_id"]
    )
    op.create_index("ix_zone_a_migration_tasks_doc_id", "zone_a_migration_tasks", ["doc_id"])
    op.create_index(
        "ix_zone_a_migration_tasks_version_id", "zone_a_migration_tasks", ["version_id"]
    )


def downgrade() -> None:
    op.drop_index("ix_zone_a_migration_tasks_version_id", table_name="zone_a_migration_tasks")
    op.drop_index("ix_zone_a_migration_tasks_doc_id", table_name="zone_a_migration_tasks")
    op.drop_index("ix_zone_a_migration_tasks_project_id", table_name="zone_a_migration_tasks")
    op.drop_table("zone_a_migration_tasks")

    op.drop_index("ix_zone_a_document_versions_project_id", table_name="zone_a_document_versions")
    op.drop_index("ix_zone_a_document_versions_doc_id", table_name="zone_a_document_versions")
    op.drop_table("zone_a_document_versions")

    op.drop_index("ix_zone_a_documents_project_id", table_name="zone_a_documents")
    op.drop_table("zone_a_documents")

    op.drop_index("ix_zone_a_folders_project_id", table_name="zone_a_folders")
    op.drop_table("zone_a_folders")
