"""Use cases and contracts for user-isolated personal Skills and encrypted env vars."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, load_only

from semantica_agent.config import Settings
from semantica_agent.core.envelope import as_utc, project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import (
    begin_read_snapshot,
    begin_sqlite_write,
    database_session,
)
from semantica_agent.modules.credentials.crypto import (
    decrypt_secret,
    encrypt_secret,
    mask_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _utc_now,
    record_actor_audit,
)
from semantica_agent.modules.workspace.models import PersonalEnvVar, PersonalSkill
from semantica_agent.modules.workspace.packaging import (
    RESERVED_ENV_NAMES,
    RESERVED_ENV_PREFIXES,
    ParsedSkillPackage,
    build_single_skill_md_entry,
    parse_uploaded_skill_package,
    validate_env_var_key,
    validate_skill_name,
)

ConflictStrategy = Literal["error", "overwrite", "rename"]


class SkillFileEntryModel(BaseModel):
    """Metadata and safe text preview of a single file inside a Skill package."""

    path: str
    size_bytes: int
    sha256: str
    is_text: bool
    preview_text: str | None = None


class PersonalSkillItem(BaseModel):
    """Persisted user-owned Skill returned to Personal Settings."""

    skill_id: str
    name: str
    description: str
    skill_md_content: str
    files: list[SkillFileEntryModel]
    file_count: int
    total_size_bytes: int
    source_type: str
    enabled: bool
    version: int
    content_sha256: str
    created_at_utc: str
    updated_at_utc: str


class PersonalSkillsListData(BaseModel):
    """Response payload for GET /api/v1/me/skills."""

    items: list[PersonalSkillItem]
    total: int


class CreatePersonalSkillInput(BaseModel):
    """Payload for POST /api/v1/me/skills."""

    name: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=500)
    content: str = Field(min_length=1)
    enabled: bool = True

    _normalize = field_validator("name", "description", mode="before")(strip_text)


class UpdatePersonalSkillInput(BaseModel):
    """Payload for PATCH /api/v1/me/skills/{skill_id}."""

    description: str | None = Field(default=None, max_length=500)
    content: str | None = Field(default=None, min_length=1)
    enabled: bool | None = None

    _normalize = field_validator("description", mode="before")(strip_text)


class DeletePersonalSkillData(BaseModel):
    """Response payload for DELETE /api/v1/me/skills/{skill_id}."""

    deleted: bool
    skill_id: str


class SkillUploadPreviewData(BaseModel):
    """Preview & conflict inspection metadata for an uploaded Skill package."""

    name: str
    description: str
    skill_md_content: str
    files: list[SkillFileEntryModel]
    total_size_bytes: int
    source_type: str
    content_sha256: str
    conflict: bool
    existing_skill_id: str | None = None
    existing_version: int | None = None
    suggested_rename: str


class UploadPersonalSkillData(BaseModel):
    """Response payload for POST /api/v1/me/skills/upload."""

    mode: Literal["preview", "saved"]
    preview: SkillUploadPreviewData
    skill: PersonalSkillItem | None = None


class PersonalEnvVarInputItem(BaseModel):
    """Single personal environment variable entry submitted to PUT /api/v1/me/env-vars."""

    key: str = Field(min_length=1, max_length=64)
    value: str | None = None
    secret: bool = False

    _normalize = field_validator("key", mode="before")(strip_text)


class PutPersonalEnvVarsInput(BaseModel):
    """Payload for PUT /api/v1/me/env-vars."""

    env_vars: list[PersonalEnvVarInputItem]
    expected_version: str | None = None


class PersonalEnvVarItem(BaseModel):
    """Persisted environment variable item (secrets NEVER return plaintext)."""

    env_var_id: str
    key: str
    secret: bool
    value: str | None = None
    masked_value: str | None = None
    has_value: bool
    updated_at_utc: str


class PersonalEnvVarsData(BaseModel):
    """Response payload for GET/PUT /api/v1/me/env-vars."""

    version: str
    items: list[PersonalEnvVarItem]
    total: int
    reserved_names: list[str]
    reserved_prefixes: list[str]


class RuntimeWorkspaceSnapshot(BaseModel):
    """Resolved runtime config per user for sandbox assembly verification (S03-A3/S10)."""

    user_id: str
    enabled_skills: list[PersonalSkillItem]
    env_vars: dict[str, str]


def _skill_to_item(row: PersonalSkill) -> PersonalSkillItem:
    return project_row(
        PersonalSkillItem,
        row,
        files=json.loads(row.files_json or "[]"),
        created_at_utc=_format_utc(row.created_at),
        updated_at_utc=_format_utc(row.updated_at),
    )


def _next_available_skill_name(base_name: str, taken: set[str]) -> str:
    idx = 2
    while True:
        suffix = f"-v{idx}"
        cand = base_name[: min(58, 64 - len(suffix))] + suffix
        if cand not in taken:
            return cand
        idx += 1


def list_personal_skills(
    engine: Engine,
    *,
    actor: SessionData,
) -> PersonalSkillsListData:
    """List personal skills belonging exclusively to `actor.user.user_id`."""
    require_permission(actor, "personal:workspace")
    with database_session(engine) as session:
        rows = session.scalars(
            select(PersonalSkill)
            .where(PersonalSkill.owner_user_id == actor.user.user_id)
            .order_by(PersonalSkill.updated_at.desc(), PersonalSkill.name.asc())
        ).all()
        items = [_skill_to_item(r) for r in rows]
        return PersonalSkillsListData(items=items, total=len(items))


def _workspace_audit(session, actor, request_id, ts, action, reason, *, target_id=None):
    record_actor_audit(
        session,
        actor,
        action=action,
        outcome="success",
        request_id=request_id,
        now=ts,
        reason_code=reason,
        target_id=target_id,
    )


def _inspect_skill(
    session: Session, uid: str, name: str, *, overwrite: bool = False
) -> tuple[PersonalSkill | None, str]:
    # Preview and rename only need metadata. Probe both indexed names in one round trip.
    first = _next_available_skill_name(name, set())
    owned = PersonalSkill.owner_user_id == uid
    query = (
        select(PersonalSkill)
        .options(load_only(PersonalSkill.name, PersonalSkill.version, PersonalSkill.created_at))
        .where(owned, PersonalSkill.name.in_((name, first)))
    )
    if overwrite and not begin_sqlite_write(session):
        query = query.with_for_update()
    found = {s.name: s for s in session.scalars(query)}
    if first in found:
        taken = set(session.scalars(select(PersonalSkill.name).where(owned)))
        first = _next_available_skill_name(name, taken)
    return found.get(name), first


def _name_conflict(existing: PersonalSkill, suggested: str, advice: str) -> AppError:
    return AppError.conflict(
        "SKILL_NAME_CONFLICT",
        f"Skill '{existing.name}' already exists; choose {advice}",
        data={
            "existing_skill_id": existing.skill_id,
            "existing_name": existing.name,
            "existing_version": existing.version,
            "suggested_rename": suggested,
        },
    )


def _save_skill(
    session: Session,
    actor: SessionData,
    request_id: str,
    ts: datetime,
    package: ParsedSkillPackage,
    name: str,
    enabled: bool,
    existing: PersonalSkill | None = None,
) -> PersonalSkillItem:
    if existing is None:
        row = PersonalSkill(
            skill_id=f"skl_{uuid4().hex[:14]}",
            owner_user_id=actor.user.user_id,
            name=name,
            version=1,
            created_at=ts,
        )
        session.add(row)
        action = (
            "personal_skill_created"
            if package.source_type == "online"
            else "personal_skill_uploaded"
        )
        reason = f"{row.skill_id}:{name}"
    else:
        row = existing
        row.version += 1
        action = "personal_skill_overwritten"
        reason = f"{row.skill_id}:v{row.version}"
    row.description = package.description
    row.skill_md_content = package.skill_md_content
    row.files_json = json.dumps([vars(f) for f in package.files], ensure_ascii=False)
    row.file_count = len(package.files)
    row.total_size_bytes = package.total_size_bytes
    row.source_type = package.source_type
    row.enabled = enabled
    row.content_sha256 = package.content_sha256
    row.updated_at = ts
    _workspace_audit(session, actor, request_id, ts, action, reason, target_id=row.skill_id)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()
        if existing is None:
            winner, suggested = _inspect_skill(session, actor.user.user_id, name)
            if winner:
                advice = (
                    "another name or overwrite"
                    if package.source_type == "online"
                    else "overwrite or rename"
                )
                raise _name_conflict(winner, suggested, advice) from None
        raise
    return _skill_to_item(row)


def create_personal_skill(
    engine: Engine,
    payload: CreatePersonalSkillInput,
    *,
    settings: Settings,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> PersonalSkillItem:
    """Create a new personal Skill online from `SKILL.md` text."""
    require_permission(actor, "personal:workspace")
    name = validate_skill_name(payload.name)
    entries, total_bytes, sha256 = build_single_skill_md_entry(
        payload.content, max_bytes=settings.skill_max_file_bytes
    )
    ts = _utc_now(now)
    package = ParsedSkillPackage(
        name=name,
        description=payload.description or f"Personal skill {name}",
        skill_md_content=payload.content,
        files=entries,
        total_size_bytes=total_bytes,
        source_type="online",
        content_sha256=sha256,
    )
    with database_session(engine) as session:
        return _save_skill(session, actor, request_id, ts, package, name, payload.enabled)


def upload_personal_skill_package(
    engine: Engine,
    settings: Settings,
    *,
    uploaded_items: list[tuple[str, bytes]],
    conflict_strategy: ConflictStrategy,
    expected_skill_id: str | None = None,
    expected_version: int | None = None,
    custom_name: str | None,
    preview_only: bool,
    enabled: bool,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> UploadPersonalSkillData:
    """Preview or persist uploaded single file, directory, or ZIP personal Skill package."""
    require_permission(actor, "personal:workspace")
    # Parse & security-check package BEFORE touching DB so failed overwrite leaves old intact.
    pkg = parse_uploaded_skill_package(
        uploaded_items,
        settings=settings,
        custom_name=custom_name if (conflict_strategy != "rename" and custom_name) else None,
    )
    ts = _utc_now(now)

    with database_session(engine) as session:
        uid = actor.user.user_id
        overwrite = not preview_only and conflict_strategy == "overwrite"
        existing, suggested = _inspect_skill(session, uid, pkg.name, overwrite=overwrite)
        if overwrite and (expected_skill_id is not None or expected_version is not None):
            if (
                existing is None
                or existing.skill_id != expected_skill_id
                or existing.version != expected_version
            ):
                raise AppError.conflict("SKILL_VERSION_CONFLICT", "Skill changed since preview")
        preview = project_row(
            SkillUploadPreviewData,
            pkg,
            files=[vars(f) for f in pkg.files],
            conflict=existing is not None,
            existing_skill_id=existing.skill_id if existing else None,
            existing_version=int(existing.version) if existing else None,
            suggested_rename=suggested,
        )
        if preview_only:
            return UploadPersonalSkillData(mode="preview", preview=preview, skill=None)

        if existing and conflict_strategy == "error":
            raise _name_conflict(existing, suggested, "overwrite or rename")

        target = pkg.name
        if conflict_strategy == "rename" and custom_name:
            target = validate_skill_name(custom_name)
            taken, alternative = _inspect_skill(session, uid, target)
            if taken:
                raise AppError.conflict(
                    "SKILL_NAME_CONFLICT",
                    f"Target skill name '{target}' is already in use",
                    data={
                        "existing_name": target,
                        "suggested_rename": alternative,
                    },
                )
        elif conflict_strategy == "rename" and existing:
            target = suggested
        saved = _save_skill(
            session,
            actor,
            request_id,
            ts,
            pkg,
            target,
            enabled,
            existing if overwrite else None,
        )
        return UploadPersonalSkillData(mode="saved", preview=preview, skill=saved)


def _owned_skill(session: Session, uid: str, skill_id: str) -> PersonalSkill:
    begin_sqlite_write(session)
    skill = session.scalar(
        select(PersonalSkill).filter_by(owner_user_id=uid, skill_id=skill_id).with_for_update()
    )
    if skill is None:
        raise AppError.not_found("SKILL_NOT_FOUND", f"Skill '{skill_id}' not found")
    return skill


def update_personal_skill(
    engine: Engine,
    skill_id: str,
    payload: UpdatePersonalSkillInput,
    *,
    settings: Settings,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> PersonalSkillItem:
    """Update a caller-owned Skill's `SKILL.md`, description, or `enabled` state."""
    require_permission(actor, "personal:workspace")
    ts = _utc_now(now)
    new_entries = None
    if payload.content is not None:
        new_entries, _, _ = build_single_skill_md_entry(
            payload.content, max_bytes=settings.skill_max_file_bytes
        )
    with database_session(engine) as session:
        skill = _owned_skill(session, actor.user.user_id, skill_id)
        if payload.description is not None:
            skill.description = payload.description
        if new_entries is not None:
            existing_files = [
                f
                for f in json.loads(skill.files_json or "[]")
                if isinstance(f, dict) and f.get("path") != "SKILL.md"
            ]
            merged_files = [vars(new_entries[0]), *existing_files]
            merged_files.sort(key=lambda item: str(item["path"]))
            skill.skill_md_content = payload.content
            skill.files_json = json.dumps(merged_files, ensure_ascii=False)
            skill.file_count = len(merged_files)
            skill.total_size_bytes = sum(int(item["size_bytes"]) for item in merged_files)
            skill.version = int(skill.version) + 1
            digest_material = "|".join(f"{item['path']}:{item['sha256']}" for item in merged_files)
            skill.content_sha256 = hashlib.sha256(digest_material.encode()).hexdigest()
        if payload.enabled is not None:
            skill.enabled = payload.enabled
        skill.updated_at = ts

        _workspace_audit(
            session,
            actor,
            request_id,
            ts,
            "personal_skill_updated",
            f"{skill.skill_id}:enabled={skill.enabled}:v{skill.version}",
            target_id=skill.skill_id,
        )
        session.commit()
        return _skill_to_item(skill)


