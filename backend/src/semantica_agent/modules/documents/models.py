"""ORM models for Zone A folders, versioned source documents, and migration tasks."""

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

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
    snapshot_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    normalized_text: Mapped[str] = mapped_column(Text, nullable=False)
    lines_json: Mapped[str] = mapped_column(Text, nullable=False)
    sections_json: Mapped[str] = mapped_column(Text, nullable=False)
    outbound_hints_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    parser_warnings_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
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
    failure_stage: Mapped[str | None] = mapped_column(String(32), nullable=True)
    completed_stages_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    generate_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    verify_model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    generated_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    verification_payload_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    candidate_manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    legacy_baseline: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    stale_ignored: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    requires_human_review: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    outstanding_call_id: Mapped[str | None] = mapped_column(String(64))
    batch_plan_sha256: Mapped[str | None] = mapped_column(String(64))
    batches: Mapped[list["ZoneAMigrationBatch"]] = relationship(
        order_by="ZoneAMigrationBatch.number"
    )


class ZoneAMigrationCall(Base):
    __tablename__ = "zone_a_migration_calls"
    __table_args__ = (
        Index(
            "ix_zone_a_migration_calls_lookup",
            "task_id",
            "batch_number",
            "stage",
            "role",
            "request_sha256",
        ),
    )
    call_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("zone_a_migration_tasks.task_id", ondelete="CASCADE")
    )
    batch_number: Mapped[int] = mapped_column(Integer)
    stage: Mapped[str] = mapped_column(String(32))
    role: Mapped[str] = mapped_column(String(32), default="", server_default="")
    model_name: Mapped[str] = mapped_column(String(128))
    request_sha256: Mapped[str] = mapped_column(String(64))
    state: Mapped[str] = mapped_column(String(24))
    response_json: Mapped[str | None] = mapped_column(Text, deferred=True)
    error_code: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ZoneAMigrationBatch(Base):
    """Source anchor and stage results, scoped by the immutable owner task."""

    __tablename__ = "zone_a_migration_batches"
    task_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("zone_a_migration_tasks.task_id", ondelete="CASCADE"),
        primary_key=True,
    )
    number: Mapped[int] = mapped_column(Integer, primary_key=True)
    anchor_json: Mapped[str] = mapped_column(Text)
    stage: Mapped[str] = mapped_column(String(32))
    generated_json: Mapped[str | None] = mapped_column(Text, deferred=True)
    verified_json: Mapped[str | None] = mapped_column(Text, deferred=True)


class ZoneAConceptMention(Base):
    """Extracted and verified concept/rule mention anchored to an immutable A-zone version."""

    __tablename__ = "zone_a_concept_mentions"
    __table_args__ = (
        Index("ix_zone_a_concept_mentions_project_term", "project_id", "normalized_term"),
        Index("ix_zone_a_concept_mentions_project_version", "project_id", "version_id"),
    )

    mention_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
    )
    doc_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("zone_a_documents.doc_id", ondelete="CASCADE"),
        nullable=False,
    )
    version_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("zone_a_document_versions.version_id", ondelete="CASCADE"),
        nullable=False,
    )
    parser_version: Mapped[str] = mapped_column(String(32), nullable=False)
    section_id: Mapped[str] = mapped_column(String(64), nullable=False)
    start_line: Mapped[int] = mapped_column(Integer, nullable=False)
    end_line: Mapped[int] = mapped_column(Integer, nullable=False)
    start_offset: Mapped[int | None] = mapped_column(Integer)
    end_offset: Mapped[int | None] = mapped_column(Integer)
    normalized_term: Mapped[str] = mapped_column(String(256), nullable=False)
    triage_category: Mapped[str] = mapped_column(String(32), nullable=False)
    mention_role: Mapped[str] = mapped_column(String(48), nullable=False)
    summary_claim: Mapped[str] = mapped_column(Text, nullable=False)
    unresolved_terms_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    business_domain: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    applicable_scope: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    effective_from: Mapped[str | None] = mapped_column(String(64), nullable=True)
    effective_to: Mapped[str | None] = mapped_column(String(64), nullable=True)
    statement_type: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    source_authority: Mapped[str | None] = mapped_column(String(128), nullable=True)
    matched_entity_ref: Mapped[str | None] = mapped_column(String(256), nullable=True)
    claim_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneASnapshotEvent(Base):
    """Append-only input changes. Member deletion must not erase the change record."""

    __tablename__ = "zone_a_snapshot_events"
    __table_args__ = (Index("ix_zone_a_events_project", "project_id", "event_id"),)
    event_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48), ForeignKey("projects.project_id", ondelete="CASCADE"), nullable=False
    )
    doc_id: Mapped[str] = mapped_column(String(64), nullable=False)
    version_id: Mapped[str] = mapped_column(String(64), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    snapshot_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
