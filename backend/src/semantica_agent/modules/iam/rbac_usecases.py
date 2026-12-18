"""Use cases for RBAC roles, user grants, last-admin protection, and permission checks."""

from __future__ import annotations

import json
import re
from datetime import datetime
from math import ceil
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import (
    PERMISSION_CATALOG,
    PermissionCatalogItem,
    check_grant_bounds,
    require_permission,
)
from semantica_agent.modules.iam.models import IamRole, IamUser
from semantica_agent.modules.iam.permissions import ALL_PERMISSIONS
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _parse_permissions,
    _record_audit,
    _utc_now,
    audit_membership,
    lock_membership_writes,
    revoke_user_sessions,
)
from semantica_agent.modules.projects.models import Project, ProjectMember

_ROLE_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_-]{1,47}$")
_VALID_PERMISSION_SET = frozenset(ALL_PERMISSIONS)


class RoleItem(BaseModel):
    """Serialized built-in or custom RBAC role."""

    role_id: str
    name: str
    description: str
    permissions: list[str]
    is_builtin: bool
    enabled: bool
    version: int
    updated_at_utc: str


class RoleListData(BaseModel):
    """Response payload for GET /api/v1/iam/roles."""

    items: list[RoleItem]
    permission_catalog: list[PermissionCatalogItem]


class CreateRoleInput(BaseModel):
    """Payload for POST /api/v1/iam/roles."""

    id: str = Field(min_length=2, max_length=48)
    name: str = Field(min_length=1, max_length=64)
    description: str = Field(default="", max_length=300)
    permissions: list[str] = Field(min_length=1)

    @field_validator("id", mode="before")
    @classmethod
    def _clean_id(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class UpdateRoleInput(BaseModel):
    """Payload for PUT /api/v1/iam/roles/{role_id}."""

    name: str | None = Field(default=None, min_length=1, max_length=64)
    description: str | None = Field(default=None, max_length=300)
    permissions: list[str] | None = None
    enabled: bool | None = None
    expected_version: int | None = Field(default=None, ge=1)


class IamUserItem(BaseModel):
    """Serialized IAM user summary for directory and approval workflows."""

    user_id: str
    username: str
    display_name: str
    auth_method: str
    status: str
    role_id: str
    role_name: str
    dingtalk_corp_id: str | None = None
    authorized_projects: list[str]
    created_at_utc: str
    updated_at_utc: str


class GrantUserAccessInput(BaseModel):
    """Payload for POST /api/v1/iam/dingtalk-grants."""

    user_id: str = Field(min_length=1, max_length=64)
    role_id: str = Field(min_length=1, max_length=64)
    authorized_projects: list[str] = Field(default_factory=list)
    expected_memberships: dict[str, str] | None = None
    expected_status: Literal["active", "disabled", "pending"] | None = None
    expected_role_id: str | None = None
    status: Literal["active", "disabled", "pending"] = "active"


class PermissionCheckData(BaseModel):
    """Canonical authorization verdict returned by GET /api/v1/auth/permissions/check."""

    allowed: bool
    permission: str
    project_id: str | None = None
    effective_permissions: list[str]
    reason: str


def _validate_permissions(raw_permissions: list[str]) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for code in raw_permissions:
        if code not in _VALID_PERMISSION_SET:
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message=f"Unknown permission code '{code}'",
            )
        if code not in seen:
            seen.add(code)
            ordered.append(code)
    order_idx = {code: idx for idx, code in enumerate(ALL_PERMISSIONS)}
    return sorted(ordered, key=lambda c: order_idx.get(c, 999))


def _serialize_role(role: IamRole) -> RoleItem:
    return RoleItem(
        role_id=role.role_id,
        name=role.name,
        description=role.description,
        permissions=_parse_permissions(role.permissions_json),
        is_builtin=bool(role.is_builtin),
        enabled=bool(role.enabled),
        version=int(role.version),
        updated_at_utc=_format_utc(role.updated_at),
    )


