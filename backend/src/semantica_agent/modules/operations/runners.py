"""Agent runner registry, startup/handshake verification, and LiteLLM capability probes."""

from __future__ import annotations

import json
import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import Engine, select, true

from semantica_agent.config import Settings
from semantica_agent.core.envelope import project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import (
    begin_sqlite_write,
    database_session,
    insert_if_absent,
)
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
    _utc_now,
)
from semantica_agent.modules.operations.models import (
    AgentRunner,
    ModelCapabilitySnapshot,
    PlatformModelConfig,
)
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
    _audit_admin,
    _ensure_platform_model_config,
    _read_platform_rows,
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


def _validate(value: str, pattern, message: str, *, limit=None) -> str:
    cleaned = value.strip()
    if (limit is not None and len(cleaned) > limit) or not pattern.fullmatch(cleaned):
        raise AppError.invalid("VALIDATION_ERROR", message)
    return cleaned


def _validate_agent_id(value: str) -> str:
    return _validate(value, AGENT_ID_RE, "agent_id must match ^[a-z0-9][a-z0-9_-]{0,63}$")


def _validate_npm_package(value: str) -> str:
    return _validate(
        value,
        NPM_PACKAGE_RE,
        "npm_package must be a valid scoped or unscoped npm package name",
        limit=256,
    )


def _validate_semver(value: str) -> str:
    return _validate(
        value, SEMVER_RE, "pinned_version must be a pinned SemVer string (e.g. 0.52.3)", limit=64
    )


def _candidate_digest(value: str | None) -> str | None:
    if not value:
        return None
    return _validate(value, IMAGE_DIGEST_RE, "image_digest must match sha256:<64 hex characters>")


def _validate_model_id(value: str) -> str:
    return _validate(
        value, MODEL_ID_RE, "model_id contains invalid characters or exceeds 160 characters"
    )


def _normalize_default_models(models: list[str]) -> list[str]:
    if len(models) > 64:
        raise AppError.invalid(
            "VALIDATION_ERROR", "default_models cannot contain more than 64 entries"
        )
    return list(dict.fromkeys(map(_validate_model_id, models)))


def _optional_text(value: object) -> object:
    return (value.strip() or None) if isinstance(value, str) else value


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

    _normalize = field_validator(
        "agent_id",
        "display_name",
        "npm_package",
        "pinned_version",
        "candidate_image_digest",
        mode="before",
    )(strip_text)


