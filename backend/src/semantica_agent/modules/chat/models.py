from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, UniqueConstraint, false
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.evaluation.models import TicketReceipt
from semantica_agent.modules.iam.usecases import _as_utc
from semantica_agent.modules.projects.usecases import SqlDialect

Lifecycle = Literal["active", "archived"]
Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)]


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (
        Index(
            "ix_chat_sessions_history",
            "owner_user_id",
            "project_id",
            "lifecycle",
            "pinned",
            "updated_at",
            "session_id",
        ),
    )

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    owner_user_id: Mapped[str] = mapped_column(String(64), ForeignKey("iam_users.user_id"))
    project_id: Mapped[str] = mapped_column(String(48), ForeignKey("projects.project_id"))
    title: Mapped[str] = mapped_column(String(128))
    agent_runner: Mapped[str] = mapped_column(String(64))
    model_id: Mapped[str] = mapped_column(String(256))
    dialect: Mapped[str | None] = mapped_column(String(16))
    thinking_level: Mapped[str | None] = mapped_column(String(32))
    shared_summary: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    pinned: Mapped[bool] = mapped_column(default=False, server_default=false())
    lifecycle: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    def require_active(self):
        if self.lifecycle != "active":
            raise AppError.conflict("CHAT_ARCHIVED", "请先恢复会话")


class ChatConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_runner: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=256)
    dialect: SqlDialect | None = None
    thinking_level: str | None = Field(default=None, min_length=1, max_length=32)


class CreateChatSession(ChatConfiguration):
    project_id: str = Field(min_length=1, max_length=48)
    title: Title = "新会话"


class SendMessage(ChatConfiguration):
    client_request_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    content: str = Field(min_length=1, max_length=512)
    attachments: list[str] = Field(default_factory=list, max_length=5)
    active_personal_skill_versions: dict[str, int] | None = Field(default=None, max_length=5)
    active_personal_skill_ids: list[str] = Field(default_factory=list, max_length=5)


class StopMessage(BaseModel):
    run_id: str = Field(min_length=1, max_length=32)


class RunEvent(BaseModel):
    event: str
    data: dict


class RunItem(BaseModel):
    answer_mode: (
        Literal["semantic_query", "metadata_discovery", "physical_check", "explanation_only"] | None
    ) = None
    metadata_context: dict | None = None
    mapping_unavailable: bool | None = None
    execution_notice: str | None = None
    execution_restricted: bool | None = None
    resolved_clarification: str | None = None
    is_evaluation: bool = False
    ticket: TicketReceipt | None = None
    client_request_id: str | None = None
    run_id: str
    message_id: str
    content: str
    status: Literal["running", "clarifying", "planned", "completed", "cancelled", "failed"]
    events: list[RunEvent]


class SharePreviewInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message_id: str = Field(min_length=1, max_length=32)


class ShareInput(SharePreviewInput):
    preview_digest: str
    expires_days: Literal[1, 7, 30]

    @field_validator("expires_days", mode="before")
    @classmethod
    def whole_days(cls, value):
        # Literal[1] alone accepts true and 1.0 through Python equality.
        if type(value) is not int:
            raise ValueError("请选择整数天数")
        return value


class SharedSummary(BaseModel):
    question_summary: str
    answer_summary: str
    release_id: str


class SharePreview(SharedSummary):
    preview_digest: str


class ShareItem(SharedSummary):
    share_id: str
    project_id: str
    created_at: datetime
    expires_at: datetime


class ChatSessionItem(CreateChatSession):
    pinned: bool = False
    shared_summary: SharedSummary | None = None
    shares: list[ShareItem] = Field(default_factory=list)
    model_config = ConfigDict(from_attributes=True)
    session_id: str
    lifecycle: Lifecycle
    runs: list[RunItem] = Field(default_factory=list)
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        return _as_utc(value)


class UpdateChatSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    pinned: bool | None = Field(default=None, strict=True)
    title: Title | None = None
    lifecycle: Lifecycle | None = None
    configuration: ChatConfiguration | None = None
    share: ShareInput | None = None


class ChatRun(Base):
    is_evaluation: Mapped[bool] = mapped_column(default=False)
    resolved_clarification: Mapped[str | None] = mapped_column(nullable=True)
    __tablename__ = "chat_runs"
    __table_args__ = (UniqueConstraint("session_id", "client_request_id"),)
    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    session_id: Mapped[str] = mapped_column(
        ForeignKey("chat_sessions.session_id", ondelete="CASCADE")
    )
    login_session_id: Mapped[str] = mapped_column(String(64))
    active_slot: Mapped[str | None] = mapped_column(String(64), unique=True)
    message_id: Mapped[str] = mapped_column(String(32), unique=True)
    client_request_id: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    content: Mapped[str] = mapped_column(String(512))
    user_id: Mapped[str] = mapped_column(String(64))
    project_id: Mapped[str] = mapped_column(String(48))
    release_id: Mapped[str] = mapped_column(String(32))
    backend: Mapped[str] = mapped_column(String(16))
    agent_runner: Mapped[str] = mapped_column(String(64))
    model_id: Mapped[str] = mapped_column(String(256))
    thinking_level: Mapped[str | None] = mapped_column(String(32))
    dialect: Mapped[str | None] = mapped_column(String(16))
    mcp_hash: Mapped[str] = mapped_column(String(64))
    model_hash: Mapped[str] = mapped_column(String(64))
    clarification: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    runner_build: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    context_manifest: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    search_done: Mapped[bool] = mapped_column(default=False)
    status: Mapped[str] = mapped_column(String(16))
    seq: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ChatEvent(Base):
    __tablename__ = "chat_events"
    run_id: Mapped[str] = mapped_column(
        ForeignKey("chat_runs.run_id", ondelete="CASCADE"), primary_key=True
    )
    seq: Mapped[int] = mapped_column(primary_key=True)
    event: Mapped[str] = mapped_column(String(32))
    payload: Mapped[dict] = mapped_column(JSON)
