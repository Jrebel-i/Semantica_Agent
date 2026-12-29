"""ORM models for personal skills and encrypted personal environment variables."""

from datetime import datetime

import sqlalchemy as sa
from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class PersonalSkill(Base):
    """Owner-isolated Skill package stored in the user's personal workspace."""

    __tablename__ = "personal_skills"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "name", name="uq_personal_skills_owner_name"),
    )

    skill_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("iam_users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(String(500), nullable=False)
    skill_md_content: Mapped[str] = mapped_column(Text, nullable=False)
    files_json: Mapped[str] = mapped_column(Text, nullable=False)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    total_size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="online")
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    content_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class PersonalEnvVar(Base):
    """Owner-scoped environment variable injected into the user's new chat sandbox."""

    __tablename__ = "personal_env_vars"
    __table_args__ = (
        UniqueConstraint("owner_user_id", "key", name="uq_personal_env_vars_owner_key"),
    )

    env_var_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("iam_users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    is_secret: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    plain_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    masked_value: Mapped[str | None] = mapped_column(String(64), nullable=True)
    key_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    nonce_b64: Mapped[str | None] = mapped_column(String(64), nullable=True)
    ciphertext_b64: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class McpServiceAccount(Base):
    """Owner-and-project-scoped MCP service account storing only a salted secret digest."""

    __tablename__ = "mcp_service_accounts"

    sa_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("iam_users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.project_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    client_id: Mapped[str] = mapped_column(String(149), nullable=False)
    name_suffix: Mapped[str] = mapped_column(String(32), nullable=False)
    scope: Mapped[str] = mapped_column(String(32), nullable=False)
    allow_interaction_upload: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )
    allow_knowledge_contributions: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa.false()
    )
    required_permissions_json: Mapped[str] = mapped_column(Text, nullable=False)
    secret_prefix: Mapped[str] = mapped_column(String(64), nullable=False)
    secret_salt: Mapped[str] = mapped_column(String(64), nullable=False)
    secret_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoke_reason: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    __table_args__ = (
        UniqueConstraint("client_id", name="uq_mcp_service_accounts_client_id"),
        Index("ix_mcp_service_accounts_owner_page", owner_user_id, created_at.desc(), sa_id.desc()),
    )


class PersonalModelCatalog(Base):
    """Only the latest sync for the current personal key may update this catalog."""

    __tablename__ = "personal_model_catalogs"
    credential_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("credentials.credential_id", ondelete="CASCADE"), primary_key=True
    )
    binding_ref: Mapped[str] = mapped_column(String(64), nullable=False)
    sync_id: Mapped[str] = mapped_column(String(32), nullable=False)
    models_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    synced_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    sync_failed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class PersonalModelBinding(Base):
    """Absence inherits defaults. A stored empty list means an explicit opt-out."""

    __tablename__ = "personal_model_bindings"
    user_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("iam_users.user_id", ondelete="CASCADE"), primary_key=True
    )
    agent_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("agent_runners.agent_id", ondelete="CASCADE"), primary_key=True
    )
    model_ids_json: Mapped[str] = mapped_column(Text, nullable=False)
