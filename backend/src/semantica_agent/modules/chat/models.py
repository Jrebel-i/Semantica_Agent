from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator
from sqlalchemy import DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base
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
    lifecycle: Mapped[str] = mapped_column(String(16))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ChatConfiguration(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_runner: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=256)
    dialect: SqlDialect | None = None
    thinking_level: str | None = Field(default=None, min_length=1, max_length=32)


class CreateChatSession(ChatConfiguration):
    project_id: str = Field(min_length=1, max_length=48)
    title: Title = "新会话"


class ChatSessionItem(CreateChatSession):
    model_config = ConfigDict(from_attributes=True)
    session_id: str
    lifecycle: Lifecycle
    updated_at: datetime

    @field_validator("updated_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        return _as_utc(value)


class UpdateChatSession(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: Title | None = None
    lifecycle: Lifecycle | None = None
    configuration: ChatConfiguration | None = None
