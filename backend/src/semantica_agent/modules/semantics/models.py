"""ORM models for Zone C semantic files, indexed entities, drafts, and commits."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class ZoneCFile(Base):
    """Committed C file. yaml_content stores canonical YAML or exact Markdown by path."""

    __tablename__ = "zone_c_files"
    __table_args__ = (
        UniqueConstraint("project_id", "file_path", name="uq_zone_c_files_project_path"),
    )

    file_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    file_path: Mapped[str] = mapped_column(String(256), nullable=False)
    layer: Mapped[str] = mapped_column(String(24), nullable=False)
    template_version: Mapped[int] = mapped_column(Integer, nullable=False)
    yaml_content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneCEntity(Base):
    """Indexed Zone C entity (`concept|metric|mapping|dataset|binding|join`)."""

    __tablename__ = "zone_c_entities"
    __table_args__ = (
        UniqueConstraint("project_id", "entity_ref", name="uq_zone_c_entities_project_ref"),
    )

    entity_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    entity_ref: Mapped[str] = mapped_column(String(192), nullable=False)
    entity_kind: Mapped[str] = mapped_column(String(24), nullable=False)
    sub_type: Mapped[str | None] = mapped_column(String(32), nullable=True)
    display_name: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    file_path: Mapped[str] = mapped_column(String(256), nullable=False)
    layer: Mapped[str] = mapped_column(String(24), nullable=False)
    origin: Mapped[str] = mapped_column(String(24), nullable=False)
    binding_status: Mapped[str] = mapped_column(String(24), nullable=False)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneCDraft(Base):
    """Reviewable manual or legacy-migration draft before human approval and Git commit."""

    __tablename__ = "zone_c_drafts"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "proposal_id",
            "revision",
            name="uq_zone_c_drafts_project_proposal_rev",
        ),
    )

    draft_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    proposal_id: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    file_path: Mapped[str] = mapped_column(String(256), nullable=False)
    operation: Mapped[str] = mapped_column(String(16), nullable=False)
    layer: Mapped[str] = mapped_column(String(24), nullable=False)
    template_version: Mapped[int] = mapped_column(Integer, nullable=False)
    base_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    yaml_content: Mapped[str] = mapped_column(Text, nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    diff_text: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_review")
    source: Mapped[str] = mapped_column(String(24), nullable=False, default="manual")
    batch_manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    review_items_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    stripped_states_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    commit_message: Mapped[str | None] = mapped_column(String(256), nullable=True)
    created_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneCCommit(Base):
    """Immutable commit ledger linking approved proposal revisions to Zone C repository commits."""

    __tablename__ = "zone_c_commits"

    commit_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    commit_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    manifest_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    proposal_id: Mapped[str] = mapped_column(String(64), nullable=False)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    file_path: Mapped[str] = mapped_column(String(256), nullable=False)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    commit_message: Mapped[str] = mapped_column(String(256), nullable=False)
    committed_by: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ZoneCCommitRun(Base):
    """Idempotent commit run tracking S11 approved revisions through Git & S07 build queue."""

    __tablename__ = "zone_c_commit_runs"
    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "proposal_id",
            "revision",
            name="uq_zone_c_commit_runs_project_proposal_rev",
        ),
    )

    commit_run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    proposal_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    revision: Mapped[int] = mapped_column(Integer, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    parent_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    base_c_commit: Mapped[str | None] = mapped_column(String(64), nullable=True)
    manifest_version: Mapped[str] = mapped_column(String(16), nullable=False, default="v1")
    manifest_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    evidence_sha256: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    file_paths_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    commit_message: Mapped[str] = mapped_column(String(256), nullable=False, default="")
    commit_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    build_job_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    recovered_from_git: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    error_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    conflict_details_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    committed_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    committed_by_username: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    committed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
