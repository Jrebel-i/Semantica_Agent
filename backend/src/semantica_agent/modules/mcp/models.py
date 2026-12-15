"""MCP contexts are bound to an individual SA, project, user and immutable release."""

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class McpSession(Base):
    __tablename__ = "mcp_sessions"
    session_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    sa_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("mcp_service_accounts.sa_id", ondelete="CASCADE")
    )
    protocol: Mapped[str] = mapped_column(String(16))
    initialized: Mapped[bool]
    searched_release: Mapped[str | None] = mapped_column(String(32))
    release_id: Mapped[str | None] = mapped_column(String(32))
    backend: Mapped[str | None] = mapped_column(String(16))
    evidence: Mapped[dict] = mapped_column(JSON)
    decision: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    active_clarification: Mapped[str | None] = mapped_column(String(32))
    revision: Mapped[int] = mapped_column(default=1)
    __mapper_args__ = {"version_id_col": revision}


class CliClarification(Base):
    """Owner, SA and fixed release follow the session. No bearer token is stored."""

    __tablename__ = "cli_clarifications"
    clarification_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    session_hash: Mapped[str] = mapped_column(
        ForeignKey("mcp_sessions.session_hash", ondelete="CASCADE"), index=True
    )
    fingerprint: Mapped[str] = mapped_column(String(64), unique=True)
    question: Mapped[str] = mapped_column(String(512))
    options: Mapped[list] = mapped_column(JSON)
    selected_option_key: Mapped[str | None] = mapped_column(String(160))
    revision: Mapped[int] = mapped_column(default=0)
