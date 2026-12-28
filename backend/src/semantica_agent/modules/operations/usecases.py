"""Platform admin password, backend Platform SK, and independent infra service use cases."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime
from ipaddress import ip_address
from time import monotonic
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import load_only

from semantica_agent.config import Settings
from semantica_agent.core.envelope import project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import (
    begin_sqlite_write,
    create_session_factory,
    database_session,
    insert_if_absent,
)
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PLATFORM_LLM_SK,
    _parse_metadata,
    _upsert_credential_row,
    _validate_approved_gateway,
    binding_for_update,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import (
    hash_password,
    validate_admin_password_strength,
    verify_password,
)
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _as_utc,
    _format_utc,
    _record_audit,
    _utc_now,
    record_actor_audit,
)
from semantica_agent.modules.operations.healthcheck import (
    InfraHealthChecker,
    InfraHealthStatus,
    InfraProbeResult,
    scrub_secret_from_text,
)
from semantica_agent.modules.operations.model_policy import (
    VerificationPolicyData,
    build_verification_policy,
    lock_platform_config,
    slot_error,
)
from semantica_agent.modules.operations.models import InfraService, PlatformModelConfig
from semantica_agent.modules.projects.pg_scope import preflight

from .search import SearchBackend, embedding_error, search_backends

PURPOSE_PLATFORM_INFRA_SECRET = "platform_infra_secret"
SecretAction = Literal["keep", "replace", "clear"]


@dataclass(frozen=True, slots=True)
class _InfraServiceSpec:
    service_id: str
    display_name: str
    component: str
    allowed_schemes: tuple[str, ...]
    default_params: dict[str, Any]


_INFRA_SPECS: tuple[_InfraServiceSpec, ...] = (
    _InfraServiceSpec(
        service_id="embedding",
        display_name="Embedding 向量化服务",
        component="TEI (Text Embeddings Inference)",
        allowed_schemes=("http", "https"),
        default_params={"model": "BAAI/bge-m3", "dim": 1024, "batch_size": 64},
    ),
    _InfraServiceSpec(
        service_id="rerank",
        display_name="Rerank 语义重排服务",
        component="TEI Reranker",
        allowed_schemes=("http", "https"),
        default_params={"model": "BAAI/bge-reranker-v2-m3", "top_n": 10},
    ),
    _InfraServiceSpec(
        service_id="langfuse",
        display_name="Langfuse v3 全链路观测",
        component="Langfuse Self-Hosted",
        allowed_schemes=("http", "https"),
        default_params={"project": "semantica", "whitelist_trace": True},
    ),
)
_INFRA_SPEC_MAP = {spec.service_id: spec for spec in _INFRA_SPECS}


def _safe_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


class ChangeAdminPasswordInput(BaseModel):
    """Payload for PUT /api/v1/admin/password."""

    old_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=12, max_length=256)


class ChangeAdminPasswordData(BaseModel):
    """Response payload confirming admin password change and old session revocation."""

    changed: bool = True
    user_id: str
    username: str
    revoked_sessions_count: int
    requires_relogin: bool = True
    updated_at_utc: str


class UpdatePlatformSkConfigInput(BaseModel):
    """Payload for PUT /api/v1/admin/platform-sk."""

    base_url: str | None = Field(default=None, max_length=512)
    api_key: str | None = Field(default=None, max_length=512)
    secret_action: SecretAction = "keep"
    default_distill_model: str = Field(default="", max_length=128)
    default_verify_model: str = Field(default="", max_length=128)
    secondary_verify_model: str = Field(default="", max_length=128)
    expected_version: int | None = Field(default=None, ge=1)

    _normalize = field_validator(
        "base_url",
        "api_key",
        "default_distill_model",
        "default_verify_model",
        "secondary_verify_model",
        mode="before",
    )(strip_text)


class PlatformModelBudgetData(BaseModel):
    """Deployment-provided background model limits, independent of editable SK settings."""

    model: str
    source: Literal["deployment"]
    count_method: Literal["utf8_bytes"]
    window: int
    output: int
    output_reserve: int
    margin: int
    target_input: int
    input_limit: int
    audit_output: int | None = None
    audit_output_reserve: int | None = None
    audit_response_bytes: int | None = None
    audit_target_input: int | None = None
    audit_input_limit: int | None = None
    version: str


class PlatformSkConfigData(BaseModel):
    """Masked Platform SK & model config view (never returns plaintext secret)."""

    bound: bool
    masked_key: str | None = None
    key_version: str | None = None
    base_url: str
    approved_base_urls: list[str] = Field(default_factory=list)
    default_distill_model: str
    default_verify_model: str
    secondary_verify_model: str
    verification_policy: VerificationPolicyData
    model_budgets: list[PlatformModelBudgetData]
    version: int
    updated_at_utc: str


class UpdateInfraServiceInput(BaseModel):
    """Payload for PUT /api/v1/admin/infra/services/{service_id}."""

    endpoint: str = Field(default="", max_length=512)
    params: dict[str, Any] = Field(default_factory=dict)
    secret_action: SecretAction = "keep"
    access_secret: str | None = Field(default=None, max_length=512)
    expected_version: int = Field(ge=1)

    _normalize = field_validator("endpoint", "access_secret", mode="before")(strip_text)


class InfraServiceItem(BaseModel):
    """Serialized independent infra service config & real probe state."""

    service_id: str
    display_name: str
    component: str
    endpoint: str
    params: dict[str, Any] = Field(default_factory=dict)
    secret_bound: bool
    secret_masked: str | None = None
    key_version: str | None = None
    version: int
    requires_rebuild: bool
    health_status: InfraHealthStatus
    snapshot_stale: bool
    last_latency_ms: int | None = None
    last_checked_at_utc: str | None = None
    last_error: str | None = None
    last_probe_resource: str | None = None
    last_probe_cleaned: bool
    updated_at_utc: str


class InfraServicesListData(BaseModel):
    """Response payload for GET /api/v1/admin/infra/services."""

    items: list[InfraServiceItem] = Field(default_factory=list)
    stale_threshold_seconds: int
    search_backends: list[SearchBackend] = Field(default_factory=list)


def _audit_admin(session, actor, request_id, now, *, outcome="success", **fields):
    record_actor_audit(session, actor, request_id=request_id, now=now, outcome=outcome, **fields)


def change_admin_password(
    engine: Engine,
    payload: ChangeAdminPasswordInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ChangeAdminPasswordData:
    """Verify current password, enforce strength, update hash, and revoke all old sessions."""
    require_permission(actor, "admin:platform")
    ts = _utc_now(now)
    with database_session(
        engine, "Database dependency unavailable while changing administrator password"
    ) as session:
        # Only one update can verify and consume the same previous password.
        begin_sqlite_write(session)
        user = session.get(IamUser, actor.user.user_id, with_for_update=True)
        if user is None:
            raise AppError.not_found("NOT_FOUND", "Admin user not found")
        if user.auth_method != "password":
            raise AppError.forbidden(
                "ADMIN_PASSWORD_NOT_APPLICABLE",
                "Password management applies only to local password accounts",
            )
        if not verify_password(payload.old_password, user.password_hash):
            _record_audit(
                session,
                action="admin_password_change_failed",
                outcome="denied",
                request_id=request_id,
                now=ts,
                actor_user_id=user.user_id,
                actor_username=user.username,
                session_id=actor.session_id,
                reason_code="invalid_old_password",
            )
            session.commit()
            raise AppError.unauthorized(
                "AUTH_INVALID_CREDENTIALS", "Current administrator password is incorrect"
            )
        if payload.new_password == payload.old_password:
            raise AppError.invalid(
                "VALIDATION_ERROR", "New password must differ from current password"
            )
        validate_admin_password_strength(payload.new_password)

        user.password_hash = hash_password(payload.new_password)
        user.updated_at = ts
        revoke_res = session.execute(
            update(AuthSession)
            .where(AuthSession.user_id == user.user_id, AuthSession.revoked_at.is_(None))
            .values(revoked_at=ts, revoke_reason="admin_password_changed")
        )
        revoked_count = int(revoke_res.rowcount or 0)
        _record_audit(
            session,
            action="admin_password_changed",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=user.user_id,
            actor_username=user.username,
            session_id=actor.session_id,
            reason_code=f"revoked_sessions={revoked_count}",
        )
        session.commit()
        return ChangeAdminPasswordData(
            user_id=user.user_id,
            username=user.username,
            revoked_sessions_count=revoked_count,
            requires_relogin=True,
            updated_at_utc=_format_utc(ts),
        )


def _ensure_platform_model_config(
    session,  # type: ignore[no-untyped-def]
    settings: Settings,
    *,
    ts: datetime,
    lock: bool = False,
) -> PlatformModelConfig:
    query = select(PlatformModelConfig).filter_by(config_id="default")
    if lock:
        begin_sqlite_write(session)
        query = query.with_for_update()
    row = session.scalar(query)
    if row is not None:
        return row
    defaults = dict(
        config_id="default",
        base_url=settings.default_litellm_base_url,
        created_at=ts,
        updated_at=ts,
    )
    insert_if_absent(session, PlatformModelConfig, "config_id", defaults)
    return session.scalars(query).one()


def _read_platform_rows(session, settings, ts, query):
    """Read the gateway version and its dependent rows from a single statement."""
    query = query.where(PlatformModelConfig.config_id == "default")
    rows = session.execute(query).all()
    if not rows:
        _ensure_platform_model_config(session, settings, ts=ts)
        rows = session.execute(query.execution_options(populate_existing=True)).all()
    return rows


def _platform_scope(owner_id, purpose):
    return (
        (Credential.owner_type == "platform")
        & (Credential.owner_id == owner_id)
        & (Credential.purpose == purpose)
    )


def _with_binding(model, owner_id, purpose):
    # The binding may be absent. Read only the display metadata alongside its config.
    return (
        select(model, Credential)
        .outerjoin(Credential, _platform_scope(owner_id, purpose))
        .options(
            load_only(Credential.masked_preview, Credential.key_version, Credential.metadata_json)
        )
    )


def _platform_credential(session, owner_id, purpose):
    return session.scalar(select(Credential).where(_platform_scope(owner_id, purpose)))


def _secret_action(action: SecretAction, value: str | None, message: str) -> SecretAction:
    if action == "keep" and value:
        action = "replace"
    if action == "replace" and not (value and value.strip()):
        raise AppError.invalid("VALIDATION_ERROR", message)
    return action


def _save_credential(
    session, settings, ts, *, owner_id, purpose, action, value, metadata
) -> Credential | None:
    if action == "replace":
        assert value is not None
        return _upsert_credential_row(
            session,
            settings=settings,
            owner_type="platform",
            owner_id=owner_id,
            purpose=purpose,
            plaintext=value,
            metadata=metadata,
            ts=ts,
        )
    cred = binding_for_update(session, "platform", owner_id, purpose)
    if cred is not None:
        if action == "clear":
            session.delete(cred)
            return None
        if purpose == PURPOSE_PLATFORM_LLM_SK:
            # Keep the ciphertext while updating the associated gateway.
            cred.metadata_json = json.dumps(metadata, ensure_ascii=False)
            cred.updated_at = ts
    return cred


def _serialize_platform_sk_config(
    cfg: PlatformModelConfig,
    cred: Credential | None,
    settings: Settings,
) -> PlatformSkConfigData:
    cred_meta = _parse_metadata(cred.metadata_json) if cred is not None else {}
    resolved_base_url = cfg.base_url or str(
        cred_meta.get("base_url") or settings.default_litellm_base_url
    )
    return project_row(
        PlatformSkConfigData,
        cfg,
        bound=cred is not None,
        masked_key=cred.masked_preview if cred is not None else None,
        key_version=cred.key_version if cred is not None else None,
        base_url=resolved_base_url,
        approved_base_urls=list(settings.parsed_approved_litellm_base_urls),
        verification_policy=build_verification_policy(
            cfg, cred_bound=cred is not None, settings=settings
        ),
        model_budgets=[
            project_row(
                PlatformModelBudgetData,
                budget,
                model=model,
                source="deployment",
                count_method="utf8_bytes",
                audit_output_reserve=budget.audit_output_reserve
                if budget.configured_audit
                else None,
                audit_input_limit=budget.audit_input_limit if budget.configured_audit else None,
            )
            for model, budget in sorted(settings.platform_model_budgets.items())
        ],
        updated_at_utc=_format_utc(cfg.updated_at),
    )


def get_platform_sk_config(
    engine: Engine,
    settings: Settings,
    *,
    actor: SessionData,
    now: datetime | None = None,
) -> PlatformSkConfigData:
    """Read Platform SK binding state, approved gateway, and default model settings."""
    require_permission(actor, "admin:platform")
    ts = _utc_now(now)
    with database_session(
        engine, "Database dependency unavailable while reading platform model config"
    ) as session:
        query = _with_binding(PlatformModelConfig, "platform", PURPOSE_PLATFORM_LLM_SK)
        [(cfg, cred)] = _read_platform_rows(session, settings, ts, query)
        session.commit()
        return _serialize_platform_sk_config(cfg, cred, settings)


def update_platform_sk_config(
    engine: Engine,
    settings: Settings,
    payload: UpdatePlatformSkConfigInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> PlatformSkConfigData:
    """Update Platform SK gateway/models while supporting keep/replace/clear and versioning."""
    require_permission(actor, "admin:platform")
    effective_action = _secret_action(
        payload.secret_action,
        payload.api_key,
        "api_key must not be empty when replacing Platform SK",
    )

    ts = _utc_now(now)
    with database_session(
        engine, "Database dependency unavailable while updating platform model config"
    ) as session:
        lock_platform_config(session, exclusive=True)
        cfg = _ensure_platform_model_config(session, settings, ts=ts, lock=True)
        candidate_base_url = (
            payload.base_url
            if "base_url" in payload.model_fields_set and payload.base_url is not None
            else cfg.base_url or settings.default_litellm_base_url
        )
        resolved_base_url = _validate_approved_gateway(candidate_base_url, settings)
        if payload.expected_version is not None and int(cfg.version) != payload.expected_version:
            raise AppError.conflict(
                "CONFIG_VERSION_CONFLICT",
                f"Platform config version conflict: expected {payload.expected_version}, "
                f"current {cfg.version}",
            )

        for name in ("default_distill_model", "default_verify_model", "secondary_verify_model"):
            if name in payload.model_fields_set:
                setattr(cfg, name, getattr(payload, name))
        if problem := slot_error(
            cfg.default_distill_model, cfg.default_verify_model, cfg.secondary_verify_model
        ):
            raise AppError.invalid("VALIDATION_ERROR", problem)
        cred = _save_credential(
            session,
            settings,
            ts,
            owner_id="platform",
            purpose=PURPOSE_PLATFORM_LLM_SK,
            action=effective_action,
            value=payload.api_key,
            metadata={"base_url": resolved_base_url},
        )

        cfg.base_url = resolved_base_url
        cfg.version = int(cfg.version) + 1
        cfg.updated_by_user_id = actor.user.user_id
        cfg.updated_at = ts

        _audit_admin(
            session,
            actor,
            request_id,
            ts,
            action="platform_sk_config_updated",
            reason_code=f"action={effective_action};version={cfg.version}",
        )
        session.commit()
        return _serialize_platform_sk_config(cfg, cred, settings)


def _host_matches_allowlist(hostname: str, patterns: tuple[str, ...]) -> bool:
    host_l = hostname.strip().lower()
    for pat in patterns:
        if pat.startswith(".") and host_l.endswith(pat):
            return True
        if host_l == pat:
            return True
    return False


def _infra_spec(service_id: str) -> _InfraServiceSpec:
    spec = _INFRA_SPEC_MAP.get(service_id)
    if spec is None:
        raise AppError.not_found(
            "INFRA_SERVICE_NOT_FOUND", f"Unknown infrastructure service '{service_id}'"
        )
    return spec


def _validate_infra_host(host: str) -> None:
    if ":" in host or re.fullmatch(r"[0-9.]+", host):
        if "%" in host:
            addr_part, scope_part = host.split("%", 1)
            # RFC 6874 URI ZoneID: percent-encoded '%25' followed by unreserved chars only.
            if not re.fullmatch(r"25[A-Za-z0-9._~-]+", scope_part):
                raise ValueError("Invalid IPv6 zone identifier")
            parsed_ip = ip_address(addr_part)
            if parsed_ip.version != 6:
                raise ValueError("Zone identifier is only valid for IPv6 addresses")
            return
        ip_address(host)
        return
    domain = host.removesuffix(".").encode("idna").decode("ascii")
    if len(domain) > 253 or not all(
        re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]*[a-zA-Z0-9])?", label)
        for label in domain.split(".")
    ):
        raise ValueError("Invalid DNS hostname")


def validate_infra_endpoint(service_id: str, endpoint: str, settings: Settings) -> str:
    """Validate endpoint URL scheme, forbid embedded credentials, and check host allowlist."""
    spec = _infra_spec(service_id)
    cleaned = endpoint.strip()
    if not cleaned:
        return ""
    try:
        parsed = urlparse(cleaned)
        host = parsed.hostname
        port = parsed.port
        if not host or port == 0 or any(c.isspace() or ord(c) < 32 for c in cleaned):
            raise ValueError
        _validate_infra_host(host)
        # urlparse can ignore trailing text after ']' and accepts an empty port.
        authority = parsed.netloc.rsplit("@", 1)[-1]
        raw_host = authority.rsplit(":", 1)[0] if port is not None else authority
        expected = f"[{host}]" if ":" in host else host
        if raw_host.lower() != expected.lower():
            raise ValueError
    except ValueError as exc:
        raise AppError.invalid("VALIDATION_ERROR", "Invalid endpoint hostname or port") from exc
    scheme = parsed.scheme.lower()
    if scheme not in spec.allowed_schemes:
        allowed = ", ".join(spec.allowed_schemes)
        raise AppError.invalid(
            "VALIDATION_ERROR",
            f"Unsupported scheme '{scheme}' for '{service_id}'. Allowed: {allowed}",
        )
    if (
        parsed.query
        or parsed.fragment
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise AppError.invalid(
            "VALIDATION_ERROR", "Endpoint URL must not contain credentials, query or fragment"
        )
    patterns = settings.parsed_infra_allowed_host_patterns
    if patterns and not _host_matches_allowlist(host, patterns):
        raise AppError.forbidden(
            "INFRA_TARGET_NOT_ALLOWED",
            f"Host '{host}' is outside infra_allowed_host_patterns",
        )
    return cleaned


def _infra_bindings(session, ts):
    query = _with_binding(
        InfraService, "infra:" + InfraService.service_id, PURPOSE_PLATFORM_INFRA_SECRET
    ).where(InfraService.service_id.in_(_INFRA_SPEC_MAP))

    def read():
        return {row.service_id: (row, cred) for row, cred in session.execute(query)}

    existing = read()
    missing = [
        dict(
            service_id=spec.service_id,
            display_name=spec.display_name,
            component=spec.component,
            params_json=json.dumps(spec.default_params, ensure_ascii=False),
            created_at=ts,
            updated_at=ts,
        )
        for spec in _INFRA_SPECS
        if spec.service_id not in existing
    ]
    if missing:
        insert_if_absent(session, InfraService, "service_id", missing)
        # Replace partially loaded entries as well. An existing service and its
        # binding may have changed together while the missing rows were inserted.
        query = query.execution_options(populate_existing=True)
        existing = read()
    return {key: existing[key] for key in _INFRA_SPEC_MAP}


def _ensure_default_infra_services(session, *, ts: datetime) -> list[InfraService]:
    return [row for row, _ in _infra_bindings(session, ts).values()]


def _serialize_infra_service(
    row: InfraService,
    cred: Credential | None,
    settings: Settings,
    *,
    ts: datetime,
) -> InfraServiceItem:
    stale = False
    if row.last_checked_at is not None and row.endpoint:
        age = (ts - _as_utc(row.last_checked_at)).total_seconds()
        stale = age > settings.infra_health_stale_seconds
    return project_row(
        InfraServiceItem,
        row,
        params=_safe_json_dict(row.params_json),
        secret_bound=cred is not None,
        secret_masked=cred.masked_preview if cred is not None else None,
        key_version=cred.key_version if cred is not None else None,
        snapshot_stale=stale,
        last_checked_at_utc=(
            _format_utc(row.last_checked_at) if row.last_checked_at is not None else None
        ),
        updated_at_utc=_format_utc(row.updated_at),
    )


def _infra_credential_owner_id(service_id: str) -> str:
    return f"infra:{service_id}"


def _saved_infra_secret(engine, settings, owner_id):
    return resolve_credential_secret(
        engine,
        settings,
        owner_type="platform",
        owner_id=owner_id,
        purpose=PURPOSE_PLATFORM_INFRA_SECRET,
    ).secret


def _record_probe(row: InfraService, probe: InfraProbeResult, secret, ts: datetime) -> None:
    row.health_status = probe.status
    row.last_latency_ms = probe.latency_ms
    row.last_error = None if probe.ok else scrub_secret_from_text(probe.message, secret)
    row.last_probe_resource = scrub_secret_from_text(probe.test_resource_id, secret)
    row.last_probe_cleaned = probe.cleaned_up
    row.last_checked_at = row.updated_at = ts


def _locked_service(session, service_id, version, message):
    begin_sqlite_write(session)
    row = session.get(InfraService, service_id, with_for_update=True)
    assert row is not None
    if row.version != version:
        raise AppError.conflict("CONFIG_VERSION_CONFLICT", message)
    return row


def _postgresql_check(session, profiles: list[SearchBackend], ts: datetime) -> InfraServiceItem:
    start = monotonic()
    dims = sorted({row.dim for row in profiles if row.dim is not None})
    params = {"dimensions": dims}
    error = next((row.error for row in profiles if row.error), None)
    try:
        with session.begin_nested():
            params.update(preflight(session, "semantica_runtime", dimensions=tuple(dims)))
    except AppError as exc:
        error = exc.message
    except SQLAlchemyError:
        error = "PostgreSQL 扩展、维度或 RLS 未通过核验"
    return InfraServiceItem(
        service_id="postgresql",
        display_name="PostgreSQL 检索",
        component="vector · pg_trgm · RLS",
        endpoint="",
        params=params,
        secret_bound=False,
        version=1,
        requires_rebuild=False,
        health_status="unhealthy" if error else "healthy",
        snapshot_stale=False,
        last_error=error,
        last_latency_ms=round((monotonic() - start) * 1000),
        last_checked_at_utc=_format_utc(ts),
        last_probe_cleaned=True,
        updated_at_utc=_format_utc(ts),
    )


def list_infra_services(
    engine: Engine,
    settings: Settings,
    *,
    actor: SessionData,
    now: datetime | None = None,
) -> InfraServicesListData:
    """Report editable services and release-specific database dependencies."""
    require_permission(actor, "admin:platform")
    ts = _utc_now(now)
    with database_session(
        engine, "Database dependency unavailable while reading infra services"
    ) as session:
        bindings = _infra_bindings(session, ts)
        session.commit()
        items = [
            _serialize_infra_service(row, cred, settings, ts=ts) for row, cred in bindings.values()
        ]
        profiles = search_backends(session, [row for row, _ in bindings.values()])
        if engine.dialect.name == "postgresql":
            items.append(_postgresql_check(session, profiles, ts))
        return InfraServicesListData(
            search_backends=profiles,
            items=items,
            stale_threshold_seconds=settings.infra_health_stale_seconds,
        )


def _probe_version(
    engine: Engine,
    checker: InfraHealthChecker,
    service_id: str,
    version: int,
    *,
    endpoint: str,
    params: dict,
    secret: str | None,
) -> InfraProbeResult:
    """Fence credentials resolved outside the original config snapshot before network I/O."""
    with engine.connect() as connection:
        current = connection.scalar(
            select(InfraService.version).where(InfraService.service_id == service_id)
        )
    if current != version:
        raise AppError.conflict("CONFIG_VERSION_CONFLICT", "服务配置已变更，请刷新后重试")
    if service_id == "embedding" and not secret:
        return InfraProbeResult(ok=False, status="unhealthy", message="检索服务缺少凭据")
    return checker.probe_service(
        service_id=service_id, endpoint=endpoint, params=params, secret=secret
    )


def update_infra_service(
    engine: Engine,
    settings: Settings,
    health_checker: InfraHealthChecker,
    service_id: str,
    payload: UpdateInfraServiceInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> InfraServiceItem:
    """Validate candidate infra target before switching config, preserving secret on `keep`."""
    require_permission(actor, "admin:platform")
    validated_endpoint = validate_infra_endpoint(service_id, payload.endpoint, settings)
    effective_action = _secret_action(
        payload.secret_action,
        payload.access_secret,
        "access_secret must not be empty when replacing service credential",
    )

    ts = _utc_now(now)
    owner_id = _infra_credential_owner_id(service_id)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        row, cred = _infra_bindings(session, ts)[service_id]
        if int(row.version) != payload.expected_version:
            raise AppError.conflict(
                "CONFIG_VERSION_CONFLICT",
                f"Infra service '{service_id}' version conflict: expected "
                f"{payload.expected_version}, current {row.version}",
            )
        merged_params = payload.params or _safe_json_dict(row.params_json)
        if service_id == "embedding":
            merged_params = _INFRA_SPEC_MAP[service_id].default_params | merged_params
            message = embedding_error(
                session,
                merged_params,
                enabled=bool(validated_endpoint),
            )
            if message:
                _audit_admin(
                    session,
                    actor,
                    request_id,
                    ts,
                    action="infra_service_update_rejected",
                    reason_code="service=embedding;status=invalid",
                    outcome="failed",
                )
                session.commit()
                raise AppError.invalid("INFRA_CANDIDATE_VALIDATION_FAILED", message) from None
        keep_secret = effective_action == "keep" and cred is not None
        session.commit()

    # Resolve candidate secret outside write transaction so probe validates real candidate auth.
    candidate_secret: str | None = None
    if effective_action == "replace":
        candidate_secret = payload.access_secret
    elif keep_secret:
        candidate_secret = _saved_infra_secret(engine, settings, owner_id)

    probe = InfraProbeResult(ok=False, status="unconfigured")
    if validated_endpoint:
        probe = _probe_version(
            engine,
            health_checker,
            service_id,
            payload.expected_version,
            endpoint=validated_endpoint,
            params=merged_params,
            secret=candidate_secret,
        )
        if not probe.ok or not probe.cleaned_up:
            scrubbed = scrub_secret_from_text(probe.message, candidate_secret)
            with session_factory() as audit_sess:
                _audit_admin(
                    audit_sess,
                    actor,
                    request_id,
                    ts,
                    action="infra_service_update_rejected",
                    reason_code=f"service={service_id};status={probe.status}",
                    outcome="failed",
                )
                audit_sess.commit()
            raise AppError.invalid(
                "INFRA_CANDIDATE_VALIDATION_FAILED",
                scrubbed or f"Candidate validation failed for '{service_id}'",
            )

    with database_session(
        engine, "Database dependency unavailable while updating infra service"
    ) as session:
        row = _locked_service(
            session,
            service_id,
            payload.expected_version,
            f"Infra service '{service_id}' version changed concurrently",
        )
        cred = _save_credential(
            session,
            settings,
            ts,
            owner_id=owner_id,
            purpose=PURPOSE_PLATFORM_INFRA_SECRET,
            action=effective_action,
            value=payload.access_secret,
            metadata={"service_id": service_id},
        )
        # Every save advances the version pinned by _open, including credential-only changes.
        if row.endpoint and service_id == "embedding":
            row.requires_rebuild = True
        row.endpoint = validated_endpoint
        row.params_json = json.dumps(merged_params, ensure_ascii=False)
        row.version += 1
        _record_probe(row, probe, candidate_secret, ts)
        if not validated_endpoint:
            row.last_checked_at = None
        row.updated_by_user_id = actor.user.user_id

        _audit_admin(
            session,
            actor,
            request_id,
            ts,
            action="infra_service_updated",
            reason_code=f"service={service_id};version={row.version};"
            f"secret={effective_action};rebuild={int(row.requires_rebuild)}",
        )
        session.commit()
        return _serialize_infra_service(row, cred, settings, ts=ts)


def run_infra_service_healthcheck(
    engine: Engine,
    settings: Settings,
    health_checker: InfraHealthChecker,
    service_id: str,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> InfraServiceItem:
    """Execute an isolated health probe for `service_id` and record real check timestamp."""
    require_permission(actor, "admin:platform")
    if service_id == "postgresql":
        ts = _utc_now(now)
        with create_session_factory(engine).begin() as session:
            result = _postgresql_check(session, search_backends(session), ts)
            _audit_admin(
                session,
                actor,
                request_id,
                ts,
                action="infra_service_healthcheck",
                reason_code=f"service=postgresql;status={result.health_status}",
                outcome="success" if result.health_status == "healthy" else "failed",
            )
            return result
    _infra_spec(service_id)

    ts = _utc_now(now)
    owner_id = _infra_credential_owner_id(service_id)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        row, cred = _infra_bindings(session, ts)[service_id]
        version = row.version
        previous = row.last_checked_at, row.last_probe_resource
        endpoint = row.endpoint
        params = _safe_json_dict(row.params_json)
        invalid = (
            embedding_error(session, params, enabled=True)
            if service_id == "embedding" and endpoint
            else None
        )
        session.commit()

    secret_val: str | None = None
    endpoint = validate_infra_endpoint(service_id, endpoint, settings) if endpoint.strip() else ""
    if not endpoint:
        probe = InfraProbeResult(ok=False, status="unconfigured")
    elif invalid:
        probe = InfraProbeResult(ok=False, status="unhealthy", message=invalid)
    else:
        if cred is not None:
            secret_val = _saved_infra_secret(engine, settings, owner_id)
        probe = _probe_version(
            engine,
            health_checker,
            service_id,
            version,
            endpoint=endpoint,
            params=params,
            secret=secret_val,
        )

    with session_factory() as session:
        row = _locked_service(session, service_id, version, "探测期间配置已变更，请刷新")
        cred = _platform_credential(session, owner_id, PURPOSE_PLATFORM_INFRA_SECRET)
        # A slower probe of the same version must not roll back a more recent measurement.
        unchanged = previous == (row.last_checked_at, row.last_probe_resource)
        if unchanged or row.last_checked_at is None or _as_utc(row.last_checked_at) < ts:
            _record_probe(row, probe, secret_val, ts)
        _audit_admin(
            session,
            actor,
            request_id,
            ts,
            action="infra_service_healthcheck",
            reason_code=f"service={service_id};status={probe.status};cleaned={probe.cleaned_up}",
            outcome="success" if probe.status == "healthy" else probe.status,
        )
        session.commit()
        return _serialize_infra_service(row, cred, settings, ts=ts)