class UpdateAgentRunnerInput(BaseModel):
    """Payload for PATCH /api/v1/admin/agent-runners/{agent_id} (free commands forbidden)."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int = Field(ge=1)
    display_name: str | None = Field(default=None, min_length=1, max_length=128)
    pinned_version: str | None = Field(default=None, max_length=64)
    candidate_image_digest: str | None = Field(default=None, max_length=128)
    default_models: list[str] | None = None
    enabled: bool | None = None

    _normalize = field_validator(
        "display_name", "pinned_version", "candidate_image_digest", mode="before"
    )(_optional_text)


class VerifyAgentRunnerInput(BaseModel):
    """Payload for POST /api/v1/admin/agent-runners/{agent_id}/verify."""

    model_config = ConfigDict(extra="forbid")

    expected_version: int | None = Field(default=None, ge=1)
    candidate_version: str | None = Field(default=None, max_length=64)
    candidate_image_digest: str | None = Field(default=None, max_length=128)

    _normalize = field_validator("candidate_version", "candidate_image_digest", mode="before")(
        _optional_text
    )


class ProbeModelCapabilityInput(BaseModel):
    """Payload for POST /api/v1/admin/litellm/models/{model_id}/probe."""

    model_config = ConfigDict(extra="forbid")

    explicit_authorized: bool = True
    gateway_base_url: str | None = Field(default=None, max_length=512)
    expected_config_version: int | None = Field(default=None, ge=1)

    _normalize = field_validator("gateway_base_url", mode="before")(_optional_text)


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


def _ensure_builtin_agent_runners(session, *, ts: datetime, include=()) -> list[AgentRunner]:
    """Always seed builtins. Only the admin list needs the entire custom registry."""
    builtin_order = {seed.agent_id: idx for idx, seed in enumerate(_BUILTIN_RUNNERS)}
    query = select(AgentRunner)
    # Very large deployments can exceed the bind limit of an IN query. Filter in memory then.
    if include is not None and len(include) < 16_384:
        ids = builtin_order.keys() | set(include)
        if session.get_bind().dialect.name == "postgresql":
            ids = {key for key in ids if "\x00" not in key}
        query = query.where(AgentRunner.agent_id.in_(ids))
    rows = session.scalars(query).all()
    existing = {row.agent_id for row in rows}
    missing = [
        dict(
            agent_id=seed.agent_id,
            display_name=seed.display_name,
            npm_package=seed.npm_package,
            protocol_family=seed.protocol_family,
            builtin=True,
            enabled=seed.enabled,
            default_models_json=json.dumps(list(seed.default_models), ensure_ascii=False),
            pinned_version=seed.pinned_version,
            candidate_version=seed.pinned_version,
            created_at=ts,
            updated_at=ts,
        )
        for seed in _BUILTIN_RUNNERS
        if seed.agent_id not in existing
    ]
    if missing:
        insert_if_absent(session, AgentRunner, "agent_id", missing)
        rows = session.scalars(query.execution_options(populate_existing=True)).all()
    return sorted(
        rows,
        key=lambda r: (not r.builtin, builtin_order.get(r.agent_id, 999), r.agent_id),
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


def _catalog(settings: Settings, agent_id: str | None = None):
    """Group the current deployment's images once, retaining per-agent resolution order."""
    catalog = {}
    if settings.chat_sandbox:
        for image in settings.chat_sandbox.images():
            if agent_id is None or image.agent_id == agent_id:
                catalog.setdefault(image.agent_id, []).append(image.build())
    return catalog


def _runner_items(rows, catalog, *, ready_only=False):
    items = []
    for row in rows:
        selectable = _is_runner_selectable(row) and active_build(row) in catalog.get(
            row.agent_id, ()
        )
        if selectable or not ready_only:
            items.append(_runner_item(row, selectable))
    return items


def _serialize_runner(row: AgentRunner, settings: Settings) -> AgentRunnerItem:
    selectable = _is_runner_selectable(row) and allowed(settings, row.agent_id, active_build(row))
    return _runner_item(row, selectable)


def _runner_item(row: AgentRunner, selectable: bool) -> AgentRunnerItem:
    return project_row(
        AgentRunnerItem,
        row,
        default_models=_safe_json_str_list(row.default_models_json),
        protocol_capabilities=_safe_json_dict(row.protocol_capabilities_json),
        selectable=selectable,
        last_verified_at_utc=(
            _format_utc(row.last_verified_at) if row.last_verified_at is not None else None
        ),
        updated_at_utc=_format_utc(row.updated_at),
    )


