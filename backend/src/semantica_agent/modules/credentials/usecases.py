"""Owner-and-purpose-isolated credential binding, resolution, and resumable rotation."""

import json
import re
from contextlib import nullcontext
from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from semantica_agent.config import Settings
from semantica_agent.core.envelope import project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import (
    begin_read_snapshot,
    begin_sqlite_write,
    create_session_factory,
    database_session,
    lock_write_scope,
)
from semantica_agent.modules.credentials.crypto import (
    decrypt_secret,
    encrypt_secret,
    mask_secret,
)
from semantica_agent.modules.credentials.models import Credential, CredentialRotationRun
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    CredentialBindingStatus,
    SessionData,
    _format_utc,
    _utc_now,
    record_actor_audit,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.usecases import get_project_or_404

PURPOSE_USER_LITELLM_SK = "user_litellm_sk"
PURPOSE_USER_DTB_DEV_KEY = "user_dtb_dev_key"
PURPOSE_PROJECT_DTB_PULL_KEY = "project_dtb_pull_key"
PURPOSE_PLATFORM_LLM_SK = "platform_llm_sk"

MISSING_CODES_BY_PURPOSE = {
    PURPOSE_USER_LITELLM_SK: (
        "CREDENTIAL_MISSING_USER_LITELLM_SK",
        "Personal LiteLLM SK is not bound; online chat and model sync require your own key",
    ),
    PURPOSE_USER_DTB_DEV_KEY: (
        "CREDENTIAL_MISSING_USER_DTB_DEV_KEY",
        "Personal DTB Dev Key is not bound; read-only query execution and sampling are unavailable",
    ),
    PURPOSE_PROJECT_DTB_PULL_KEY: (
        "CREDENTIAL_MISSING_PROJECT_DTB_PULL_KEY",
        "Project Service Pull Key is not configured for metadata sync",
    ),
    PURPOSE_PLATFORM_LLM_SK: (
        "CREDENTIAL_MISSING_PLATFORM_LLM_SK",
        "Platform LLM SK is not configured",
    ),
}

_SECRET_PATTERN = re.compile(r"[\x21-\x7e]{4,512}")


class BindLiteLlmSkInput(BaseModel):
    """Payload for PUT /api/v1/me/credentials/litellm-sk."""

    base_url: str | None = Field(default=None, max_length=512)
    api_key: str = Field(min_length=4, max_length=512)

    _strip_fields = field_validator("base_url", "api_key", mode="before")(strip_text)


class BindDtbDevKeyInput(BaseModel):
    """Payload for PUT /api/v1/me/credentials/dtb-dev-key."""

    dev_key: str = Field(min_length=4, max_length=512)

    _strip_key = field_validator("dev_key", mode="before")(strip_text)


class BindProjectDtbPullKeyInput(BaseModel):
    """Payload for PUT /api/v1/projects/{project_id}/credentials/dtb-pull-key."""

    pull_key: str = Field(min_length=4, max_length=512)

    _strip_pull_key = field_validator("pull_key", mode="before")(strip_text)


class BindPlatformSkInput(BaseModel):
    """Payload for PUT /api/v1/admin/credentials/platform-sk."""

    base_url: str | None = Field(default=None, max_length=512)
    api_key: str = Field(min_length=4, max_length=512)

    _strip_fields = field_validator("base_url", "api_key", mode="before")(strip_text)


class CredentialBindResult(BaseModel):
    """Sanitized status response returned after binding/unbinding any credential."""

    purpose: str
    owner_type: str
    owner_id: str
    bound: bool
    masked_key: str | None = None
    base_url: str | None = None
    key_version: str | None = None
    updated_at_utc: str | None = None


class PersonalCredentialsData(BaseModel):
    """Response payload for GET /api/v1/me/credentials."""

    litellm_sk_bound: bool = False
    litellm_sk_masked: str | None = None
    litellm_base_url: str | None = None
    litellm_key_version: str | None = None
    litellm_updated_at_utc: str | None = None
    dtb_dev_key_bound: bool = False
    dtb_dev_key_masked: str | None = None
    dtb_key_version: str | None = None
    dtb_updated_at_utc: str | None = None
    approved_litellm_base_urls: list[str]
    online_chat_available: bool
    sql_generation_available: bool = True
    sql_execution_available: bool