def delete_personal_skill(
    engine: Engine,
    skill_id: str,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> DeletePersonalSkillData:
    """Delete a caller-owned personal Skill cleanly."""
    require_permission(actor, "personal:workspace")
    ts = _utc_now(now)
    with database_session(engine) as session:
        skill = _owned_skill(session, actor.user.user_id, skill_id)
        name = skill.name
        session.delete(skill)
        _workspace_audit(
            session,
            actor,
            request_id,
            ts,
            "personal_skill_deleted",
            f"{skill_id}:{name}",
            target_id=skill_id,
        )
        session.commit()
        return DeletePersonalSkillData(deleted=True, skill_id=skill_id)


def _env_rows(session: Session, uid: str):
    return session.scalars(
        select(PersonalEnvVar)
        .where(PersonalEnvVar.owner_user_id == uid)
        .order_by(PersonalEnvVar.key)
    )


def _env_version(rows: Iterable[PersonalEnvVar]) -> str:
    # Both callers consume the same key-ordered query, including for an empty set.
    digest = hashlib.sha256()
    for row in rows:
        value = row.ciphertext_b64 if row.is_secret else row.plain_value
        record = (row.env_var_id, row.key, row.is_secret, as_utc(row.updated_at).isoformat(), value)
        digest.update(json.dumps(record).encode())
    return digest.hexdigest()


def _env_vars_response(session: Session, uid: str) -> PersonalEnvVarsData:
    rows = _env_rows(session, uid).all()
    items = [
        PersonalEnvVarItem(
            env_var_id=r.env_var_id,
            key=r.key,
            secret=bool(r.is_secret),
            value=None if r.is_secret else (r.plain_value or ""),
            masked_value=r.masked_value if r.is_secret else None,
            has_value=bool(r.ciphertext_b64) if r.is_secret else (r.plain_value is not None),
            updated_at_utc=_format_utc(r.updated_at),
        )
        for r in rows
    ]
    return PersonalEnvVarsData(
        version=_env_version(rows),
        items=items,
        total=len(items),
        reserved_names=sorted(RESERVED_ENV_NAMES),
        reserved_prefixes=list(RESERVED_ENV_PREFIXES),
    )


def list_personal_env_vars(
    engine: Engine,
    *,
    actor: SessionData,
) -> PersonalEnvVarsData:
    """List caller's environment variables (secret values are ALWAYS masked/omitted)."""
    require_permission(actor, "personal:workspace")
    with database_session(engine) as session:
        return _env_vars_response(session, actor.user.user_id)


def put_personal_env_vars(
    engine: Engine,
    settings: Settings,
    payload: PutPersonalEnvVarsInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> PersonalEnvVarsData:
    """Replace caller's personal env vars while preserving unchanged encrypted secrets."""
    require_permission(actor, "personal:workspace")
    ts = _utc_now(now)

    # Validate keys & uniqueness BEFORE any DB writes
    seen_upper: set[str] = set()
    normalized_inputs: list[tuple[str, str | None, bool]] = []
    for entry in payload.env_vars:
        key = validate_env_var_key(entry.key)
        upper = key.upper()
        if upper in seen_upper:
            raise AppError.invalid(
                "ENV_VAR_DUPLICATE_KEY",
                f"Duplicate environment variable key '{key}'",
                data={"key": key},
            )
        seen_upper.add(upper)
        normalized_inputs.append((key, entry.value, bool(entry.secret)))

    with database_session(engine) as session:
        uid = actor.user.user_id
        # PUT replaces the whole set. Even an empty set needs a stable lock target.
        if not begin_sqlite_write(session):
            session.scalar(select(IamUser.user_id).where(IamUser.user_id == uid).with_for_update())
        by_key = {r.key: r for r in _env_rows(session, uid)}
        if payload.expected_version is not None and payload.expected_version != _env_version(
            by_key.values()
        ):
            raise AppError.conflict(
                "ENV_VARS_VERSION_CONFLICT", "Environment variables changed since read"
            )
        for key, raw_val, is_secret in normalized_inputs:
            row = by_key.pop(key, None)
            if is_secret and not raw_val:
                if not (
                    row
                    and row.is_secret
                    and row.key_version
                    and row.nonce_b64
                    and row.ciphertext_b64
                ):
                    raise AppError.invalid(
                        "ENV_VAR_VALUE_REQUIRED",
                        f"Secret variable '{key}' requires an initial non-empty value",
                        data={"key": key},
                    )
                row.updated_at = ts
                continue
            if row is None:
                row = PersonalEnvVar(
                    env_var_id=f"env_{uuid4().hex[:14]}", owner_user_id=uid, key=key, created_at=ts
                )
                session.add(row)
            row.is_secret = is_secret
            row.updated_at = ts
            if is_secret:
                row.plain_value = None
                row.key_version, row.nonce_b64, row.ciphertext_b64 = encrypt_secret(
                    raw_val,
                    settings=settings,
                    owner_type="user",
                    owner_id=uid,
                    purpose=f"personal_env:{key}",
                )
                row.masked_value = mask_secret(raw_val)
            else:
                row.plain_value = raw_val or ""
                row.masked_value = row.key_version = row.nonce_b64 = row.ciphertext_b64 = None
        for row in by_key.values():
            session.delete(row)
        _workspace_audit(
            session,
            actor,
            request_id,
            ts,
            "personal_env_vars_updated",
            f"{len(normalized_inputs)}_vars",
        )
        session.flush()
        result = _env_vars_response(session, uid)
        session.commit()
        return result


def get_user_workspace_runtime_snapshot(
    engine: Engine,
    settings: Settings,
    *,
    user_id: str,
) -> RuntimeWorkspaceSnapshot:
    """Resolve enabled Skills and decrypted env vars for a specific user sandbox session."""
    with database_session(engine) as session:
        begin_read_snapshot(session)
        skills = session.scalars(
            select(PersonalSkill)
            .where(
                PersonalSkill.owner_user_id == user_id,
                PersonalSkill.enabled.is_(True),
            )
            .order_by(PersonalSkill.name.asc())
        ).all()
        resolved_env: dict[str, str] = {}
        for row in _env_rows(session, user_id):
            if row.is_secret:
                if not row.key_version or not row.nonce_b64 or not row.ciphertext_b64:
                    continue
                resolved_env[row.key] = decrypt_secret(
                    settings=settings,
                    owner_type="user",
                    owner_id=user_id,
                    purpose=f"personal_env:{row.key}",
                    key_version=row.key_version,
                    nonce_b64=row.nonce_b64,
                    ciphertext_b64=row.ciphertext_b64,
                )
            else:
                resolved_env[row.key] = row.plain_value or ""

        return RuntimeWorkspaceSnapshot(
            user_id=user_id,
            enabled_skills=[_skill_to_item(s) for s in skills],
            env_vars=resolved_env,
        )
