"""Agent runner registry, startup/handshake verification, and LiteLLM capability probes."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_USER_LITELLM_SK,
    _validate_approved_gateway,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _as_utc,
    _format_utc,
    _record_audit,
    _utc_now,
)
from semantica_agent.modules.operations.models import AgentRunner, ModelCapabilitySnapshot
from semantica_agent.modules.operations.probing import (
    AgentRunnerVerifier,
    CapabilitySupportStatus,
    ModelCapabilityProber,
    ModelProbeStatus,
    RunnerCandidateStatus,
    RunnerProtocolFamily,
    RunnerReadinessStatus,
    ThinkingLevel,
    scrub_secrets_from_text,
)
from semantica_agent.modules.operations.usecases import (
    _ensure_platform_model_config,
    _safe_json_dict,
)

AGENT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
NPM_PACKAGE_RE = re.compile(r"^(@[a-z0-9~][a-z0-9._~-]*/)?[a-z0-9~][a-z0-9._~-]*$")
SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?$")
IMAGE_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#@+-]{0,159}$")


@dataclass(frozen=True, slots=True)
class _BuiltinRunnerSeed:
    agent_id: str
    display_name: str
    npm_package: str
    pinned_version: str
    protocol_family: RunnerProtocolFamily
    default_models: tuple[str, ...]
    enabled: bool


_BUILTIN_RUNNERS: tuple[_BuiltinRunnerSeed, ...] = (
    _BuiltinRunnerSeed(
        agent_id="pi",
        display_name="pi Coding Agent (RPC)",
        npm_package="@mariozechner/pi-coding-agent",
        pinned_version="0.52.3",
        protocol_family="pi_rpc",
        default_models=(
            "deepseek-v4.1-flash#claude",
            "claude-sonnet-4-20250514#claude",
            "qwen3-coder-plus",
        ),
        enabled=True,
    ),
    _BuiltinRunnerSeed(
        agent_id="claude",
        display_name="Claude Code Agent",
        npm_package="@anthropic-ai/claude-code",
        pinned_version="1.0.24",
        protocol_family="anthropic_claude",
        default_models=(
            "claude-sonnet-4-20250514#claude",
            "deepseek-v4.1-flash#claude",
        ),
        enabled=False,
    ),
    _BuiltinRunnerSeed(
        agent_id="codex",
        display_name="OpenAI Codex CLI",
        npm_package="@openai/codex",
        pinned_version="0.19.0",
        protocol_family="openai_codex",
        default_models=(
            "gpt-5-codex#codex",
            "deepseek-v4.1-flash#codex",
        ),
        enabled=False,
    ),
)


def _safe_json_str_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(item) for item in parsed if isinstance(item, str)]
    except json.JSONDecodeError:
        pass
    return []


def _validate_agent_id(value: str) -> str:
    cleaned = value.strip()
    if not AGENT_ID_RE.fullmatch(cleaned):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="agent_id must match ^[a-z0-9][a-z0-9_-]{0,63}$",
        )
    return cleaned


def _validate_npm_package(value: str) -> str:
    cleaned = value.strip()
    if not NPM_PACKAGE_RE.fullmatch(cleaned) or len(cleaned) > 256:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="npm_package must be a valid scoped or unscoped npm package name",
        )
    return cleaned


def _validate_semver(value: str) -> str:
    cleaned = value.strip()
    if not SEMVER_RE.fullmatch(cleaned) or len(cleaned) > 64:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="pinned_version must be a pinned SemVer string (e.g. 0.52.3)",
        )
    return cleaned


def _validate_image_digest(value: str) -> str:
    cleaned = value.strip()
    if not IMAGE_DIGEST_RE.fullmatch(cleaned):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="image_digest must match sha256:<64 hex characters>",
        )
    return cleaned


def _validate_model_id(value: str) -> str:
    cleaned = value.strip()
    if not MODEL_ID_RE.fullmatch(cleaned):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="model_id contains invalid characters or exceeds 160 characters",
        )
    return cleaned


def _normalize_default_models(models: list[str]) -> list[str]:
    if len(models) > 64:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="default_models cannot contain more than 64 entries",
        )
    seen: list[str] = []
    for item in models:
        cleaned = _validate_model_id(item)
        if cleaned not in seen:
            seen.append(cleaned)
    return seen


class CreateAgentRunnerInput(BaseModel):
    """Payload for POST /api/v1/admin/agent-runners (free commands forbidden)."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str = Field(min_length=1, max_length=64)
    display_name: str = Field(min_length=1, max_length=128)
    npm_package: str = Field(min_length=1, max_length=256)
    pinned_version: str = Field(min_length=1, max_length=64)
    protocol_family: RunnerProtocolFamily
    default_models: list[str] = Field(default_factory=list)
    candidate_image_digest: str | None = Field(default=None, max_length=128)
    enabled: bool = True

    @field_validator(
        "agent_id",
        "display_name",
        "npm_package",
        "pinned_version",
        "candidate_image_digest",
        mode="before",
    )
    @classmethod
    def _strip_strings(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


class UpdateAgentRunnerInput(BaseModel):
    """Payload for PATCH /api/v1/admin/agent-runners/{agent_id} (free commands forbidden)."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    pinned_version: str | None = Field(default=None, max_length=64)
    candidate_image_digest: str | None = Field(default=None, max_length=128)
    default_models: list[str] | None = None
    enabled: bool | None = None

    @field_validator("display_name", "pinned_version", "candidate_image_digest", mode="before")
    @classmethod
    def _strip_optional_strings(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class VerifyAgentRunnerInput(BaseModel):
    """Payload for POST /api/v1/admin/agent-runners/{agent_id}/verify."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, ge=1)
    candidate_version: str | None = Field(default=None, max_length=64)
    candidate_image_digest: str | None = Field(default=None, max_length=128)

    @field_validator("candidate_version", "candidate_image_digest", mode="before")
    @classmethod
    def _strip_verify_strings(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class ProbeModelCapabilityInput(BaseModel):
    """Payload for POST /api/v1/admin/litellm/models/{model_id}/probe."""

    model_config = ConfigDict(extra="forbid")

    explicit_authorized: bool = True
    gateway_base_url: str | None = Field(default=None, max_length=512)
    expected_config_version: int | None = Field(default=None, ge=1)

    @field_validator("gateway_base_url", mode="before")
    @classmethod
    def _strip_gateway(cls, value: object) -> object:
        if isinstance(value, str):
            cleaned = value.strip()
            return cleaned or None
        return value


class AgentRunnerItem(BaseModel):
    """Serialized runner registry entry separating registration, candidate, and active readiness."""

    agent_id: str
    display_name: str
    npm_package: str
    protocol_family: RunnerProtocolFamily
    builtin: bool
    enabled: bool
    default_models: list[str] = Field(default_factory=list)
    pinned_version: str
    active_version: str | None = None
    active_image_digest: str | None = None
    handshake_verified: bool
    protocol_capabilities: dict[str, Any] = Field(default_factory=dict)
    candidate_version: str | None = None
    candidate_image_digest: str | None = None
    candidate_status: RunnerCandidateStatus
    rollback_version: str | None = None
    rollback_image_digest: str | None = None
    readiness_status: RunnerReadinessStatus
    selectable: bool
    last_verified_at_utc: str | None = None
    last_latency_ms: int | None = None
    last_diagnostic: str | None = None
    version: int
    updated_at_utc: str


class AgentRunnersListData(BaseModel):
    """Response payload for GET /api/v1/admin/agent-runners."""

    items: list[AgentRunnerItem] = Field(default_factory=list)
    selectable_count: int
    platform_config_version: int


class AgentRunnerVerifyData(BaseModel):
    """Response payload for POST /api/v1/admin/agent-runners/{agent_id}/verify."""

    runner: AgentRunnerItem
    verification_status: RunnerReadinessStatus
    startup_ok: bool
    handshake_ok: bool
    stale_ignored: bool = False
    diagnostic: str | None = None


class ModelCapabilityItem(BaseModel):
    """Measured vision & thinking capability snapshot for a LiteLLM model."""

    snapshot_id: str
    model_id: str
    gateway_base_url: str
    gateway_config_version: int
    vision_status: CapabilitySupportStatus
    vision_supported: bool | None = None
    thinking_status: CapabilitySupportStatus
    thinking_levels: list[ThinkingLevel] = Field(default_factory=list)
    probe_status: ModelProbeStatus
    snapshot_stale: bool
    stale_reason: str | None = None
    latency_ms: int | None = None
    probed_at_utc: str
    diagnostic: str | None = None


class ModelCapabilitiesListData(BaseModel):
    """Response payload for GET /api/v1/admin/litellm/models/capabilities."""

    items: list[ModelCapabilityItem] = Field(default_factory=list)
    platform_config_version: int
    platform_gateway_base_url: str
    stale_threshold_seconds: int


class ModelCapabilityProbeResultData(BaseModel):
    """Response payload for POST /api/v1/admin/litellm/models/{model_id}/probe."""

    snapshot: ModelCapabilityItem | None = None
    measured_at_utc: str
    probe_status: ModelProbeStatus
    vision_status: CapabilitySupportStatus
    thinking_status: CapabilitySupportStatus
    thinking_levels: list[ThinkingLevel] = Field(default_factory=list)
    stale_ignored: bool = False
    persisted: bool
    diagnostic: str | None = None


def _ensure_builtin_agent_runners(
    session,  # type: ignore[no-untyped-def]
    *,
    ts: datetime,
) -> list[AgentRunner]:
    existing = {row.agent_id: row for row in session.scalars(select(AgentRunner)).all()}
    for seed in _BUILTIN_RUNNERS:
        if seed.agent_id in existing:
            continue
        row = AgentRunner(
            agent_id=seed.agent_id,
            display_name=seed.display_name,
            npm_package=seed.npm_package,
            protocol_family=seed.protocol_family,
            builtin=True,
            enabled=seed.enabled,
            default_models_json=json.dumps(list(seed.default_models), ensure_ascii=False),
            pinned_version=seed.pinned_version,
            active_version=None,
            active_image_digest=None,
            handshake_verified=False,
            protocol_capabilities_json="{}",
            candidate_version=seed.pinned_version,
            candidate_image_digest=None,
            candidate_status="unverified",
            rollback_version=None,
            rollback_image_digest=None,
            readiness_status="unverified",
            last_verified_at=None,
            last_latency_ms=None,
            last_diagnostic=None,
            version=1,
            updated_by_user_id=None,
            created_at=ts,
            updated_at=ts,
        )
        session.add(row)
        existing[seed.agent_id] = row
    session.flush()
    builtin_order = {seed.agent_id: idx for idx, seed in enumerate(_BUILTIN_RUNNERS)}
    return sorted(
        existing.values(),
        key=lambda r: (
            0 if r.builtin else 1,
            builtin_order.get(r.agent_id, 999),
            r.agent_id,
        ),
    )


def _complete_capabilities(caps):
    return all(caps.get(key) is True for key in ("streaming", "mcp_http", "tool_cancel"))


def _is_runner_selectable(row: AgentRunner) -> bool:
    return bool(
        row.enabled
        and row.readiness_status == "ready"
        and row.handshake_verified
        and _complete_capabilities(_safe_json_dict(row.protocol_capabilities_json))
        and row.active_version
        and row.active_image_digest
    )


def active_build(row: AgentRunner):
    return dict(
        npm_package=row.npm_package,
        pinned_version=row.active_version,
        protocol_family=row.protocol_family,
        image_digest=row.active_image_digest,
    )


def allowed(settings, agent_id, build):
    return bool(settings.chat_sandbox and settings.chat_sandbox.resolve(agent_id, build))


def _serialize_runner(row: AgentRunner, settings: Settings) -> AgentRunnerItem:
    return AgentRunnerItem(
        agent_id=row.agent_id,
        display_name=row.display_name,
        npm_package=row.npm_package,
        protocol_family=row.protocol_family,  # type: ignore[arg-type]
        builtin=bool(row.builtin),
        enabled=bool(row.enabled),
        default_models=_safe_json_str_list(row.default_models_json),
        pinned_version=row.pinned_version,
        active_version=row.active_version,
        active_image_digest=row.active_image_digest,
        handshake_verified=bool(row.handshake_verified),
        protocol_capabilities=_safe_json_dict(row.protocol_capabilities_json),
        candidate_version=row.candidate_version,
        candidate_image_digest=row.candidate_image_digest,
        candidate_status=row.candidate_status,  # type: ignore[arg-type]
        rollback_version=row.rollback_version,
        rollback_image_digest=row.rollback_image_digest,
        readiness_status=row.readiness_status,  # type: ignore[arg-type]
        selectable=_is_runner_selectable(row)
        and allowed(settings, row.agent_id, active_build(row)),
        last_verified_at_utc=(
            _format_utc(row.last_verified_at) if row.last_verified_at is not None else None
        ),
        last_latency_ms=row.last_latency_ms,
        last_diagnostic=row.last_diagnostic,
        version=int(row.version),
        updated_at_utc=_format_utc(row.updated_at),
    )


def _serialize_capability(
    row: ModelCapabilitySnapshot,
    *,
    current_gateway_base_url: str,
    current_config_version: int,
    stale_seconds: int,
    now: datetime,
) -> ModelCapabilityItem:
    stale_reason: str | None = None
    if row.gateway_base_url != current_gateway_base_url:
        stale_reason = "gateway_changed"
    elif int(row.gateway_config_version) != current_config_version:
        stale_reason = "config_version_changed"
    elif (now - _as_utc(row.probed_at)).total_seconds() > stale_seconds:
        stale_reason = "ttl_expired"

    vision_supported: bool | None = None
    if row.vision_status == "supported":
        vision_supported = True
    elif row.vision_status == "unsupported":
        vision_supported = False

    levels = [
        lvl
        for lvl in _safe_json_str_list(row.thinking_levels_json)
        if lvl in {"off", "low", "medium", "high"}
    ]
    return ModelCapabilityItem(
        snapshot_id=row.snapshot_id,
        model_id=row.model_id,
        gateway_base_url=row.gateway_base_url,
        gateway_config_version=int(row.gateway_config_version),
        vision_status=row.vision_status,  # type: ignore[arg-type]
        vision_supported=vision_supported,
        thinking_status=row.thinking_status,  # type: ignore[arg-type]
        thinking_levels=levels,  # type: ignore[arg-type]
        probe_status=row.probe_status,  # type: ignore[arg-type]
        snapshot_stale=stale_reason is not None,
        stale_reason=stale_reason,
        latency_ms=row.latency_ms,
        probed_at_utc=_format_utc(row.probed_at),
        diagnostic=row.diagnostic,
    )


def list_agent_runners(
    engine: Engine,
    settings: Settings,
    *,
    actor: SessionData,
    now: datetime | None = None,
) -> AgentRunnersListData:
    """List built-in and custom agent runners with readiness and selectable status."""
    require_permission(actor, "admin:platform")
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            rows = _ensure_builtin_agent_runners(session, ts=ts)
            cfg = _ensure_platform_model_config(session, settings, ts=ts)
            session.commit()
            items = [_serialize_runner(r, settings) for r in rows]
            return AgentRunnersListData(
                items=items,
                selectable_count=sum(1 for item in items if item.selectable),
                platform_config_version=int(cfg.version),
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while listing agent runners",
        ) from exc


def create_agent_runner(
    engine: Engine,
    settings: Settings,  # noqa: ARG001
    payload: CreateAgentRunnerInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> AgentRunnerItem:
    """Register a custom NPM agent runner in unverified state until startup/handshake passes."""
    require_permission(actor, "admin:platform")
    agent_id = _validate_agent_id(payload.agent_id)
    npm_package = _validate_npm_package(payload.npm_package)
    pinned_version = _validate_semver(payload.pinned_version)
    models = _normalize_default_models(payload.default_models)
    candidate_digest = (
        _validate_image_digest(payload.candidate_image_digest)
        if payload.candidate_image_digest
        else None
    )

    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            _ensure_builtin_agent_runners(session, ts=ts)
            if session.scalar(select(AgentRunner).where(AgentRunner.agent_id == agent_id)):
                raise AppError(
                    status_code=409,
                    code="AGENT_RUNNER_ALREADY_EXISTS",
                    message=f"Agent runner '{agent_id}' already exists",
                )
            row = AgentRunner(
                agent_id=agent_id,
                display_name=payload.display_name.strip(),
                npm_package=npm_package,
                protocol_family=payload.protocol_family,
                builtin=False,
                enabled=payload.enabled,
                default_models_json=json.dumps(models, ensure_ascii=False),
                pinned_version=pinned_version,
                active_version=None,
                active_image_digest=None,
                handshake_verified=False,
                protocol_capabilities_json="{}",
                candidate_version=pinned_version,
                candidate_image_digest=candidate_digest,
                candidate_status="pending_verification" if candidate_digest else "unverified",
                rollback_version=None,
                rollback_image_digest=None,
                readiness_status="unverified",
                last_verified_at=None,
                last_latency_ms=None,
                last_diagnostic=None,
                version=1,
                updated_by_user_id=actor.user.user_id,
                created_at=ts,
                updated_at=ts,
            )
            session.add(row)
            _record_audit(
                session,
                action="agent_runner_registered",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"agent={agent_id};version={pinned_version}",
            )
            session.commit()
            return _serialize_runner(row, settings)
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while registering agent runner",
        ) from exc


def update_agent_runner(
    engine: Engine,
    settings: Settings,  # noqa: ARG001
    agent_id: str,
    payload: UpdateAgentRunnerInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> AgentRunnerItem:
    """Update runner metadata/defaults or stage a candidate version without replacing active."""
    require_permission(actor, "admin:platform")
    cleaned_id = _validate_agent_id(agent_id)
    new_pinned = _validate_semver(payload.pinned_version) if payload.pinned_version else None
    new_digest = (
        _validate_image_digest(payload.candidate_image_digest)
        if payload.candidate_image_digest
        else None
    )
    new_models = (
        _normalize_default_models(payload.default_models)
        if payload.default_models is not None
        else None
    )

    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            _ensure_builtin_agent_runners(session, ts=ts)
            row = session.get(AgentRunner, cleaned_id, populate_existing=True, with_for_update=True)
            if row is None:
                raise AppError(
                    status_code=404,
                    code="AGENT_RUNNER_NOT_FOUND",
                    message=f"Agent runner '{cleaned_id}' not found",
                )
            if int(row.version) != payload.expected_version:
                raise AppError(
                    status_code=409,
                    code="CONFIG_VERSION_CONFLICT",
                    message=(
                        f"Agent runner '{cleaned_id}' version conflict: expected "
                        f"{payload.expected_version}, current {row.version}"
                    ),
                )

            if payload.display_name is not None:
                row.display_name = payload.display_name.strip()
            if new_models is not None:
                row.default_models_json = json.dumps(new_models, ensure_ascii=False)
            if payload.enabled is not None:
                row.enabled = payload.enabled

            if new_pinned is not None and new_pinned != row.pinned_version:
                row.pinned_version = new_pinned
                row.candidate_version = new_pinned
                row.candidate_status = "pending_verification"
                if row.active_version is None:
                    row.readiness_status = "unverified"
                    row.handshake_verified = False

            if new_digest is not None and new_digest != row.candidate_image_digest:
                row.candidate_image_digest = new_digest
                if row.candidate_version is None:
                    row.candidate_version = row.pinned_version
                row.candidate_status = "pending_verification"

            row.version = int(row.version) + 1
            row.updated_by_user_id = actor.user.user_id
            row.updated_at = ts

            _record_audit(
                session,
                action="agent_runner_updated",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"agent={cleaned_id};version={row.version};enabled={row.enabled}",
            )
            session.commit()
            return _serialize_runner(row, settings)
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while updating agent runner",
        ) from exc


def verify_agent_runner(
    engine: Engine,
    settings: Settings,  # noqa: ARG001
    verifier: AgentRunnerVerifier,
    agent_id: str,
    payload: VerifyAgentRunnerInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> AgentRunnerVerifyData:
    """Verify runner startup + handshake; preserve existing active version if upgrade fails."""
    require_permission(actor, "admin:platform")
    cleaned_id = _validate_agent_id(agent_id)
    req_version = _validate_semver(payload.candidate_version) if payload.candidate_version else None
    req_digest = (
        _validate_image_digest(payload.candidate_image_digest)
        if payload.candidate_image_digest
        else None
    )

    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _ensure_builtin_agent_runners(session, ts=ts)
        row = session.get(AgentRunner, cleaned_id, populate_existing=True, with_for_update=True)
        if row is None:
            raise AppError(
                status_code=404,
                code="AGENT_RUNNER_NOT_FOUND",
                message=f"Agent runner '{cleaned_id}' not found",
            )
        if payload.expected_version is not None and int(row.version) != payload.expected_version:
            raise AppError(
                status_code=409,
                code="CONFIG_VERSION_CONFLICT",
                message=(
                    f"Agent runner '{cleaned_id}' version conflict: expected "
                    f"{payload.expected_version}, current {row.version}"
                ),
            )
        target_version = req_version or row.candidate_version or row.pinned_version
        target_digest = req_digest or row.candidate_image_digest or row.active_image_digest
        if not target_digest:
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message=(
                    "candidate_image_digest (sha256:...) is required to verify "
                    "startup and handshake"
                ),
            )

        if not allowed(
            settings,
            cleaned_id,
            dict(
                npm_package=row.npm_package,
                pinned_version=target_version,
                protocol_family=row.protocol_family,
                image_digest=target_digest,
            ),
        ):
            raise AppError(
                status_code=422,
                code="RUNNER_IMAGE_UNAPPROVED",
                message="运行器版本与已批准镜像不匹配",
            )
        if target_version != row.candidate_version or target_digest != row.candidate_image_digest:
            row.candidate_version = target_version
            row.candidate_image_digest = target_digest
            row.candidate_status = "pending_verification"
            row.version = int(row.version) + 1
            row.updated_by_user_id = actor.user.user_id
            row.updated_at = ts

        npm_package = row.npm_package
        protocol_family: RunnerProtocolFamily = row.protocol_family  # type: ignore[assignment]
        started_version = int(row.version)
        session.commit()

    verify_res = verifier.verify_runner(
        agent_id=cleaned_id,
        npm_package=npm_package,
        pinned_version=target_version,
        protocol_family=protocol_family,
        image_digest=target_digest,
    )
    measured_at = _utc_now(now)
    clean_diag = scrub_secrets_from_text(verify_res.diagnostic)
    capabilities_ok = _complete_capabilities(verify_res.protocol_capabilities)
    if verify_res.ok and not capabilities_ok:
        clean_diag = "未通过流式对话、MCP 调用和取消能力验证"

    try:
        with session_factory() as session:
            row = session.get(AgentRunner, cleaned_id, with_for_update=True)
            assert row is not None
            if int(row.version) != started_version:
                _record_audit(
                    session,
                    action="agent_runner_verify_stale_ignored",
                    outcome="success",
                    request_id=request_id,
                    now=measured_at,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code=f"agent={cleaned_id};started_v={started_version};cur_v={row.version}",
                )
                session.commit()
                return AgentRunnerVerifyData(
                    runner=_serialize_runner(row, settings),
                    verification_status=verify_res.status,
                    startup_ok=verify_res.startup_ok,
                    handshake_ok=verify_res.handshake_ok,
                    stale_ignored=True,
                    diagnostic=clean_diag,
                )

            if (
                capabilities_ok
                and verify_res.ok is True
                and verify_res.status == "ready"
                and verify_res.startup_ok is True
                and verify_res.handshake_ok is True
            ):
                if (
                    row.active_version
                    and row.active_image_digest
                    and (
                        row.active_version != target_version
                        or row.active_image_digest != target_digest
                    )
                ):
                    row.rollback_version = row.active_version
                    row.rollback_image_digest = row.active_image_digest

                row.active_version = target_version
                row.active_image_digest = target_digest
                row.pinned_version = target_version
                row.candidate_version = target_version
                row.candidate_image_digest = target_digest
                row.candidate_status = "ready"
                row.handshake_verified = True
                row.readiness_status = "ready"
                row.protocol_capabilities_json = json.dumps(
                    verify_res.protocol_capabilities,
                    ensure_ascii=False,
                )
                row.last_verified_at = measured_at
                row.last_latency_ms = verify_res.latency_ms
                row.last_diagnostic = clean_diag
                row.version = int(row.version) + 1
                row.updated_by_user_id = actor.user.user_id
                row.updated_at = measured_at

                _record_audit(
                    session,
                    action="agent_runner_verified",
                    outcome="success",
                    request_id=request_id,
                    now=measured_at,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code=f"agent={cleaned_id};version={target_version}",
                )
                session.commit()
                return AgentRunnerVerifyData(
                    runner=_serialize_runner(row, settings),
                    verification_status="ready",
                    startup_ok=True,
                    handshake_ok=True,
                    stale_ignored=False,
                    diagnostic=clean_diag,
                )

            # Failed or timed-out candidate check: keep active version intact if present.
            fail_status: RunnerReadinessStatus = (
                "unknown" if verify_res.status == "unknown" else "failed"
            )
            row.candidate_version = target_version
            row.candidate_image_digest = target_digest
            row.candidate_status = fail_status
            if not (row.active_version and row.active_image_digest):
                row.readiness_status = fail_status
                row.handshake_verified = False
            row.last_verified_at = measured_at
            row.last_latency_ms = verify_res.latency_ms
            row.last_diagnostic = clean_diag or f"Runner verification {fail_status}"
            row.version = int(row.version) + 1
            row.updated_by_user_id = actor.user.user_id
            row.updated_at = measured_at

            _record_audit(
                session,
                action="agent_runner_verify_failed",
                outcome="failed",
                request_id=request_id,
                now=measured_at,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"agent={cleaned_id};status={fail_status}",
            )
            session.commit()
            return AgentRunnerVerifyData(
                runner=_serialize_runner(row, settings),
                verification_status=fail_status,
                startup_ok=verify_res.startup_ok,
                handshake_ok=verify_res.handshake_ok,
                stale_ignored=False,
                diagnostic=row.last_diagnostic,
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while recording runner verification",
        ) from exc


def list_model_capabilities(
    engine: Engine,
    settings: Settings,
    *,
    actor: SessionData,
    now: datetime | None = None,
) -> ModelCapabilitiesListData:
    """List measured LiteLLM model capability snapshots with explicit staleness metadata."""
    require_permission(actor, "admin:platform")
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            cfg = _ensure_platform_model_config(session, settings, ts=ts)
            rows = session.scalars(
                select(ModelCapabilitySnapshot).order_by(ModelCapabilitySnapshot.model_id.asc())
            ).all()
            session.commit()
            items = [
                _serialize_capability(
                    r,
                    current_gateway_base_url=cfg.base_url,
                    current_config_version=int(cfg.version),
                    stale_seconds=settings.model_capability_stale_seconds,
                    now=ts,
                )
                for r in rows
            ]
            return ModelCapabilitiesListData(
                items=items,
                platform_config_version=int(cfg.version),
                platform_gateway_base_url=cfg.base_url,
                stale_threshold_seconds=settings.model_capability_stale_seconds,
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while listing model capabilities",
        ) from exc


def probe_model_capability(
    engine: Engine,
    settings: Settings,
    prober: ModelCapabilityProber,
    model_id: str,
    payload: ProbeModelCapabilityInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ModelCapabilityProbeResultData:
    """Probe model vision & thinking support using admin's personal LiteLLM SK only."""
    require_permission(actor, "admin:platform")
    cleaned_model = _validate_model_id(model_id)
    if not payload.explicit_authorized:
        raise AppError(
            status_code=422,
            code="PROBE_AUTHORIZATION_REQUIRED",
            message="Administrator must explicitly authorize model capability probing",
        )

    started_at = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        cfg = _ensure_platform_model_config(session, settings, ts=started_at)
        if (
            payload.expected_config_version is not None
            and int(cfg.version) != payload.expected_config_version
        ):
            raise AppError(
                status_code=409,
                code="CONFIG_VERSION_CONFLICT",
                message=(
                    f"Platform config version conflict: expected "
                    f"{payload.expected_config_version}, current {cfg.version}"
                ),
            )
        started_config_version = int(cfg.version)
        started_gateway = _validate_approved_gateway(
            payload.gateway_base_url or cfg.base_url,
            settings,
        )
        session.commit()

    # S13 + S03 boundary: probe strictly uses the calling admin's personal LiteLLM SK.
    personal_cred = resolve_credential_secret(
        engine,
        settings,
        owner_type="user",
        owner_id=actor.user.user_id,
        purpose=PURPOSE_USER_LITELLM_SK,
    )

    probe_res = prober.probe_model(
        base_url=started_gateway,
        api_key=personal_cred.secret,
        model_id=cleaned_model,
    )
    measured_at = _utc_now(now)
    scrubbed_diag = scrub_secrets_from_text(probe_res.diagnostic, personal_cred.secret)

    try:
        with session_factory() as session:
            cur_cfg = _ensure_platform_model_config(session, settings, ts=measured_at)
            existing = session.scalar(
                select(ModelCapabilitySnapshot).where(
                    ModelCapabilitySnapshot.model_id == cleaned_model,
                    ModelCapabilitySnapshot.gateway_base_url == started_gateway,
                )
            )
            config_changed = int(cur_cfg.version) != started_config_version or (
                _validate_approved_gateway(cur_cfg.base_url, settings) != started_gateway
                and payload.gateway_base_url is None
            )
            newer_snapshot_exists = existing is not None and (
                int(existing.gateway_config_version) > started_config_version
                or _as_utc(existing.probed_at) > started_at
            )
            if config_changed or newer_snapshot_exists:
                _record_audit(
                    session,
                    action="model_capability_probe_stale_ignored",
                    outcome="success",
                    request_id=request_id,
                    now=measured_at,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code=(
                        f"model={cleaned_model};started_cfg_v={started_config_version};"
                        f"cur_cfg_v={cur_cfg.version}"
                    ),
                )
                session.commit()
                snap_view = (
                    _serialize_capability(
                        existing,
                        current_gateway_base_url=cur_cfg.base_url,
                        current_config_version=int(cur_cfg.version),
                        stale_seconds=settings.model_capability_stale_seconds,
                        now=measured_at,
                    )
                    if existing is not None
                    else None
                )
                return ModelCapabilityProbeResultData(
                    snapshot=snap_view,
                    measured_at_utc=_format_utc(measured_at),
                    probe_status=probe_res.probe_status,
                    vision_status=probe_res.vision_status,
                    thinking_status=probe_res.thinking_status,
                    thinking_levels=list(probe_res.thinking_levels),
                    stale_ignored=True,
                    persisted=False,
                    diagnostic=scrubbed_diag,
                )

            if existing is None:
                existing = ModelCapabilitySnapshot(
                    snapshot_id=f"mcap_{uuid4().hex[:14]}",
                    model_id=cleaned_model,
                    gateway_base_url=started_gateway,
                    gateway_config_version=started_config_version,
                    vision_status=probe_res.vision_status,
                    thinking_status=probe_res.thinking_status,
                    thinking_levels_json=json.dumps(
                        list(probe_res.thinking_levels), ensure_ascii=False
                    ),
                    probe_status=probe_res.probe_status,
                    latency_ms=probe_res.latency_ms,
                    probed_at=measured_at,
                    diagnostic=scrubbed_diag,
                    probed_by_user_id=actor.user.user_id,
                    created_at=measured_at,
                    updated_at=measured_at,
                )
                session.add(existing)
            else:
                existing.gateway_config_version = started_config_version
                existing.vision_status = probe_res.vision_status
                existing.thinking_status = probe_res.thinking_status
                existing.thinking_levels_json = json.dumps(
                    list(probe_res.thinking_levels), ensure_ascii=False
                )
                existing.probe_status = probe_res.probe_status
                existing.latency_ms = probe_res.latency_ms
                existing.probed_at = measured_at
                existing.diagnostic = scrubbed_diag
                existing.probed_by_user_id = actor.user.user_id
                existing.updated_at = measured_at

            _record_audit(
                session,
                action="model_capability_probed",
                outcome="success" if probe_res.probe_status == "ok" else "degraded",
                request_id=request_id,
                now=measured_at,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=(
                    f"model={cleaned_model};probe={probe_res.probe_status};"
                    f"vision={probe_res.vision_status};thinking={probe_res.thinking_status}"
                ),
            )
            session.commit()
            snap_item = _serialize_capability(
                existing,
                current_gateway_base_url=cur_cfg.base_url,
                current_config_version=int(cur_cfg.version),
                stale_seconds=settings.model_capability_stale_seconds,
                now=measured_at,
            )
            return ModelCapabilityProbeResultData(
                snapshot=snap_item,
                measured_at_utc=_format_utc(measured_at),
                probe_status=probe_res.probe_status,
                vision_status=probe_res.vision_status,
                thinking_status=probe_res.thinking_status,
                thinking_levels=list(probe_res.thinking_levels),
                stale_ignored=False,
                persisted=True,
                diagnostic=scrubbed_diag,
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while saving model capability probe",
        ) from exc


def list_ready_runners_and_capabilities(
    engine: Engine,
    settings: Settings,
    *,
    now: datetime | None = None,
) -> tuple[list[AgentRunnerItem], list[ModelCapabilityItem]]:
    """Internal read-only helper returning verified runners & fresh capabilities for S03/S10."""
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        runners = _ensure_builtin_agent_runners(session, ts=ts)
        cfg = _ensure_platform_model_config(session, settings, ts=ts)
        caps = session.scalars(
            select(ModelCapabilitySnapshot).order_by(ModelCapabilitySnapshot.model_id.asc())
        ).all()
        session.commit()
        ready_runners = [
            _serialize_runner(r, settings)
            for r in runners
            if _is_runner_selectable(r) and allowed(settings, r.agent_id, active_build(r))
        ]
        cap_items = [
            _serialize_capability(
                c,
                current_gateway_base_url=cfg.base_url,
                current_config_version=int(cfg.version),
                stale_seconds=settings.model_capability_stale_seconds,
                now=ts,
            )
            for c in caps
        ]
        return ready_runners, cap_items
