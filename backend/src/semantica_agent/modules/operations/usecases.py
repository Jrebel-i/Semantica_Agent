"""Platform admin password, backend Platform SK, and independent infra service use cases."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from time import monotonic
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select, update
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.models import Credential
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PLATFORM_LLM_SK,
    _parse_metadata,
    _upsert_credential_row,
    _validate_approved_gateway,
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

    @field_validator(
        "base_url",
        "api_key",
        "default_distill_model",
        "default_verify_model",
        "secondary_verify_model",
        mode="before",
    )
    @classmethod
    def _strip_fields(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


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

    @field_validator("endpoint", "access_secret", mode="before")
    @classmethod
    def _strip_strings(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip()
        return value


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
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            user = session.scalar(select(IamUser).where(IamUser.user_id == actor.user.user_id))
            if user is None:
                raise AppError(status_code=404, code="NOT_FOUND", message="Admin user not found")
            if user.auth_method != "password":
                raise AppError(
                    status_code=403,
                    code="ADMIN_PASSWORD_NOT_APPLICABLE",
                    message="Password management applies only to local password accounts",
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
                raise AppError(
                    status_code=401,
                    code="AUTH_INVALID_CREDENTIALS",
                    message="Current administrator password is incorrect",
                )
            if payload.new_password == payload.old_password:
                raise AppError(
                    status_code=422,
                    code="VALIDATION_ERROR",
                    message="New password must differ from current password",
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
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while changing administrator password",
        ) from exc


def _ensure_platform_model_config(
    session,  # type: ignore[no-untyped-def]
    settings: Settings,
    *,
    ts: datetime,
    lock: bool = False,
) -> PlatformModelConfig:
    query = select(PlatformModelConfig).filter_by(config_id="default")
    if lock:
        query = query.with_for_update()
    row = session.scalar(query)
    if row is not None:
        return row
    if session.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert

        session.execute(
            insert(PlatformModelConfig)
            .values(
                config_id="default",
                base_url=settings.default_litellm_base_url,
                created_at=ts,
                updated_at=ts,
            )
            .on_conflict_do_nothing(index_elements=["config_id"])
        )
        return session.scalars(query).one()
    row = PlatformModelConfig(
        config_id="default",
        base_url=settings.default_litellm_base_url,
        default_distill_model="",
        default_verify_model="",
        version=1,
        updated_by_user_id=None,
        created_at=ts,
        updated_at=ts,
    )
    session.add(row)
    session.flush()
    return row


def _serialize_platform_sk_config(
    cfg: PlatformModelConfig,
    cred: Credential | None,
    settings: Settings,
) -> PlatformSkConfigData:
    cred_meta = _parse_metadata(cred.metadata_json) if cred is not None else {}
    resolved_base_url = cfg.base_url or str(
        cred_meta.get("base_url") or settings.default_litellm_base_url
    )
    return PlatformSkConfigData(
        bound=cred is not None,
        masked_key=cred.masked_preview if cred is not None else None,
        key_version=cred.key_version if cred is not None else None,
        base_url=resolved_base_url,
        approved_base_urls=list(settings.parsed_approved_litellm_base_urls),
        default_distill_model=cfg.default_distill_model,
        default_verify_model=cfg.default_verify_model,
        secondary_verify_model=cfg.secondary_verify_model,
        verification_policy=build_verification_policy(
            cfg, cred_bound=cred is not None, settings=settings
        ),
        model_budgets=[
            PlatformModelBudgetData(
                model=model,
                source="deployment",
                count_method="utf8_bytes",
                window=budget.window,
                output=budget.output,
                output_reserve=budget.output_reserve,
                margin=budget.margin,
                target_input=budget.target_input,
                input_limit=budget.input_limit,
                audit_output=budget.audit_output,
                audit_output_reserve=budget.audit_output_reserve
                if budget.configured_audit
                else None,
                audit_response_bytes=budget.audit_response_bytes,
                audit_target_input=budget.audit_target_input,
                audit_input_limit=budget.audit_input_limit if budget.configured_audit else None,
                version=budget.version,
            )
            for model, budget in sorted(settings.platform_model_budgets.items())
        ],
        version=int(cfg.version),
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
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            cfg = _ensure_platform_model_config(session, settings, ts=ts)
            cred = session.scalar(
                select(Credential).where(
                    Credential.owner_type == "platform",
                    Credential.owner_id == "platform",
                    Credential.purpose == PURPOSE_PLATFORM_LLM_SK,
                )
            )
            session.commit()
            return _serialize_platform_sk_config(cfg, cred, settings)
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while reading platform model config",
        ) from exc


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
    effective_action: SecretAction = payload.secret_action
    if payload.api_key and effective_action == "keep":
        effective_action = "replace"
    if effective_action == "replace" and not (payload.api_key and payload.api_key.strip()):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="api_key must not be empty when replacing Platform SK",
        )

    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            if engine.dialect.name == "sqlite":
                session.connection().exec_driver_sql("BEGIN IMMEDIATE")
            else:
                lock_platform_config(session, exclusive=True)
            cfg = _ensure_platform_model_config(session, settings, ts=ts, lock=True)
            candidate_base_url = (
                payload.base_url
                if "base_url" in payload.model_fields_set and payload.base_url is not None
                else cfg.base_url or settings.default_litellm_base_url
            )
            resolved_base_url = _validate_approved_gateway(candidate_base_url, settings)
            if (
                payload.expected_version is not None
                and int(cfg.version) != payload.expected_version
            ):
                raise AppError(
                    status_code=409,
                    code="CONFIG_VERSION_CONFLICT",
                    message=(
                        f"Platform config version conflict: expected {payload.expected_version}, "
                        f"current {cfg.version}"
                    ),
                )

            for name in ("default_distill_model", "default_verify_model", "secondary_verify_model"):
                if name in payload.model_fields_set:
                    setattr(cfg, name, getattr(payload, name))
            if problem := slot_error(
                cfg.default_distill_model, cfg.default_verify_model, cfg.secondary_verify_model
            ):
                raise AppError(status_code=422, code="VALIDATION_ERROR", message=problem)
            cred = session.scalar(
                select(Credential).where(
                    Credential.owner_type == "platform",
                    Credential.owner_id == "platform",
                    Credential.purpose == PURPOSE_PLATFORM_LLM_SK,
                )
            )
            if effective_action == "replace":
                assert payload.api_key is not None
                cred = _upsert_credential_row(
                    session,
                    settings=settings,
                    owner_type="platform",
                    owner_id="platform",
                    purpose=PURPOSE_PLATFORM_LLM_SK,
                    plaintext=payload.api_key,
                    metadata={"base_url": resolved_base_url},
                    ts=ts,
                )
            elif effective_action == "clear":
                if cred is not None:
                    session.delete(cred)
                    cred = None
            elif cred is not None:
                # Explicitly preserve encrypted secret ciphertext & update metadata only.
                cred.metadata_json = json.dumps({"base_url": resolved_base_url}, ensure_ascii=False)
                cred.updated_at = ts

            cfg.base_url = resolved_base_url
            cfg.version = int(cfg.version) + 1
            cfg.updated_by_user_id = actor.user.user_id
            cfg.updated_at = ts

            _record_audit(
                session,
                action="platform_sk_config_updated",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"action={effective_action};version={cfg.version}",
            )
            session.commit()
            return _serialize_platform_sk_config(cfg, cred, settings)
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while updating platform model config",
        ) from exc


def _host_matches_allowlist(hostname: str, patterns: tuple[str, ...]) -> bool:
    host_l = hostname.strip().lower()
    for pat in patterns:
        if pat.startswith(".") and host_l.endswith(pat):
            return True
        if host_l == pat:
            return True
    return False


def validate_infra_endpoint(service_id: str, endpoint: str, settings: Settings) -> str:
    """Validate endpoint URL scheme, forbid embedded credentials, and check host allowlist."""
    spec = _INFRA_SPEC_MAP.get(service_id)
    if spec is None:
        raise AppError(
            status_code=404,
            code="INFRA_SERVICE_NOT_FOUND",
            message=f"Unknown infrastructure service '{service_id}'",
        )
    cleaned = endpoint.strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in spec.allowed_schemes:
        allowed = ", ".join(spec.allowed_schemes)
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message=(f"Unsupported scheme '{scheme}' for '{service_id}'. Allowed: {allowed}"),
        )
    if parsed.query or parsed.fragment or parsed.username or parsed.password:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Endpoint URL must not contain credentials, query or fragment",
        )
    if not parsed.hostname:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Endpoint must include a valid hostname",
        )
    patterns = settings.parsed_infra_allowed_host_patterns
    if patterns and not _host_matches_allowlist(parsed.hostname, patterns):
        raise AppError(
            status_code=403,
            code="INFRA_TARGET_NOT_ALLOWED",
            message=f"Host '{parsed.hostname}' is outside infra_allowed_host_patterns",
        )
    return cleaned


def _ensure_default_infra_services(
    session,  # type: ignore[no-untyped-def]
    *,
    ts: datetime,
) -> list[InfraService]:
    existing = {
        row.service_id: row
        for row in session.scalars(
            select(InfraService).where(InfraService.service_id.in_(_INFRA_SPEC_MAP))
        )
    }
    ordered: list[InfraService] = []
    for spec in _INFRA_SPECS:
        row = existing.get(spec.service_id)
        if row is None:
            row = InfraService(
                service_id=spec.service_id,
                display_name=spec.display_name,
                component=spec.component,
                endpoint="",
                params_json=json.dumps(spec.default_params, ensure_ascii=False),
                version=1,
                requires_rebuild=False,
                health_status="unconfigured",
                last_latency_ms=None,
                last_checked_at=None,
                last_error=None,
                last_probe_resource=None,
                last_probe_cleaned=True,
                updated_by_user_id=None,
                created_at=ts,
                updated_at=ts,
            )
            session.add(row)
        ordered.append(row)
    session.flush()
    return ordered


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
    return InfraServiceItem(
        service_id=row.service_id,
        display_name=row.display_name,
        component=row.component,
        endpoint=row.endpoint,
        params=_safe_json_dict(row.params_json),
        secret_bound=cred is not None,
        secret_masked=cred.masked_preview if cred is not None else None,
        key_version=cred.key_version if cred is not None else None,
        version=int(row.version),
        requires_rebuild=bool(row.requires_rebuild),
        health_status=row.health_status,  # type: ignore[arg-type]
        snapshot_stale=stale,
        last_latency_ms=row.last_latency_ms,
        last_checked_at_utc=(
            _format_utc(row.last_checked_at) if row.last_checked_at is not None else None
        ),
        last_error=row.last_error,
        last_probe_resource=row.last_probe_resource,
        last_probe_cleaned=bool(row.last_probe_cleaned),
        updated_at_utc=_format_utc(row.updated_at),
    )


def _infra_credential_owner_id(service_id: str) -> str:
    return f"infra:{service_id}"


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
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            rows = _ensure_default_infra_services(session, ts=ts)
            creds = {
                c.owner_id: c
                for c in session.scalars(
                    select(Credential).where(
                        Credential.owner_type == "platform",
                        Credential.purpose == PURPOSE_PLATFORM_INFRA_SECRET,
                        Credential.owner_id.in_(
                            [_infra_credential_owner_id(r.service_id) for r in rows]
                        ),
                    )
                ).all()
            }
            session.commit()
            items = [
                _serialize_infra_service(
                    r,
                    creds.get(_infra_credential_owner_id(r.service_id)),
                    settings,
                    ts=ts,
                )
                for r in rows
            ]
            profiles = search_backends(session, rows)
            if engine.dialect.name == "postgresql":
                items.append(_postgresql_check(session, profiles, ts))
            return InfraServicesListData(
                search_backends=profiles,
                items=items,
                stale_threshold_seconds=settings.infra_health_stale_seconds,
            )
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while reading infra services",
        ) from exc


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
        raise AppError(
            status_code=409, code="CONFIG_VERSION_CONFLICT", message="服务配置已变更，请刷新后重试"
        )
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
    effective_action: SecretAction = payload.secret_action
    if payload.access_secret and effective_action == "keep":
        effective_action = "replace"
    if effective_action == "replace" and not (
        payload.access_secret and payload.access_secret.strip()
    ):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="access_secret must not be empty when replacing service credential",
        )

    ts = _utc_now(now)
    owner_id = _infra_credential_owner_id(service_id)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _ensure_default_infra_services(session, ts=ts)
        row = session.scalar(select(InfraService).where(InfraService.service_id == service_id))
        if row is None:
            raise AppError(
                status_code=404,
                code="INFRA_SERVICE_NOT_FOUND",
                message=f"Unknown infrastructure service '{service_id}'",
            )
        if int(row.version) != payload.expected_version:
            raise AppError(
                status_code=409,
                code="CONFIG_VERSION_CONFLICT",
                message=(
                    f"Infra service '{service_id}' version conflict: expected "
                    f"{payload.expected_version}, current {row.version}"
                ),
            )
        old_endpoint = row.endpoint
        old_params = _safe_json_dict(row.params_json)
        merged_params = payload.params or old_params
        if service_id == "embedding":
            merged_params = _INFRA_SPEC_MAP[service_id].default_params | merged_params
            message = embedding_error(
                session,
                merged_params,
                enabled=bool(validated_endpoint),
            )
            if message:
                _record_audit(
                    session,
                    action="infra_service_update_rejected",
                    outcome="failed",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code="service=embedding;status=invalid",
                )
                session.commit()
                raise AppError(
                    status_code=422, code="INFRA_CANDIDATE_VALIDATION_FAILED", message=message
                ) from None
        cred = session.scalar(
            select(Credential).where(
                Credential.owner_type == "platform",
                Credential.owner_id == owner_id,
                Credential.purpose == PURPOSE_PLATFORM_INFRA_SECRET,
            )
        )
        session.commit()

    # Resolve candidate secret outside write transaction so probe validates real candidate auth.
    candidate_secret: str | None = None
    if effective_action == "replace":
        candidate_secret = payload.access_secret
    elif effective_action == "keep" and cred is not None:
        candidate_secret = resolve_credential_secret(
            engine,
            settings,
            owner_type="platform",
            owner_id=owner_id,
            purpose=PURPOSE_PLATFORM_INFRA_SECRET,
        ).secret

    probe_status: InfraHealthStatus = "unconfigured"
    probe_latency: int | None = None
    probe_resource: str | None = None
    probe_cleaned = True
    probe_checked_at: datetime | None = None
    probe_error: str | None = None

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
        scrubbed = scrub_secret_from_text(probe.message, candidate_secret)
        if not probe.ok or not probe.cleaned_up:
            with session_factory() as audit_sess:
                _record_audit(
                    audit_sess,
                    action="infra_service_update_rejected",
                    outcome="failed",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code=f"service={service_id};status={probe.status}",
                )
                audit_sess.commit()
            raise AppError(
                status_code=422,
                code="INFRA_CANDIDATE_VALIDATION_FAILED",
                message=scrubbed or f"Candidate validation failed for '{service_id}'",
            )
        probe_status = probe.status
        probe_latency = probe.latency_ms
        probe_resource = scrub_secret_from_text(probe.test_resource_id, candidate_secret)
        probe_cleaned = probe.cleaned_up
        probe_checked_at = ts
        probe_error = None

    # Every save advances the version pinned by _open, including credential-only changes.
    rebuild_needed = bool(old_endpoint and service_id == "embedding")

    try:
        with session_factory() as session:
            row = session.scalar(
                select(InfraService).where(InfraService.service_id == service_id).with_for_update()
            )
            assert row is not None
            if int(row.version) != payload.expected_version:
                raise AppError(
                    status_code=409,
                    code="CONFIG_VERSION_CONFLICT",
                    message=f"Infra service '{service_id}' version changed concurrently",
                )

            cred = session.scalar(
                select(Credential).where(
                    Credential.owner_type == "platform",
                    Credential.owner_id == owner_id,
                    Credential.purpose == PURPOSE_PLATFORM_INFRA_SECRET,
                )
            )
            if effective_action == "replace":
                assert payload.access_secret is not None
                cred = _upsert_credential_row(
                    session,
                    settings=settings,
                    owner_type="platform",
                    owner_id=owner_id,
                    purpose=PURPOSE_PLATFORM_INFRA_SECRET,
                    plaintext=payload.access_secret,
                    metadata={"service_id": service_id},
                    ts=ts,
                )
            elif effective_action == "clear":
                if cred is not None:
                    session.delete(cred)
                    cred = None

            row.endpoint = validated_endpoint
            row.params_json = json.dumps(merged_params, ensure_ascii=False)
            row.version = int(row.version) + 1
            if rebuild_needed:
                row.requires_rebuild = True
            row.health_status = probe_status
            row.last_latency_ms = probe_latency
            row.last_checked_at = probe_checked_at
            row.last_error = probe_error
            row.last_probe_resource = probe_resource
            row.last_probe_cleaned = probe_cleaned
            row.updated_by_user_id = actor.user.user_id
            row.updated_at = ts

            _record_audit(
                session,
                action="infra_service_updated",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=(
                    f"service={service_id};version={row.version};"
                    f"secret={effective_action};rebuild={int(row.requires_rebuild)}"
                ),
            )
            session.commit()
            return _serialize_infra_service(row, cred, settings, ts=ts)
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while updating infra service",
        ) from exc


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
            _record_audit(
                session,
                action="infra_service_healthcheck",
                outcome="success" if result.health_status == "healthy" else "failed",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"service=postgresql;status={result.health_status}",
            )
            return result
    if service_id not in _INFRA_SPEC_MAP:
        raise AppError(
            status_code=404,
            code="INFRA_SERVICE_NOT_FOUND",
            message=f"Unknown infrastructure service '{service_id}'",
        )

    ts = _utc_now(now)
    owner_id = _infra_credential_owner_id(service_id)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _ensure_default_infra_services(session, ts=ts)
        row = session.scalar(select(InfraService).where(InfraService.service_id == service_id))
        assert row is not None
        version = row.version
        endpoint = row.endpoint
        params = _safe_json_dict(row.params_json)
        invalid = (
            embedding_error(session, params, enabled=True)
            if service_id == "embedding" and endpoint
            else None
        )
        cred = session.scalar(
            select(Credential).where(
                Credential.owner_type == "platform",
                Credential.owner_id == owner_id,
                Credential.purpose == PURPOSE_PLATFORM_INFRA_SECRET,
            )
        )
        has_secret = cred is not None
        session.commit()

    secret_val: str | None = None
    if has_secret and endpoint and not invalid:
        secret_val = resolve_credential_secret(
            engine,
            settings,
            owner_type="platform",
            owner_id=owner_id,
            purpose=PURPOSE_PLATFORM_INFRA_SECRET,
        ).secret

    if not endpoint:
        status: InfraHealthStatus = "unconfigured"
        latency_ms: int | None = None
        err_msg: str | None = None
        probe_res_id: str | None = None
        cleaned = True
    elif invalid:
        status, latency_ms, err_msg, probe_res_id, cleaned = "unhealthy", None, invalid, None, True
    else:
        probe = _probe_version(
            engine,
            health_checker,
            service_id,
            version,
            endpoint=endpoint,
            params=params,
            secret=secret_val,
        )
        status = probe.status
        latency_ms = probe.latency_ms
        err_msg = None if probe.ok else scrub_secret_from_text(probe.message, secret_val)
        probe_res_id = scrub_secret_from_text(probe.test_resource_id, secret_val)
        cleaned = probe.cleaned_up

    with session_factory() as session:
        row = session.scalar(
            select(InfraService).where(InfraService.service_id == service_id).with_for_update()
        )
        assert row is not None
        if row.version != version:
            raise AppError(
                status_code=409,
                code="CONFIG_VERSION_CONFLICT",
                message="探测期间配置已变更，请刷新",
            )
        cred = session.scalar(
            select(Credential).where(
                Credential.owner_type == "platform",
                Credential.owner_id == owner_id,
                Credential.purpose == PURPOSE_PLATFORM_INFRA_SECRET,
            )
        )
        row.health_status = status
        row.last_latency_ms = latency_ms
        row.last_checked_at = ts
        row.last_error = err_msg
        row.last_probe_resource = probe_res_id
        row.last_probe_cleaned = cleaned
        row.updated_at = ts
        _record_audit(
            session,
            action="infra_service_healthcheck",
            outcome="success" if status == "healthy" else status,
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"service={service_id};status={status};cleaned={cleaned}",
        )
        session.commit()
        return _serialize_infra_service(row, cred, settings, ts=ts)