def _count_other_active_admins(
    session,  # type: ignore[no-untyped-def]
    *,
    exclude_user_id: str | None = None,
    role_override: tuple[str, list[str], bool] | None = None,
) -> int:
    """Count active users holding an enabled role with `admin:platform`."""
    roles = {r.role_id: r for r in session.scalars(select(IamRole)).all()}
    admin_role_ids: set[str] = set()
    for role_id, role in roles.items():
        if role_override is not None and role_override[0] == role_id:
            perms, enabled = role_override[1], role_override[2]
        else:
            perms, enabled = _parse_permissions(role.permissions_json), bool(role.enabled)
        if enabled and "admin:platform" in perms:
            admin_role_ids.add(role_id)

    if not admin_role_ids:
        return 0
    users = session.scalars(select(IamUser).where(IamUser.status == "active")).all()
    count = 0
    for u in users:
        if exclude_user_id and u.user_id == exclude_user_id:
            continue
        if u.role_id in admin_role_ids:
            count += 1
    return count


def list_roles(engine: Engine, *, actor: SessionData) -> RoleListData:
    """List built-in and custom roles alongside the canonical 9-permission catalog."""
    require_permission(actor, "iam:grant_users")
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        rows = list(
            session.scalars(
                select(IamRole).order_by(IamRole.is_builtin.desc(), IamRole.role_id.asc())
            ).all()
        )
    return RoleListData(
        items=[_serialize_role(row) for row in rows],
        permission_catalog=list(PERMISSION_CATALOG),
    )


def create_role(
    engine: Engine,
    payload: CreateRoleInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> RoleItem:
    """Create a custom RBAC role (`admin:platform` only)."""
    require_permission(actor, "admin:platform")
    if not _ROLE_ID_PATTERN.fullmatch(payload.id):
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="Role id must match ^[a-z][a-z0-9_-]{1,47}$",
        )
    permissions = _validate_permissions(payload.permissions)
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        if session.get(IamRole, payload.id) is not None:
            raise AppError(
                status_code=409,
                code="CONFLICT",
                message=f"Role '{payload.id}' already exists",
            )
        role = IamRole(
            role_id=payload.id,
            name=payload.name.strip() or payload.id,
            description=payload.description.strip(),
            permissions_json=json.dumps(permissions, ensure_ascii=False),
            is_builtin=False,
            enabled=True,
            version=1,
            created_at=ts,
            updated_at=ts,
        )
        session.add(role)
        _record_audit(
            session,
            action="role_created",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            target_id=payload.id,
            reason_code=payload.id,
        )
        session.commit()
        return _serialize_role(role)