class RotateCredentialsInput(BaseModel):
    """Payload for POST /api/v1/admin/credentials/rotate."""

    target_key_version: str | None = Field(default=None, max_length=32)
    run_id: str | None = Field(default=None, max_length=64)
    max_items: int | None = Field(default=None, ge=1, le=500)


class CredentialRotationRunData(BaseModel):
    """Sanitized KEK rotation progress and verification summary."""

    run_id: str
    target_key_version: str
    status: Literal["running", "interrupted", "completed", "failed"]
    total_count: int
    rotated_count: int
    verified_count: int
    remaining_count: int
    last_credential_id: str | None = None
    last_error: str | None = None
    created_at_utc: str
    updated_at_utc: str


class ResolvedCredential(BaseModel):
    """Internal server-side decrypted credential carrier (never serialized to HTTP)."""

    credential_id: str
    owner_type: str
    owner_id: str
    purpose: str
    secret: str
    metadata: dict[str, object]
    key_version: str


def _validate_secret_format(raw_secret: str) -> str:
    cleaned = raw_secret.strip()
    if not _SECRET_PATTERN.fullmatch(cleaned):
        raise AppError.invalid(
            "VALIDATION_ERROR",
            "Credential value must be 4-512 printable ASCII characters without spaces",
        )
    return cleaned


def _validate_approved_gateway(base_url: str | None, settings: Settings) -> str:
    approved = settings.parsed_approved_litellm_base_urls
    resolved = (base_url or settings.default_litellm_base_url).strip().rstrip("/")
    if not resolved or resolved not in approved:
        raise AppError.invalid(
            "CREDENTIAL_GATEWAY_NOT_APPROVED",
            "Requested LiteLLM gateway base_url is not in the approved allowlist",
        )
    return resolved


def _parse_metadata(raw: str) -> dict[str, object]:
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): v for k, v in parsed.items()}
    except json.JSONDecodeError:
        pass
    return {}


def _binding(owner_type: str, owner_id: str, purpose: str):
    return select(Credential).filter_by(owner_type=owner_type, owner_id=owner_id, purpose=purpose)


def binding_for_update(
    session: Session, owner_type: str, owner_id: str, purpose: str
) -> Credential | None:
    """Coordinate first writes by scope and existing rows with the rotation worker."""
    lock_write_scope(session, "credentials", json.dumps((owner_type, owner_id, purpose)))
    stmt = _binding(owner_type, owner_id, purpose).with_for_update()
    return session.scalar(stmt.execution_options(populate_existing=True))


def _upsert_credential_row(
    session,  # type: ignore[no-untyped-def]
    *,
    settings: Settings,
    owner_type: str,
    owner_id: str,
    purpose: str,
    plaintext: str,
    metadata: dict[str, object],
    ts: datetime,
) -> Credential:
    secret_val = _validate_secret_format(plaintext)
    key_version, nonce_b64, ciphertext_b64 = encrypt_secret(
        secret_val,
        settings=settings,
        owner_type=owner_type,
        owner_id=owner_id,
        purpose=purpose,
    )
    masked = mask_secret(secret_val)
    meta_json = json.dumps(metadata, ensure_ascii=False)
    row = binding_for_update(session, owner_type, owner_id, purpose)
    if row is None:
        row = Credential(
            credential_id=f"crd_{uuid4().hex[:16]}",
            owner_type=owner_type,
            owner_id=owner_id,
            purpose=purpose,
            key_version=key_version,
            nonce_b64=nonce_b64,
            ciphertext_b64=ciphertext_b64,
            masked_preview=masked,
            metadata_json=meta_json,
            version=1,
            created_at=ts,
            updated_at=ts,
        )
        session.add(row)
    else:
        row.key_version = key_version
        row.nonce_b64 = nonce_b64
        row.ciphertext_b64 = ciphertext_b64
        row.masked_preview = masked
        row.metadata_json = meta_json
        row.version = int(row.version) + 1
        row.updated_at = ts
    return row


