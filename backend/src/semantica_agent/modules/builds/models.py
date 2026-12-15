"""A build becomes an immutable release when its attempt is published."""

from sqlalchemy import ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, deferred, mapped_column

from semantica_agent.db.base import Base


class Build(Base):
    __tablename__ = "knowledge_builds"
    __table_args__ = (UniqueConstraint("project_id", "published_digest"),)

    job_id: Mapped[str] = mapped_column(ForeignKey("background_jobs.job_id"), primary_key=True)
    project_id: Mapped[str] = mapped_column(ForeignKey("projects.project_id"), index=True)
    trigger_reason: Mapped[str] = mapped_column(String(200))
    base_release: Mapped[str | None] = mapped_column(String(32))
    a_version: Mapped[str | None] = mapped_column(Text)
    b_version: Mapped[str | None] = mapped_column(Text)
    c_commit: Mapped[str | None] = mapped_column(Text)
    manifest: Mapped[str] = deferred(mapped_column(Text, nullable=False))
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
