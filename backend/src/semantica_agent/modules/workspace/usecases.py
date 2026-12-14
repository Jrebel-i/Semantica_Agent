"""Use cases and contracts for user-isolated personal Skills and encrypted env vars."""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select

from semantica_agent.config import Settings
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.crypto import (
    decrypt_secret,
    encrypt_secret,
    mask_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _record_audit,
    _utc_now,
)
from semantica_agent.modules.workspace.models import PersonalEnvVar, PersonalSkill
from semantica_agent.modules.workspace.packaging import (
    RESERVED_ENV_NAMES,
    RESERVED_ENV_PREFIXES,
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

    @field_validator("name", "description", mode="before")
    @classmethod
    def _strip_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class UpdatePersonalSkillInput(BaseModel):
    """Payload for PATCH /api/v1/me/skills/{skill_id}."""

    description: str | None = Field(default=None, max_length=500)
    content: str | None = Field(default=None, min_length=1)
    enabled: bool | None = None

    @field_validator("description", mode="before")
    @classmethod
    def _strip_desc(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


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

    @field_validator("key", mode="before")
    @classmethod
    def _strip_key(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class PutPersonalEnvVarsInput(BaseModel):
    """Payload for PUT /api/v1/me/env-vars."""

    env_vars: list[PersonalEnvVarInputItem]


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
    raw_files = json.loads(row.files_json or "[]")
    return PersonalSkillItem(
        skill_id=row.skill_id,
        name=row.name,
        description=row.description,
        skill_md_content=row.skill_md_content,
        files=[SkillFileEntryModel(**f) for f in raw_files],
        file_count=int(row.file_count),
        total_size_bytes=int(row.total_size_bytes),
        source_type=row.source_type,
        enabled=bool(row.enabled),
        version=int(row.version),
        content_sha256=row.content_sha256,
        created_at_utc=_format_utc(row.created_at),
        updated_at_utc=_format_utc(row.updated_at),
    )


def _next_available_skill_name(base_name: str, taken: set[str]) -> str:
    candidate_base = base_name[:58]
    idx = 2
    while True:
        cand = f"{candidate_base}-v{idx}"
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
    with create_session_factory(engine)() as session:
        rows = session.scalars(
            select(PersonalSkill)
            .where(PersonalSkill.owner_user_id == actor.user.user_id)
            .order_by(PersonalSkill.updated_at.desc(), PersonalSkill.name.asc())
        ).all()
        items = [_skill_to_item(r) for r in rows]
        return PersonalSkillsListData(items=items, total=len(items))


def create_personal_skill(
    engine: Engine,
    payload: CreatePersonalSkillInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> PersonalSkillItem:
    """Create a new personal Skill online from `SKILL.md` text."""
    require_permission(actor, "personal:workspace")
    name = validate_skill_name(payload.name)
    if not payload.content.strip():
        raise AppError(
            status_code=422,
            code="SKILL_INVALID_PACKAGE",
            message="SKILL.md content cannot be empty",
        )
    ts = _utc_now(now)
    entries, total_bytes, sha256 = build_single_skill_md_entry(payload.content)
    description = payload.description or f"Personal skill {name}"

    with create_session_factory(engine)() as session:
        taken_names = set(
            session.scalars(
                select(PersonalSkill.name).where(PersonalSkill.owner_user_id == actor.user.user_id)
            ).all()
        )
        existing = session.scalar(
            select(PersonalSkill).where(
                PersonalSkill.owner_user_id == actor.user.user_id,
                PersonalSkill.name == name,
            )
        )
        if existing is not None:
            raise AppError(
                status_code=409,
                code="SKILL_NAME_CONFLICT",
                message=f"Skill '{name}' already exists; choose another name or overwrite",
                data={
                    "existing_skill_id": existing.skill_id,
                    "existing_name": existing.name,
                    "existing_version": int(existing.version),
                    "suggested_rename": _next_available_skill_name(name, taken_names),
                },
            )

        row = PersonalSkill(
            skill_id=f"skl_{uuid4().hex[:14]}",
            owner_user_id=actor.user.user_id,
            name=name,
            description=description,
            skill_md_content=payload.content,
            files_json=json.dumps([asdict(e) for e in entries], ensure_ascii=False),
            file_count=len(entries),
            total_size_bytes=total_bytes,
            source_type="online",
            enabled=payload.enabled,
            version=1,
            content_sha256=sha256,
            created_at=ts,
            updated_at=ts,
        )
        session.add(row)
        _record_audit(
            session,
            action="personal_skill_created",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{row.skill_id}:{name}",
        )
        session.commit()
        session.refresh(row)
        return _skill_to_item(row)


def upload_personal_skill_package(
    engine: Engine,
    settings: Settings,
    *,
    uploaded_items: list[tuple[str, bytes]],
    conflict_strategy: ConflictStrategy,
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

    with create_session_factory(engine)() as session:
        taken_names = set(
            session.scalars(
                select(PersonalSkill.name).where(PersonalSkill.owner_user_id == actor.user.user_id)
            ).all()
        )
        existing = session.scalar(
            select(PersonalSkill).where(
                PersonalSkill.owner_user_id == actor.user.user_id,
                PersonalSkill.name == pkg.name,
            )
        )
        suggested = _next_available_skill_name(pkg.name, taken_names)
        preview = SkillUploadPreviewData(
            name=pkg.name,
            description=pkg.description,
            skill_md_content=pkg.skill_md_content,
            files=[SkillFileEntryModel(**asdict(f)) for f in pkg.files],
            total_size_bytes=pkg.total_size_bytes,
            source_type=pkg.source_type,
            content_sha256=pkg.content_sha256,
            conflict=existing is not None,
            existing_skill_id=existing.skill_id if existing else None,
            existing_version=int(existing.version) if existing else None,
            suggested_rename=suggested,
        )
        if preview_only:
            return UploadPersonalSkillData(mode="preview", preview=preview, skill=None)

        files_json = json.dumps([asdict(f) for f in pkg.files], ensure_ascii=False)
        target_name = pkg.name

        if existing is not None:
            if conflict_strategy == "error":
                raise AppError(
                    status_code=409,
                    code="SKILL_NAME_CONFLICT",
                    message=(f"Skill '{pkg.name}' already exists; choose overwrite or rename"),
                    data={
                        "existing_skill_id": existing.skill_id,
                        "existing_name": existing.name,
                        "existing_version": int(existing.version),
                        "suggested_rename": suggested,
                    },
                )
            if conflict_strategy == "overwrite":
                existing.description = pkg.description
                existing.skill_md_content = pkg.skill_md_content
                existing.files_json = files_json
                existing.file_count = len(pkg.files)
                existing.total_size_bytes = pkg.total_size_bytes
                existing.source_type = pkg.source_type
                existing.enabled = enabled
                existing.version = int(existing.version) + 1
                existing.content_sha256 = pkg.content_sha256
                existing.updated_at = ts
                _record_audit(
                    session,
                    action="personal_skill_overwritten",
                    outcome="success",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code=f"{existing.skill_id}:v{existing.version}",
                )
                session.commit()
                session.refresh(existing)
                return UploadPersonalSkillData(
                    mode="saved", preview=preview, skill=_skill_to_item(existing)
                )

            # conflict_strategy == "rename"
            target_name = validate_skill_name(custom_name) if custom_name else suggested
            if target_name in taken_names:
                raise AppError(
                    status_code=409,
                    code="SKILL_NAME_CONFLICT",
                    message=f"Target skill name '{target_name}' is already in use",
                    data={
                        "existing_name": target_name,
                        "suggested_rename": _next_available_skill_name(target_name, taken_names),
                    },
                )
        elif conflict_strategy == "rename" and custom_name:
            target_name = validate_skill_name(custom_name)
            if target_name in taken_names:
                raise AppError(
                    status_code=409,
                    code="SKILL_NAME_CONFLICT",
                    message=f"Target skill name '{target_name}' is already in use",
                    data={
                        "existing_name": target_name,
                        "suggested_rename": _next_available_skill_name(target_name, taken_names),
                    },
                )

        row = PersonalSkill(
            skill_id=f"skl_{uuid4().hex[:14]}",
            owner_user_id=actor.user.user_id,
            name=target_name,
            description=pkg.description,
            skill_md_content=pkg.skill_md_content,
            files_json=files_json,
            file_count=len(pkg.files),
            total_size_bytes=pkg.total_size_bytes,
            source_type=pkg.source_type,
            enabled=enabled,
            version=1,
            content_sha256=pkg.content_sha256,
            created_at=ts,
            updated_at=ts,
        )
        session.add(row)
        _record_audit(
            session,
            action="personal_skill_uploaded",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{row.skill_id}:{target_name}",
        )
        session.commit()
        session.refresh(row)
        return UploadPersonalSkillData(mode="saved", preview=preview, skill=_skill_to_item(row))


def update_personal_skill(
    engine: Engine,
    skill_id: str,
    payload: UpdatePersonalSkillInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> PersonalSkillItem:
    """Update a caller-owned Skill's `SKILL.md`, description, or `enabled` state."""
    require_permission(actor, "personal:workspace")
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        skill = session.get(PersonalSkill, skill_id)
        if skill is None or skill.owner_user_id != actor.user.user_id:
            raise AppError(
                status_code=404,
                code="SKILL_NOT_FOUND",
                message=f"Skill '{skill_id}' not found",
            )
        if payload.description is not None:
            skill.description = payload.description
        if payload.content is not None:
            if not payload.content.strip():
                raise AppError(
                    status_code=422,
                    code="SKILL_INVALID_PACKAGE",
                    message="SKILL.md content cannot be empty",
                )
            existing_files = [
                f
                for f in json.loads(skill.files_json or "[]")
                if isinstance(f, dict) and f.get("path") != "SKILL.md"
            ]
            new_entries, _, _ = build_single_skill_md_entry(payload.content)
            merged_files = [asdict(new_entries[0]), *existing_files]
            merged_files.sort(key=lambda item: str(item["path"]))
            skill.skill_md_content = payload.content
            skill.files_json = json.dumps(merged_files, ensure_ascii=False)
            skill.file_count = len(merged_files)
            skill.total_size_bytes = sum(int(item["size_bytes"]) for item in merged_files)
            skill.version = int(skill.version) + 1
            digest_material = "|".join(f"{item['path']}:{item['sha256']}" for item in merged_files)
            skill.content_sha256 = hashlib_sha256_str(digest_material)
        if payload.enabled is not None:
            skill.enabled = payload.enabled
        skill.updated_at = ts

        _record_audit(
            session,
            action="personal_skill_updated",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{skill.skill_id}:enabled={skill.enabled}:v{skill.version}",
        )
        session.commit()
        session.refresh(skill)
        return _skill_to_item(skill)


def hashlib_sha256_str(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode("utf-8")).hexdigest()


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
    with create_session_factory(engine)() as session:
        skill = session.get(PersonalSkill, skill_id)
        if skill is None or skill.owner_user_id != actor.user.user_id:
            raise AppError(
                status_code=404,
                code="SKILL_NOT_FOUND",
                message=f"Skill '{skill_id}' not found",
            )
        name = skill.name
        session.delete(skill)
        _record_audit(
            session,
            action="personal_skill_deleted",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{skill_id}:{name}",
        )
        session.commit()
        return DeletePersonalSkillData(deleted=True, skill_id=skill_id)


def _env_vars_response(rows: list[PersonalEnvVar]) -> PersonalEnvVarsData:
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
    with create_session_factory(engine)() as session:
        rows = session.scalars(
            select(PersonalEnvVar)
            .where(PersonalEnvVar.owner_user_id == actor.user.user_id)
            .order_by(PersonalEnvVar.key.asc())
        ).all()
        return _env_vars_response(list(rows))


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
            raise AppError(
                status_code=422,
                code="ENV_VAR_DUPLICATE_KEY",
                message=f"Duplicate environment variable key '{key}'",
                data={"key": key},
            )
        seen_upper.add(upper)
        normalized_inputs.append((key, entry.value, bool(entry.secret)))

    with create_session_factory(engine)() as session:
        existing_rows = session.scalars(
            select(PersonalEnvVar).where(PersonalEnvVar.owner_user_id == actor.user.user_id)
        ).all()
        existing_by_key = {r.key: r for r in existing_rows}

        staged: list[PersonalEnvVar] = []
        for key, raw_val, is_secret in normalized_inputs:
            if is_secret:
                if raw_val is not None and raw_val != "":
                    key_ver, nonce_b64, cipher_b64 = encrypt_secret(
                        raw_val,
                        settings=settings,
                        owner_type="user",
                        owner_id=actor.user.user_id,
                        purpose=f"personal_env:{key}",
                    )
                    masked = mask_secret(raw_val)
                else:
                    prev = existing_by_key.get(key)
                    if (
                        prev is None
                        or not prev.is_secret
                        or not prev.key_version
                        or not prev.nonce_b64
                        or not prev.ciphertext_b64
                    ):
                        raise AppError(
                            status_code=422,
                            code="ENV_VAR_VALUE_REQUIRED",
                            message=f"Secret variable '{key}' requires an initial non-empty value",
                            data={"key": key},
                        )
                    key_ver = prev.key_version
                    nonce_b64 = prev.nonce_b64
                    cipher_b64 = prev.ciphertext_b64
                    masked = prev.masked_value
                staged.append(
                    PersonalEnvVar(
                        env_var_id=existing_by_key[key].env_var_id
                        if key in existing_by_key
                        else f"env_{uuid4().hex[:14]}",
                        owner_user_id=actor.user.user_id,
                        key=key,
                        is_secret=True,
                        plain_value=None,
                        masked_value=masked,
                        key_version=key_ver,
                        nonce_b64=nonce_b64,
                        ciphertext_b64=cipher_b64,
                        created_at=existing_by_key[key].created_at
                        if key in existing_by_key
                        else ts,
                        updated_at=ts,
                    )
                )
            else:
                staged.append(
                    PersonalEnvVar(
                        env_var_id=existing_by_key[key].env_var_id
                        if key in existing_by_key
                        else f"env_{uuid4().hex[:14]}",
                        owner_user_id=actor.user.user_id,
                        key=key,
                        is_secret=False,
                        plain_value=raw_val or "",
                        masked_value=None,
                        key_version=None,
                        nonce_b64=None,
                        ciphertext_b64=None,
                        created_at=existing_by_key[key].created_at
                        if key in existing_by_key
                        else ts,
                        updated_at=ts,
                    )
                )

        for row in existing_rows:
            session.delete(row)
        session.flush()
        for new_row in staged:
            session.add(new_row)

        _record_audit(
            session,
            action="personal_env_vars_updated",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{len(staged)}_vars",
        )
        session.commit()

        saved_rows = session.scalars(
            select(PersonalEnvVar)
            .where(PersonalEnvVar.owner_user_id == actor.user.user_id)
            .order_by(PersonalEnvVar.key.asc())
        ).all()
        return _env_vars_response(list(saved_rows))


def get_user_workspace_runtime_snapshot(
    engine: Engine,
    settings: Settings,
    *,
    user_id: str,
) -> RuntimeWorkspaceSnapshot:
    """Resolve enabled Skills and decrypted env vars for a specific user sandbox session."""
    with create_session_factory(engine)() as session:
        skills = session.scalars(
            select(PersonalSkill)
            .where(
                PersonalSkill.owner_user_id == user_id,
                PersonalSkill.enabled.is_(True),
            )
            .order_by(PersonalSkill.name.asc())
        ).all()
        env_rows = session.scalars(
            select(PersonalEnvVar)
            .where(PersonalEnvVar.owner_user_id == user_id)
            .order_by(PersonalEnvVar.key.asc())
        ).all()

        resolved_env: dict[str, str] = {}
        for row in env_rows:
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
