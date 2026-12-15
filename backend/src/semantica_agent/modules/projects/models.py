"""ORM models for physically isolated projects, memberships, and per-project stores."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class Project(Base):
    """Project workspace (`warehouse` or `knowledge_only`) with isolated store bindings."""

    __tablename__ = "projects"

    project_id: Mapped[str] = mapped_column(String(48), primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    project_type: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    default_dialect: Mapped[str | None] = mapped_column(String(32), nullable=True)
    git_repo_url: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    dtb_pull_configured: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    storage_backend: Mapped[str] = mapped_column(
        String(16), default="legacy", server_default="legacy"
    )
    neo4j_db: Mapped[str | None] = mapped_column(String(64), nullable=True, unique=True)
    milvus_collection: Mapped[str | None] = mapped_column(String(80), nullable=True, unique=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, index=True)
    provision_state_json: Mapped[str] = mapped_column(Text, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    owner_token: Mapped[str] = mapped_column(String(64), nullable=False)
    git_head: Mapped[str | None] = mapped_column(String(64), nullable=True)
    b_table_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    members_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    archived_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ProjectMember(Base):
    """Project membership binding associating a user and role to a project."""

    __tablename__ = "project_members"

    project_id: Mapped[str] = mapped_column(
        String(48),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("iam_users.user_id", ondelete="CASCADE"),
        primary_key=True,
        index=True,
    )
    role_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("iam_roles.role_id"),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProjectIsolatedStore(Base):
    """Tracks provisioned isolated graph DBs & vector collections with strict owner tokens."""

    __tablename__ = "project_isolated_stores"

    store_kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    resource_name: Mapped[str] = mapped_column(String(80), primary_key=True)
    owner_project_id: Mapped[str] = mapped_column(String(48), nullable=False)
    owner_token: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ProjectStoreRecord(Base):
    """Per-store data record isolating entities strictly by (store_kind, resource_name)."""

    __tablename__ = "project_store_records"

    store_kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    resource_name: Mapped[str] = mapped_column(String(80), primary_key=True)
    record_key: Mapped[str] = mapped_column(String(128), primary_key=True)
    payload_json: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