def update_role(
    engine: Engine,
    role_id: str,
    payload: UpdateRoleInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> RoleItem:
    """Update role permissions or enabled flag while protecting built-in `admin` & last admin."""
    require_permission(actor, "admin:platform")
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        role = session.get(IamRole, role_id)
        if role is None:
            raise AppError(status_code=404, code="NOT_FOUND", message=f"Role '{role_id}' not found")

        if payload.expected_version is not None and payload.expected_version != role.version:
            raise AppError(
                status_code=409,
                code="CONFLICT",
                message=(
                    f"Role '{role_id}' version conflict: expected {payload.expected_version}, "
                    f"current is {role.version}"
                ),
                data={"current_version": role.version, "role": _serialize_role(role).model_dump()},
            )

        next_perms = (
            _validate_permissions(payload.permissions)
            if payload.permissions is not None
            else _parse_permissions(role.permissions_json)
        )
        next_enabled = payload.enabled if payload.enabled is not None else bool(role.enabled)

        if role_id == "admin":
            if "admin:platform" not in next_perms or not next_enabled:
                raise AppError(
                    status_code=409,
                    code="IAM_LAST_ADMIN_PROTECTED",
                    message="Built-in 'admin' role must remain enabled with 'admin:platform'",
                )

        if (
            _count_other_active_admins(
                session,
                role_override=(role_id, next_perms, next_enabled),
            )
            == 0
        ):
            raise AppError(
                status_code=409,
                code="IAM_LAST_ADMIN_PROTECTED",
                message=(
                    "Cannot disable or strip admin permissions from the last active platform admin"
                ),
            )

        if payload.name is not None and payload.name.strip():
            role.name = payload.name.strip()
        if payload.description is not None:
            role.description = payload.description.strip()
        role.permissions_json = json.dumps(next_perms, ensure_ascii=False)
        role.enabled = next_enabled
        role.version = int(role.version) + 1
        role.updated_at = ts
        _record_audit(
            session,
            action="role_updated",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            target_id=role_id,
            reason_code=role_id,
        )
        session.commit()
        return _serialize_role(role)


def list_users(
    engine: Engine,
    *,
    actor: SessionData,
    status: str | None = None,
    role_id: str | None = None,
    project_id: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> PaginatedData[IamUserItem]:
    """List paginated users with project/status filtering and non-admin scope isolation."""
    require_permission(actor, "iam:grant_users", project_id=project_id)
    is_platform_admin = "admin:platform" in actor.user.permissions
    managed_project_ids = {
        str(entry["project_id"])
        for entry in actor.authorized_projects
        if isinstance(entry.get("effective_permissions"), list)
        and "iam:grant_users" in entry["effective_permissions"]
    }

    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            users = list(
                session.scalars(
                    select(IamUser).order_by(IamUser.created_at.desc(), IamUser.username.asc())
                ).all()
            )
            roles = {r.role_id: r for r in session.scalars(select(IamRole)).all()}
            memberships = list(session.scalars(select(ProjectMember)).all())
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while querying users",
        ) from exc

    user_projects: dict[str, list[str]] = {}
    for m in memberships:
        user_projects.setdefault(m.user_id, []).append(m.project_id)
    for pid_list in user_projects.values():
        pid_list.sort()

    filtered: list[IamUserItem] = []
    q = search.strip().lower() if search and search.strip() else None
    for u in users:
        u_projects = user_projects.get(u.user_id, [])
        if not is_platform_admin:
            # Project managers with at least one grantable project may browse active/pending
            # directory candidates plus existing members of their managed projects, while
            # unrelated project memberships remain redacted via `visible_projects`.
            if not managed_project_ids:
                continue
            if u.status not in {"active", "pending"} and not (
                set(u_projects) & managed_project_ids
            ):
                continue
        if status and u.status != status:
            continue
        if role_id and u.role_id != role_id:
            continue
        if project_id and project_id not in u_projects:
            continue
        if q and q not in u.username.lower() and q not in u.display_name.lower():
            continue

        role_obj = roles.get(u.role_id)
        visible_projects = (
            u_projects
            if is_platform_admin
            else [pid for pid in u_projects if pid in managed_project_ids]
        )
        filtered.append(
            IamUserItem(
                user_id=u.user_id,
                username=u.username,
                display_name=u.display_name,
                auth_method=u.auth_method,
                status=u.status,
                role_id=u.role_id,
                role_name=role_obj.name if role_obj else u.role_id,
                dingtalk_corp_id=u.dingtalk_corp_id,
                authorized_projects=visible_projects,
                created_at_utc=_format_utc(u.created_at),
                updated_at_utc=_format_utc(u.updated_at),
            )
        )

    total = len(filtered)
    total_pages = ceil(total / page_size) if total > 0 else 0
    start = (page - 1) * page_size
    page_items = filtered[start : start + page_size]
    return PaginatedData(
        items=page_items,
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
    )


def grant_user_access(
    engine: Engine,
    payload: GrantUserAccessInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> IamUserItem:
    """Update a user's platform role, admission status, and authorized project scope."""
    ts = _utc_now(now)
    is_platform_admin = "admin:platform" in actor.user.permissions
    managed_project_ids = {
        str(entry["project_id"])
        for entry in actor.authorized_projects
        if isinstance(entry.get("effective_permissions"), list)
        and "iam:grant_users" in entry["effective_permissions"]
    }

    session_factory = create_session_factory(engine)
    target_projects = sorted(set(payload.authorized_projects))
    with session_factory() as session:
        lock_membership_writes(session)
        user = session.get(IamUser, payload.user_id)
        if user is None:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"User '{payload.user_id}' not found",
            )
        if user.status == "disabled" and not is_platform_admin:
            raise AppError(
                status_code=403,
                code="IAM_PERMISSION_DENIED",
                message="Only platform administrators can change revoked access",
            )
        role = session.get(IamRole, payload.role_id)
        if role is None or not role.enabled:
            raise AppError(
                status_code=422,
                code="VALIDATION_ERROR",
                message=f"Target role '{payload.role_id}' not found or disabled",
            )
        target_perms = _parse_permissions(role.permissions_json)

        check_grant_bounds(
            actor,
            target_user_id=user.user_id,
            target_role_permissions=target_perms,
            target_project_ids=target_projects,
        )

        for pid in target_projects:
            if session.get(Project, pid) is None:
                raise AppError(
                    status_code=422,
                    code="VALIDATION_ERROR",
                    message=f"Project '{pid}' does not exist",
                )

        # Both membership editors take lock_membership_writes before reading this set.
        existing_members = list(
            session.scalars(select(ProjectMember).where(ProjectMember.user_id == user.user_id))
        )
        existing_map = {m.project_id: m for m in existing_members}
        visible_memberships = {
            m.project_id: m.role_id
            for m in existing_members
            if is_platform_admin or m.project_id in managed_project_ids
        }
        if (
            payload.expected_memberships is not None
            and payload.expected_memberships != visible_memberships
            or payload.expected_status is not None
            and payload.expected_status != user.status
            or payload.expected_role_id is not None
            and payload.expected_role_id != user.role_id
        ):
            raise AppError(
                status_code=409,
                code="GRANT_CONFLICT",
                message="成员当前授权范围已变化，请刷新后重新确认",
            )

        # Protect the last active platform administrator from being demoted or disabled.
        current_role = session.get(IamRole, user.role_id)
        was_active_admin = (
            user.status == "active"
            and current_role is not None
            and current_role.enabled
            and "admin:platform" in _parse_permissions(current_role.permissions_json)
        )
        will_be_active_admin = payload.status == "active" and "admin:platform" in target_perms
        if was_active_admin and not will_be_active_admin:
            if _count_other_active_admins(session, exclude_user_id=user.user_id) == 0:
                raise AppError(
                    status_code=409,
                    code="IAM_LAST_ADMIN_PROTECTED",
                    message="Cannot demote or disable the last active platform administrator",
                )

        # Also invalidate sessions left by interrupted revocations before this upgrade.
        if payload.status != "active" or user.status != "active":
            revoke_user_sessions(
                session,
                user.user_id,
                reason="user_readmitted"
                if payload.status == "active"
                else f"user_{payload.status}",
                request_id=request_id,
                now=ts,
            )
        user.role_id = role.role_id
        user.status = payload.status
        user.updated_at = ts

        for pid in sorted(set(existing_map) | set(target_projects)):
            if not is_platform_admin and pid not in managed_project_ids:
                continue
            previous = existing_map[pid].role_id if pid in existing_map else None
            updated = (
                role.role_id if pid in target_projects and payload.status == "active" else None
            )
            if previous != updated:
                project = session.get(Project, pid, with_for_update=True)
                project.members_version += 1
                audit_membership(
                    session, actor, request_id, ts, pid, user.user_id, previous, updated
                )

        for pid, member_row in existing_map.items():
            if not is_platform_admin and pid not in managed_project_ids:
                continue
            if pid not in target_projects or payload.status in {"disabled", "pending"}:
                session.delete(member_row)
            else:
                member_row.role_id = role.role_id
                member_row.updated_at = ts

        if payload.status not in {"disabled", "pending"}:
            for pid in target_projects:
                if pid not in existing_map:
                    session.add(
                        ProjectMember(
                            project_id=pid,
                            user_id=user.user_id,
                            role_id=role.role_id,
                            created_at=ts,
                            updated_at=ts,
                        )
                    )

        _record_audit(
            session,
            action="user_grant_updated",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            target_id=user.user_id,
            reason_code=f"{user.user_id}:{role.role_id}:{payload.status}",
        )
        session.commit()

        final_projects = sorted(
            pid
            for pid in session.scalars(
                select(ProjectMember.project_id).where(ProjectMember.user_id == user.user_id)
            ).all()
            if is_platform_admin or pid in managed_project_ids
        )

    return IamUserItem(
        user_id=user.user_id,
        username=user.username,
        display_name=user.display_name,
        auth_method=user.auth_method,
        status=user.status,
        role_id=role.role_id,
        role_name=role.name,
        dingtalk_corp_id=user.dingtalk_corp_id,
        authorized_projects=final_projects,
        created_at_utc=_format_utc(user.created_at),
        updated_at_utc=_format_utc(user.updated_at),
    )


def check_user_permission(
    actor: SessionData,
    *,
    permission: str,
    project_id: str | None = None,
) -> PermissionCheckData:
    """Return canonical authorization verdict matching backend route enforcement."""
    try:
        effective = require_permission(actor, permission, project_id=project_id)
        return PermissionCheckData(
            allowed=True,
            permission=permission,
            project_id=project_id,
            effective_permissions=effective,
            reason="allowed",
        )
    except AppError as exc:
        if exc.status_code != 403:
            raise
        return PermissionCheckData(
            allowed=False,
            permission=permission,
            project_id=project_id,
            effective_permissions=[],
            reason=exc.message,
        )