def save_project_dtb_pull_key_in_session(
    session,  # type: ignore[no-untyped-def]
    *,
    settings: Settings,
    project: Project,
    raw_secret: str,
    actor: SessionData,
    request_id: str,
    ts: datetime,
) -> Credential:
    """Encrypt and store project Service Pull Key inside an open project transaction."""
    row = _upsert_credential_row(
        session,
        settings=settings,
        owner_type="project",
        owner_id=project.project_id,
        purpose=PURPOSE_PROJECT_DTB_PULL_KEY,
        plaintext=raw_secret,
        metadata={"project_id": project.project_id},
        ts=ts,
    )
    project.dtb_pull_configured = True
    _audit_binding(session, actor, request_id, ts, row, f"{row.purpose}:{project.project_id}")
    return row


def _audit_binding(session, actor, request_id, ts, row, reason):
    record_actor_audit(
        session,
        actor,
        action="credential_bound" if row is not None else "credential_unbound",
        outcome="success",
        request_id=request_id,
        now=ts,
        reason_code=f"{reason}:{row.key_version}" if row is not None else reason,
    )


def _personal_bindings(session: Session, user_id: str):
    # Status reads need only public metadata, never the encrypted payload.
    bindings = {
        row.purpose: row
        for row in session.execute(
            select(
                Credential.purpose,
                Credential.masked_preview,
                Credential.metadata_json,
                Credential.key_version,
                Credential.updated_at,
            ).where(Credential.owner_type == "user", Credential.owner_id == user_id)
        )
    }
    return bindings.get(PURPOSE_USER_LITELLM_SK), bindings.get(PURPOSE_USER_DTB_DEV_KEY)


def _gateway(row, settings: Settings):
    if row is None:
        return None
    return str(
        _parse_metadata(row.metadata_json).get("base_url") or settings.default_litellm_base_url
    )


def build_credential_binding_status(
    session,  # type: ignore[no-untyped-def]
    settings: Settings,
    *,
    user_id: str,
) -> CredentialBindingStatus:
    """Read sanitized personal credential status inside /auth/session without decrypting."""
    llm, dtb = _personal_bindings(session, user_id)
    return CredentialBindingStatus(
        litellm_sk_bound=llm is not None,
        litellm_sk_masked=llm.masked_preview if llm else None,
        litellm_base_url=_gateway(llm, settings),
        dtb_dev_key_bound=dtb is not None,
        dtb_dev_key_masked=dtb.masked_preview if dtb else None,
    )


def resolve_credential_secret(
    engine: Engine,
    settings: Settings,
    *,
    owner_type: Literal["user", "project", "platform"],
    owner_id: str,
    purpose: str,
    db: Session | None = None,
) -> ResolvedCredential:
    """Resolve and AEAD-verify a credential strictly by `(owner_type, owner_id, purpose)`."""
    with nullcontext(db) if db is not None else database_session(engine) as session:
        return resolve_credential_row(
            session, settings, owner_type=owner_type, owner_id=owner_id, purpose=purpose
        )[0]


def resolve_credential_row(
    session: Session,
    settings: Settings,
    *,
    owner_type: Literal["user", "project", "platform"],
    owner_id: str,
    purpose: str,
) -> tuple[ResolvedCredential, Credential]:
    """Return the verified value and the very same row for version-dependent internal uses."""
    row = session.scalar(_binding(owner_type, owner_id, purpose))
    if row is None:
        code, msg = MISSING_CODES_BY_PURPOSE.get(
            purpose,
            ("CREDENTIAL_NOT_BOUND", f"Required credential '{purpose}' is not configured"),
        )
        raise AppError.precondition_failed(code, msg)

    plaintext = decrypt_secret(
        settings=settings,
        owner_type=owner_type,
        owner_id=owner_id,
        purpose=purpose,
        key_version=row.key_version,
        nonce_b64=row.nonce_b64,
        ciphertext_b64=row.ciphertext_b64,
    )
    resolved = ResolvedCredential(
        credential_id=row.credential_id,
        owner_type=row.owner_type,
        owner_id=row.owner_id,
        purpose=row.purpose,
        secret=plaintext,
        metadata=_parse_metadata(row.metadata_json),
        key_version=row.key_version,
    )
    return resolved, row


