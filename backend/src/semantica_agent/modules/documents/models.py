"""ORM models for Zone A folders, versioned source documents, and migration tasks."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class ZoneAFolder(Base):
    """Explicitly created multi-level folder path inside a project's Zone A repository."""

    __tablename__ = "zone_a_folders"
    __table_args__ = (
        UniqueConstraint("project_id", "folder_path", name="uq_zone_a_folders_project_path"),
    )

    folder_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    folder_path: Mapped[str] = mapped_column(String(256), nullable=False)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneADocument(Base):
    """Logical Zone A document scoped to `(project_id, folder_path, filename)`."""

    __tablename__ = "zone_a_documents"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "folder_path",
            "filename",
            name="uq_zone_a_doc_project_folder_file",
        ),
    )

    doc_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    folder_path: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    filename: Mapped[str] = mapped_column(String(200), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    file_format: Mapped[str] = mapped_column(String(16), nullable=False)
    latest_version_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    latest_version_number: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    published_version_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    migration_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    is_deprecated: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    is_frozen: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    latest_task_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneADocumentVersion(Base):
    """Immutable snapshot of an imported Zone A source file with line/section index."""

    __tablename__ = "zone_a_document_versions"
    __table_args__ = (
        UniqueConstraint("doc_id", "version_number", name="uq_zone_a_ver_doc_num"),
        UniqueConstraint(
            "doc_id",
            "content_sha256",
            "parser_version",
            name="uq_zone_a_ver_doc_hash_parser",
        ),
    )

    version_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    doc_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("zone_a_documents.doc_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_number: Mapped[int] = mapped_column(Integer, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    file_format: Mapped[str] = mapped_column(String(16), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False)
    parser_version: Mapped[str] = mapped_column(String(32), nullable=False)
    normalized_text: Mapped[str] = mapped_column(Text, nullable=False)
    lines_json: Mapped[str] = mapped_column(Text, nullable=False)
    sections_json: Mapped[str] = mapped_column(Text, nullable=False)
    migration_status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneAMigrationTask(Base):
    """Persistent Zone A dual-model migration task status & retry history."""

    __tablename__ = "zone_a_migration_tasks"

    task_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    doc_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("zone_a_documents.doc_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("zone_a_document_versions.version_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    dedupe_key: Mapped[str] = mapped_column(String(160), nullable=False, unique=True)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending")
    stage: Mapped[str] = mapped_column(String(32), nullable=False, default="queued")
    attempt_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
