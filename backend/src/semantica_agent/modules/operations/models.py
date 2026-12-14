"""ORM models for platform model configuration and independent infra services."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class PlatformModelConfig(Base):
    """Singleton versioned configuration for Platform SK gateway & default models."""

    __tablename__ = "platform_model_configs"

    config_id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    default_distill_model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    default_verify_model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class InfraService(Base):
    """Versioned endpoint configuration and real probe snapshot for platform infra."""

    __tablename__ = "infra_services"

    service_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    component: Mapped[str] = mapped_column(String(128), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    params_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    requires_rebuild: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    health_status: Mapped[str] = mapped_column(String(24), nullable=False, default="unconfigured")
    last_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_probe_resource: Mapped[str | None] = mapped_column(String(128), nullable=True)
    last_probe_cleaned: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