def get_personal_credentials_status(
    engine: Engine,
    settings: Settings,
    *,
    actor: SessionData,
) -> PersonalCredentialsData:
    """Return masked binding summary and effective capabilities for personal settings."""
    require_permission(actor, "personal:workspace")
    with database_session(engine) as session:
        llm, dtb = _personal_bindings(session, actor.user.user_id)
    return PersonalCredentialsData(
        litellm_sk_bound=llm is not None,
        litellm_sk_masked=llm.masked_preview if llm else None,
        litellm_base_url=_gateway(llm, settings),
        litellm_key_version=llm.key_version if llm else None,
        litellm_updated_at_utc=_format_utc(llm.updated_at) if llm else None,
        dtb_dev_key_bound=dtb is not None,
        dtb_dev_key_masked=dtb.masked_preview if dtb else None,
        dtb_key_version=dtb.key_version if dtb else None,
        dtb_updated_at_utc=_format_utc(dtb.updated_at) if dtb else None,
        approved_litellm_base_urls=list(settings.parsed_approved_litellm_base_urls),
        online_chat_available=llm is not None,
        sql_generation_available=True,
        sql_execution_available=dtb is not None,
    )


def _bound(row: Credential, base_url: str | None = None) -> CredentialBindResult:
    return CredentialBindResult(
        purpose=row.purpose,
        owner_type=row.owner_type,
        owner_id=row.owner_id,
        bound=True,
        masked_key=row.masked_preview,
        base_url=base_url,
        key_version=row.key_version,
        updated_at_utc=_format_utc(row.updated_at),
    )


def _bind(
    engine, settings, actor, request_id, now, *, owner_type, owner_id, purpose, plaintext, metadata
):
    ts = _utc_now(now)
    with create_session_factory(engine).begin() as session:
        row = _upsert_credential_row(
            session,
            settings=settings,
            owner_type=owner_type,
            owner_id=owner_id,
            purpose=purpose,
            plaintext=plaintext,
            metadata=metadata,
            ts=ts,
        )
        _audit_binding(session, actor, request_id, ts, row, purpose)
    return _bound(row, metadata.get("base_url"))


def _unbind(engine, actor, request_id, now, *, owner_type, owner_id, purpose):
    ts = _utc_now(now)
    with create_session_factory(engine).begin() as session:
        reason = purpose
        if owner_type == "project":
            begin_sqlite_write(session)
            project = get_project_or_404(session, owner_id, with_for_update=True)
            project.dtb_pull_configured = False
            project.updated_at = ts
            reason = f"{purpose}:{owner_id}"
        row = binding_for_update(session, owner_type, owner_id, purpose)
        if row is not None:
            session.delete(row)
        _audit_binding(session, actor, request_id, ts, None, reason)
    return CredentialBindResult(
        purpose=purpose, owner_type=owner_type, owner_id=owner_id, bound=False
    )