def _serialize_capability(
    row: ModelCapabilitySnapshot,
    cfg: PlatformModelConfig,
    settings: Settings,
    now: datetime,
) -> ModelCapabilityItem:
    stale_reason = None
    if row.gateway_base_url != cfg.base_url:
        stale_reason = "gateway_changed"
    elif row.gateway_config_version != cfg.version:
        stale_reason = "config_version_changed"
    elif (now - _as_utc(row.probed_at)).total_seconds() > settings.model_capability_stale_seconds:
        stale_reason = "ttl_expired"
    vision_supported = {"supported": True, "unsupported": False}.get(row.vision_status)
    levels = [
        lvl
        for lvl in _safe_json_str_list(row.thinking_levels_json)
        if lvl in {"off", "low", "medium", "high"}
    ]
    return project_row(
        ModelCapabilityItem,
        row,
        vision_supported=vision_supported,
        thinking_levels=levels,
        snapshot_stale=stale_reason is not None,
        stale_reason=stale_reason,
        probed_at_utc=_format_utc(row.probed_at),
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
    with database_session(
        engine, "Database dependency unavailable while listing agent runners"
    ) as session:
        rows = _ensure_builtin_agent_runners(session, ts=ts, include=None)
        cfg = _ensure_platform_model_config(session, settings, ts=ts)
        session.commit()
        items = _runner_items(rows, _catalog(settings))
        return AgentRunnersListData(
            items=items,
            selectable_count=sum(1 for item in items if item.selectable),
            platform_config_version=int(cfg.version),
        )


def create_agent_runner(
    engine: Engine,
    settings: Settings,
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
    candidate_digest = _candidate_digest(payload.candidate_image_digest)

    ts = _utc_now(now)
    with database_session(
        engine, "Database dependency unavailable while registering agent runner"
    ) as session:
        _ensure_builtin_agent_runners(session, ts=ts)
        values = dict(
            agent_id=agent_id,
            display_name=payload.display_name.strip(),
            npm_package=npm_package,
            protocol_family=payload.protocol_family,
            builtin=False,
            enabled=payload.enabled,
            default_models_json=json.dumps(models, ensure_ascii=False),
            pinned_version=pinned_version,
            candidate_version=pinned_version,
            candidate_image_digest=candidate_digest,
            candidate_status="pending_verification" if candidate_digest else "unverified",
            updated_by_user_id=actor.user.user_id,
            created_at=ts,
            updated_at=ts,
        )
        if not insert_if_absent(session, AgentRunner, "agent_id", values):
            raise AppError.conflict(
                "AGENT_RUNNER_ALREADY_EXISTS", f"Agent runner '{agent_id}' already exists"
            )
        row = session.get(AgentRunner, agent_id)
        _audit_admin(
            session,
            actor,
            request_id,
            ts,
            action="agent_runner_registered",
            target_id=agent_id,
            reason_code=f"agent={agent_id};version={pinned_version}",
        )
        session.commit()
        return _serialize_runner(row, settings)


def _locked_runner(session, agent_id, expected_version, ts):
    begin_sqlite_write(session)
    _ensure_builtin_agent_runners(session, ts=ts)
    row = session.get(AgentRunner, agent_id, populate_existing=True, with_for_update=True)
    if row is None:
        raise AppError.not_found("AGENT_RUNNER_NOT_FOUND", f"Agent runner '{agent_id}' not found")
    if expected_version is not None and row.version != expected_version:
        raise AppError.conflict(
            "CONFIG_VERSION_CONFLICT",
            f"Agent runner '{agent_id}' version conflict: expected "
            f"{expected_version}, current {row.version}",
        )
    return row


def update_agent_runner(
    engine: Engine,
    settings: Settings,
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
    new_digest = _candidate_digest(payload.candidate_image_digest)
    new_models = (
        _normalize_default_models(payload.default_models)
        if payload.default_models is not None
        else None
    )

    ts = _utc_now(now)
    with database_session(
        engine, "Database dependency unavailable while updating agent runner"
    ) as session:
        row = _locked_runner(session, cleaned_id, payload.expected_version, ts)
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

        _audit_admin(
            session,
            actor,
            request_id,
            ts,
            action="agent_runner_updated",
            target_id=cleaned_id,
            reason_code=f"agent={cleaned_id};version={row.version};enabled={row.enabled}",
        )
        session.commit()
        return _serialize_runner(row, settings)


def verify_agent_runner(
    engine: Engine,
    settings: Settings,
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
    req_digest = _candidate_digest(payload.candidate_image_digest)

    ts = _utc_now(now)
    with database_session(engine) as session:
        row = _locked_runner(session, cleaned_id, payload.expected_version, ts)
        target_version = req_version or row.candidate_version or row.pinned_version
        target_digest = req_digest or row.candidate_image_digest or row.active_image_digest
        if not target_digest:
            raise AppError.invalid(
                "VALIDATION_ERROR",
                "candidate_image_digest (sha256:...) is required to verify startup and handshake",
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
            raise AppError.invalid("RUNNER_IMAGE_UNAPPROVED", "运行器版本与已批准镜像不匹配")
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

    with database_session(
        engine, "Database dependency unavailable while recording runner verification"
    ) as session:
        begin_sqlite_write(session)
        row = session.get(AgentRunner, cleaned_id, with_for_update=True)
        assert row is not None
        stale = row.version != started_version
        status = verify_res.status
        outcome = "success"
        if stale:
            action = "agent_runner_verify_stale_ignored"
            reason = f"agent={cleaned_id};started_v={started_version};cur_v={row.version}"
        else:
            active = (row.active_version, row.active_image_digest)
            candidate = (target_version, target_digest)
            if (
                capabilities_ok
                and verify_res.ok is True
                and status == "ready"
                and verify_res.startup_ok is True
                and verify_res.handshake_ok is True
            ):
                if all(active) and active != candidate:
                    row.rollback_version, row.rollback_image_digest = active
                row.active_version, row.active_image_digest = candidate
                row.pinned_version = target_version
                row.handshake_verified = True
                row.readiness_status = "ready"
                row.protocol_capabilities_json = json.dumps(
                    verify_res.protocol_capabilities,
                    ensure_ascii=False,
                )
                action = "agent_runner_verified"
                reason = f"agent={cleaned_id};version={target_version}"
            else:
                # A failed candidate never changes an existing verified build.
                status = "unknown" if status == "unknown" else "failed"
                if not all(active):
                    row.readiness_status = status
                    row.handshake_verified = False
                clean_diag = clean_diag or f"Runner verification {status}"
                action = "agent_runner_verify_failed"
                reason = f"agent={cleaned_id};status={status}"
                outcome = "failed"
            row.candidate_version, row.candidate_image_digest = candidate
            row.candidate_status = status
            row.last_verified_at = row.updated_at = measured_at
            row.last_latency_ms = verify_res.latency_ms
            row.last_diagnostic = clean_diag
            row.version += 1
            row.updated_by_user_id = actor.user.user_id
        _audit_admin(
            session,
            actor,
            request_id,
            measured_at,
            action=action,
            target_id=cleaned_id,
            reason_code=reason,
            outcome=outcome,
        )
        session.commit()
        return AgentRunnerVerifyData(
            runner=_serialize_runner(row, settings),
            verification_status=status,
            startup_ok=verify_res.startup_ok,
            handshake_ok=verify_res.handshake_ok,
            stale_ignored=stale,
            diagnostic=clean_diag,
        )


def _capabilities(session, settings, ts, model_id: str | None = None):
    # One statement observes both the singleton gateway version and its snapshots.
    # Keep the singleton even before the first probe, and include stale gateways.
    # Unrecognized model IDs still use the complete view, as before selection filtering.
    match = (
        ModelCapabilitySnapshot.model_id == model_id
        if model_id and MODEL_ID_RE.fullmatch(model_id)
        else true()
    )
    query = (
        select(PlatformModelConfig, ModelCapabilitySnapshot)
        .outerjoin(ModelCapabilitySnapshot, match)
        .order_by(ModelCapabilitySnapshot.model_id)
    )
    rows = _read_platform_rows(session, settings, ts, query)
    cfg = rows[0][0]
    return cfg, [_serialize_capability(row, cfg, settings, ts) for _, row in rows if row]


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
    with database_session(
        engine, "Database dependency unavailable while listing model capabilities"
    ) as session:
        cfg, items = _capabilities(session, settings, ts)
        session.commit()
        return ModelCapabilitiesListData(
            items=items,
            platform_config_version=int(cfg.version),
            platform_gateway_base_url=cfg.base_url,
            stale_threshold_seconds=settings.model_capability_stale_seconds,
        )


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
        raise AppError.invalid(
            "PROBE_AUTHORIZATION_REQUIRED",
            "Administrator must explicitly authorize model capability probing",
        )

    started_at = _utc_now(now)
    with database_session(engine) as session:
        cfg = _ensure_platform_model_config(session, settings, ts=started_at)
        if (
            payload.expected_config_version is not None
            and int(cfg.version) != payload.expected_config_version
        ):
            raise AppError.conflict(
                "CONFIG_VERSION_CONFLICT",
                f"Platform config version conflict: expected "
                f"{payload.expected_config_version}, current {cfg.version}",
            )
        started_config_version = int(cfg.version)
        started_gateway = _validate_approved_gateway(
            payload.gateway_base_url or cfg.base_url,
            settings,
        )
        scope = dict(model_id=cleaned_model, gateway_base_url=started_gateway)
        observed = session.scalar(select(ModelCapabilitySnapshot.updated_at).filter_by(**scope))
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

    with database_session(
        engine, "Database dependency unavailable while saving model capability probe"
    ) as session:
        # Lock only after the network call. Serialize even the first probe of a new model,
        # which has no snapshot row to lock yet.
        cur_cfg = _ensure_platform_model_config(session, settings, ts=measured_at, lock=True)
        existing = session.scalar(select(ModelCapabilitySnapshot).filter_by(**scope))
        config_changed = int(cur_cfg.version) != started_config_version or (
            _validate_approved_gateway(cur_cfg.base_url, settings) != started_gateway
            and payload.gateway_base_url is None
        )
        newer_snapshot_exists = existing is not None and (
            int(existing.gateway_config_version) > started_config_version
            or _as_utc(existing.probed_at) > started_at
        )
        changed = (existing.updated_at if existing else None) != observed
        stale = config_changed or newer_snapshot_exists or changed
        if stale:
            action = "model_capability_probe_stale_ignored"
            reason = (
                f"model={cleaned_model};started_cfg_v={started_config_version};"
                f"cur_cfg_v={cur_cfg.version}"
            )
        else:
            if existing is None:
                existing = ModelCapabilitySnapshot(
                    snapshot_id=f"mcap_{uuid4().hex[:14]}",
                    **scope,
                    created_at=measured_at,
                )
                session.add(existing)
            existing.gateway_config_version = started_config_version
            existing.vision_status = probe_res.vision_status
            existing.thinking_status = probe_res.thinking_status
            existing.thinking_levels_json = json.dumps(
                list(probe_res.thinking_levels), ensure_ascii=False
            )
            existing.probe_status = probe_res.probe_status
            existing.latency_ms = probe_res.latency_ms
            # Keep the public measurement time exact. The internal revision must advance
            # even when multiple probes finish on the same clock tick.
            existing.probed_at = measured_at
            existing.updated_at = (
                max(measured_at, _as_utc(observed) + timedelta(microseconds=1))
                if observed is not None
                else measured_at
            )
            existing.diagnostic = scrubbed_diag
            existing.probed_by_user_id = actor.user.user_id
            action = "model_capability_probed"
            reason = (
                f"model={cleaned_model};probe={probe_res.probe_status};"
                f"vision={probe_res.vision_status};thinking={probe_res.thinking_status}"
            )
        _audit_admin(
            session,
            actor,
            request_id,
            measured_at,
            action=action,
            reason_code=reason,
            outcome="success" if stale or probe_res.probe_status == "ok" else "degraded",
        )
        session.commit()
        return ModelCapabilityProbeResultData(
            snapshot=_serialize_capability(existing, cur_cfg, settings, measured_at)
            if existing is not None
            else None,
            measured_at_utc=_format_utc(measured_at),
            probe_status=probe_res.probe_status,
            vision_status=probe_res.vision_status,
            thinking_status=probe_res.thinking_status,
            thinking_levels=list(probe_res.thinking_levels),
            stale_ignored=stale,
            persisted=not stale,
            diagnostic=scrubbed_diag,
        )


def list_ready_runners_and_capabilities(
    engine: Engine,
    settings: Settings,
    *,
    now: datetime | None = None,
    selection=None,
    registry_session=None,
) -> tuple[list[AgentRunnerItem], list[ModelCapabilityItem]]:
    """Read selectable runners and capability snapshots for the full pool or a requested pair."""
    ts = _utc_now(now)
    # First use may insert defaults. A caller already holding the writer must own that commit.
    with (
        nullcontext(registry_session)
        if registry_session is not None
        else database_session(engine) as session
    ):
        catalog = _catalog(settings, selection.agent_runner if selection is not None else None)
        runners = _ensure_builtin_agent_runners(session, ts=ts, include=catalog)
        _, cap_items = _capabilities(
            session, settings, ts, selection.model_id if selection is not None else None
        )
        if registry_session is None:
            session.commit()
        return _runner_items(runners, catalog, ready_only=True), cap_items
