"""ORM models for platform model configuration and independent infra services."""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base


class PlatformModelConfig(Base):
    """Singleton versioned configuration for Platform SK gateway & default models."""

    __tablename__ = "platform_model_configs"

    config_id: Mapped[str] = mapped_column(String(32), primary_key=True, default="default")
    base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    default_distill_model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    default_verify_model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    secondary_verify_model: Mapped[str] = mapped_column(String(128), nullable=False, default="")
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


class AgentRunner(Base):
    """Registered Agent CLI runner with active vs candidate versions and readiness proof."""

    __tablename__ = "agent_runners"

    agent_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    npm_package: Mapped[str] = mapped_column(String(256), nullable=False)
    protocol_family: Mapped[str] = mapped_column(String(32), nullable=False)
    builtin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    default_models_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    pinned_version: Mapped[str] = mapped_column(String(64), nullable=False)
    active_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    active_image_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    handshake_verified: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    protocol_capabilities_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    candidate_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    candidate_image_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    candidate_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unverified")
    rollback_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    rollback_image_digest: Mapped[str | None] = mapped_column(String(128), nullable=True)
    readiness_status: Mapped[str] = mapped_column(String(32), nullable=False, default="unverified")
    last_verified_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_diagnostic: Mapped[str | None] = mapped_column(Text, nullable=True)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    updated_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class ModelCapabilitySnapshot(Base):
    """Measured LiteLLM model capabilities keyed by (model_id, gateway_base_url)."""

    __tablename__ = "model_capability_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "model_id",
            "gateway_base_url",
            name="uq_model_capability_model_gateway",
        ),
    )

    snapshot_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_id: Mapped[str] = mapped_column(String(160), nullable=False, index=True)
    gateway_base_url: Mapped[str] = mapped_column(String(512), nullable=False)
    gateway_config_version: Mapped[int] = mapped_column(Integer, nullable=False)
    vision_status: Mapped[str] = mapped_column(String(24), nullable=False)
    thinking_status: Mapped[str] = mapped_column(String(24), nullable=False)
    thinking_levels_json: Mapped[str] = mapped_column(Text, nullable=False, default="[]")
    probe_status: Mapped[str] = mapped_column(String(24), nullable=False)
    latency_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    probed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    diagnostic: Mapped[str | None] = mapped_column(Text, nullable=True)
    probed_by_user_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
