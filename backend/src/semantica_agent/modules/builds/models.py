"""A build becomes an immutable release when its attempt is published."""

from datetime import datetime

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, deferred, mapped_column

from semantica_agent.db.base import Base


class Build(Base):
    __tablename__ = "knowledge_builds"
    __table_args__ = (
        CheckConstraint("storage_backend = 'postgresql'", name="storage_backend"),
        UniqueConstraint("project_id", "published_digest"),
    )

    job_id: Mapped[str] = mapped_column(ForeignKey("background_jobs.job_id"), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.project_id"), index=True)
    storage_backend: Mapped[str] = mapped_column(
        String(16), default="postgresql", server_default="postgresql"
    )
    document_mode: Mapped[str | None] = mapped_column(String(16))
    online_recall: Mapped[bool | None]
    trigger_reason: Mapped[str] = mapped_column(String(200))
    base_release: Mapped[str | None] = mapped_column(String(32))
    a_version: Mapped[str | None] = mapped_column(Text)
    b_version: Mapped[str | None] = mapped_column(Text)
    c_commit: Mapped[str | None] = mapped_column(Text)
    manifest: Mapped[str] = deferred(mapped_column(Text, nullable=False))
    mode: Mapped[str] = mapped_column(String(16), default="full", server_default="full")
    reused_chunks: Mapped[int] = mapped_column(default=0, server_default="0")
    report_json: Mapped[str | None] = mapped_column(Text, deferred=True)
    stage: Mapped[str] = mapped_column(String(20))
    graph_total: Mapped[int]
    chunk_total: Mapped[int]
    graph_count: Mapped[int]
    chunk_count: Mapped[int]
    release_id: Mapped[str | None] = mapped_column(String(32), unique=True)
    published_digest: Mapped[str | None] = mapped_column(String(64))


class CurrentRelease(Base):
    __tablename__ = "knowledge_current"

    project_id: Mapped[str] = mapped_column(ForeignKey("projects.project_id"), primary_key=True)
    release_id: Mapped[str] = mapped_column(ForeignKey("knowledge_builds.release_id"))


class RuntimeDisable(Base):
    """A damaged dependency stays disabled across pointer changes."""

    __tablename__ = "knowledge_disables"
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.project_id"), primary_key=True)
    ref: Mapped[str] = mapped_column(Text, primary_key=True)
    reasons: Mapped[str] = mapped_column(Text)
    source_job_id: Mapped[str] = mapped_column(ForeignKey("knowledge_builds.job_id"))


class Rollback(Base):
    __tablename__ = "knowledge_rollbacks"
    rollback_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.project_id"))
    previous: Mapped[str] = mapped_column(ForeignKey("knowledge_builds.release_id"))
    target: Mapped[str] = mapped_column(ForeignKey("knowledge_builds.release_id"))
    user_id: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