def upsert_personal_litellm_sk(
    engine: Engine,
    settings: Settings,
    payload: BindLiteLlmSkInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialBindResult:
    """Encrypt and bind/replace caller's personal LiteLLM SK for online inference."""
    require_permission(actor, "personal:workspace")
    base_url = _validate_approved_gateway(payload.base_url, settings)
    return _bind(
        engine,
        settings,
        actor,
        request_id,
        now,
        owner_type="user",
        owner_id=actor.user.user_id,
        purpose=PURPOSE_USER_LITELLM_SK,
        plaintext=payload.api_key,
        metadata={"base_url": base_url, "binding_ref": uuid4().hex},
    )


def delete_personal_litellm_sk(
    engine: Engine,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialBindResult:
    """Unbind caller's personal LiteLLM SK cleanly."""
    require_permission(actor, "personal:workspace")
    return _unbind(
        engine,
        actor,
        request_id,
        now,
        owner_type="user",
        owner_id=actor.user.user_id,
        purpose=PURPOSE_USER_LITELLM_SK,
    )


def upsert_personal_dtb_dev_key(
    engine: Engine,
    settings: Settings,
    payload: BindDtbDevKeyInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialBindResult:
    """Encrypt and bind/replace caller's personal DTB Dev Key for read-only SQL execution."""
    require_permission(actor, "personal:workspace")
    return _bind(
        engine,
        settings,
        actor,
        request_id,
        now,
        owner_type="user",
        owner_id=actor.user.user_id,
        purpose=PURPOSE_USER_DTB_DEV_KEY,
        plaintext=payload.dev_key,
        metadata={},
    )


def delete_personal_dtb_dev_key(
    engine: Engine,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialBindResult:
    """Unbind caller's personal DTB Dev Key without affecting SQL generation/validation."""
    require_permission(actor, "personal:workspace")
    return _unbind(
        engine,
        actor,
        request_id,
        now,
        owner_type="user",
        owner_id=actor.user.user_id,
        purpose=PURPOSE_USER_DTB_DEV_KEY,
    )


def upsert_project_dtb_pull_key(
    engine: Engine,
    settings: Settings,
    project_id: str,
    payload: BindProjectDtbPullKeyInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialBindResult:
    """Encrypt and store a warehouse project's Service Pull Key (`admin:platform` only)."""
    require_permission(actor, "admin:platform")
    ts = _utc_now(now)
    with database_session(engine) as session:
        begin_sqlite_write(session)
        project = get_project_or_404(session, project_id, with_for_update=True)
        if project.project_type == "knowledge_only":
            raise AppError.invalid(
                "PROJECT_KNOWLEDGE_ONLY_DISALLOWS_DTB",
                "Pure knowledge project must not configure DTB pull credentials",
            )
        row = save_project_dtb_pull_key_in_session(
            session,
            settings=settings,
            project=project,
            raw_secret=payload.pull_key,
            actor=actor,
            request_id=request_id,
            ts=ts,
        )
        project.updated_at = ts
        session.commit()
        return _bound(row)


def delete_project_dtb_pull_key(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialBindResult:
    """Remove a project's Service Pull Key (`admin:platform` only)."""
    require_permission(actor, "admin:platform")
    return _unbind(
        engine,
        actor,
        request_id,
        now,
        owner_type="project",
        owner_id=project_id,
        purpose=PURPOSE_PROJECT_DTB_PULL_KEY,
    )


def get_platform_credential_status(
    engine: Engine,
    settings: Settings,
    *,
    actor: SessionData,
) -> CredentialBindResult:
    """Return masked Platform LLM SK status (`admin:platform` only)."""
    require_permission(actor, "admin:platform")
    with database_session(engine) as session:
        row = session.scalar(_binding("platform", "platform", PURPOSE_PLATFORM_LLM_SK))
    if row is None:
        return CredentialBindResult(
            purpose=PURPOSE_PLATFORM_LLM_SK,
            owner_type="platform",
            owner_id="platform",
            bound=False,
        )
    return _bound(row, _gateway(row, settings))


def upsert_platform_llm_sk(
    engine: Engine,
    settings: Settings,
    payload: BindPlatformSkInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialBindResult:
    """Encrypt and bind Platform LLM SK for Zone A / offline distillation (`admin:platform`)."""
    require_permission(actor, "admin:platform")
    base_url = _validate_approved_gateway(payload.base_url, settings)
    return _bind(
        engine,
        settings,
        actor,
        request_id,
        now,
        owner_type="platform",
        owner_id="platform",
        purpose=PURPOSE_PLATFORM_LLM_SK,
        plaintext=payload.api_key,
        metadata={"base_url": base_url},
    )


def delete_platform_llm_sk(
    engine: Engine,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialBindResult:
    """Remove Platform LLM SK (`admin:platform`)."""
    require_permission(actor, "admin:platform")
    return _unbind(
        engine,
        actor,
        request_id,
        now,
        owner_type="platform",
        owner_id="platform",
        purpose=PURPOSE_PLATFORM_LLM_SK,
    )


def _serialize_rotation_run(
    run: CredentialRotationRun, *, remaining_count: int
) -> CredentialRotationRunData:
    return project_row(
        CredentialRotationRunData,
        run,
        total_count=int(run.total_count),
        rotated_count=int(run.rotated_count),
        verified_count=int(run.verified_count),
        remaining_count=remaining_count,
        created_at_utc=_format_utc(run.created_at),
        updated_at_utc=_format_utc(run.updated_at),
    )


def _remaining(session: Session, target: str) -> int:
    return session.scalar(
        select(func.count()).select_from(Credential).where(Credential.key_version != target)
    )


def _rotation(session: Session, run_id: str, *, writing: bool = False) -> CredentialRotationRun:
    if writing:
        begin_sqlite_write(session)
    else:
        begin_read_snapshot(session)
    run = session.get(
        CredentialRotationRun, run_id, with_for_update=writing, populate_existing=True
    )
    if run is None:
        raise AppError.not_found("NOT_FOUND", f"Rotation run '{run_id}' not found")
    return run


def rotate_credentials_kek(
    engine: Engine,
    settings: Settings,
    payload: RotateCredentialsInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> CredentialRotationRunData:
    """Re-encrypt stored credentials to `target_key_version` with round-trip verification."""
    require_permission(actor, "admin:platform")
    ts = _utc_now(now)
    target_version = (payload.target_key_version or settings.credential_active_key_version).strip()
    if target_version not in settings.parsed_credential_master_key_materials:
        raise AppError.invalid(
            "CREDENTIAL_KEK_UNAVAILABLE",
            f"Target key version '{target_version}' is not present in master key keyring",
        )

    with database_session(
        engine, "Database dependency unavailable during credential rotation"
    ) as session:
        run_id = payload.run_id
        if not run_id:
            run_id = f"rot_{uuid4().hex[:14]}"
            session.add(
                CredentialRotationRun(
                    run_id=run_id,
                    target_key_version=target_version,
                    status="running",
                    total_count=_remaining(session, target_version),
                    rotated_count=0,
                    verified_count=0,
                    initiated_by_user_id=actor.user.user_id,
                    created_at=ts,
                    updated_at=ts,
                )
            )
            # Keep the recovery point durable before processing the first batch.
            session.commit()

        run = _rotation(session, run_id, writing=True)
        target_version = run.target_key_version
        batch = session.scalars(
            select(Credential)
            .where(Credential.key_version != target_version)
            .order_by(Credential.credential_id)
            .limit(payload.max_items)
            .with_for_update()
        )
        run.status = "running"
        run.last_error = None

        for row in batch:
            try:
                plaintext = decrypt_secret(
                    settings=settings,
                    owner_type=row.owner_type,
                    owner_id=row.owner_id,
                    purpose=row.purpose,
                    key_version=row.key_version,
                    nonce_b64=row.nonce_b64,
                    ciphertext_b64=row.ciphertext_b64,
                )
                new_ver, new_nonce, new_cipher = encrypt_secret(
                    plaintext,
                    settings=settings,
                    owner_type=row.owner_type,
                    owner_id=row.owner_id,
                    purpose=row.purpose,
                    key_version=target_version,
                )
                roundtrip = decrypt_secret(
                    settings=settings,
                    owner_type=row.owner_type,
                    owner_id=row.owner_id,
                    purpose=row.purpose,
                    key_version=new_ver,
                    nonce_b64=new_nonce,
                    ciphertext_b64=new_cipher,
                )
                if roundtrip != plaintext:
                    raise AppError(
                        status_code=500,
                        code="CREDENTIAL_INTEGRITY_ERROR",
                        message="Re-encrypted credential failed verification round-trip",
                    )
                row.key_version = new_ver
                row.nonce_b64 = new_nonce
                row.ciphertext_b64 = new_cipher
                row.version = int(row.version) + 1
                row.updated_at = ts
                run.rotated_count = int(run.rotated_count) + 1
                run.verified_count = int(run.verified_count) + 1
                run.last_credential_id = row.credential_id
                run.updated_at = ts
            except AppError as exc:
                run.status = "failed"
                run.last_error = exc.code
                run.updated_at = ts
                record_actor_audit(
                    session,
                    actor,
                    action="credential_rotation",
                    outcome="failed",
                    request_id=request_id,
                    now=ts,
                    reason_code=f"{run.run_id}:{exc.code}",
                )
                session.commit()
                raise

        session.flush()
        remaining = _remaining(session, target_version)
        run.status = "completed" if remaining == 0 else "interrupted"
        run.updated_at = ts
        record_actor_audit(
            session,
            actor,
            action="credential_rotation",
            outcome="success" if remaining == 0 else "interrupted",
            request_id=request_id,
            now=ts,
            reason_code=f"{run.run_id}:{target_version}:{run.status}",
        )
        session.commit()
        return _serialize_rotation_run(run, remaining_count=remaining)


def get_rotation_run(
    engine: Engine,
    *,
    actor: SessionData,
    run_id: str,
) -> CredentialRotationRunData:
    """Inspect progress of a credential KEK rotation run (`admin:platform`)."""
    require_permission(actor, "admin:platform")
    with database_session(engine) as session:
        run = _rotation(session, run_id)
        return _serialize_rotation_run(
            run, remaining_count=_remaining(session, run.target_key_version)
        )
