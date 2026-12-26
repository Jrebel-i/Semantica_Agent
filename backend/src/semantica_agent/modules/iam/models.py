"""ORM models for IAM roles, users, sessions, and authentication audit logs."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class IamRole(Base):
    """Built-in or custom RBAC role carrying permission codes."""

    __tablename__ = "iam_roles"

    role_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False)
    permissions_json: Mapped[str] = mapped_column(Text, nullable=False)
    is_builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class IamUser(Base):
    """Platform user account (admin password or external DingTalk identity)."""

    __tablename__ = "iam_users"

    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    auth_method: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False)
    role_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("iam_roles.role_id"),
        nullable=False,
    )
    password_hash: Mapped[str | None] = mapped_column(Text, nullable=True)
    external_subject: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    dingtalk_union_id: Mapped[str | None] = mapped_column(String(128), nullable=True, unique=True)
    dingtalk_open_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    dingtalk_corp_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


Index("ix_iam_users_directory", IamUser.created_at.desc(), IamUser.username)


class AuthSession(Base):
    """Persistent server-side session record enabling immediate logout and revocation."""

    __tablename__ = "auth_sessions"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("iam_users.user_id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    auth_method: Mapped[str] = mapped_column(String(32), nullable=False)
    issued_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    revoked_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    revoke_reason: Mapped[str | None] = mapped_column(String(64), nullable=True)


class AuthAuditLog(Base):
    """Sanitized authentication and authorization audit trail (never stores secrets)."""

    __tablename__ = "auth_audit_logs"
    __table_args__ = (
        Index("ix_audit_legacy_key", "legacy_key"),
        Index("ix_audit_project_id", "project_id"),
        Index("ix_audit_target_id", "target_id"),
        Index("ix_audit_request_id", "request_id"),
    )

    legacy_key: Mapped[str | None] = mapped_column(String(64))
    category: Mapped[str] = mapped_column(String(8), server_default="other")
    project_id: Mapped[str | None] = mapped_column(String(64))
    release_id: Mapped[str | None] = mapped_column(String(64))
    target_id: Mapped[str | None] = mapped_column(String(64))
    audit_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    actor_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    actor_username: Mapped[str | None] = mapped_column(String(64), nullable=True)
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    reason_code: Mapped[str | None] = mapped_column(String(64), nullable=True)
    request_id: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )


class DingTalkOAuthState(Base):
    """Single-use, browser-bound DingTalk OAuth state store preventing CSRF and replay."""

    __tablename__ = "dingtalk_oauth_states"

    state_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    browser_bind_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    redirect_uri: Mapped[str] = mapped_column(Text, nullable=False)
    return_to: Mapped[str | None] = mapped_column(String(512), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, index=True
    )
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
