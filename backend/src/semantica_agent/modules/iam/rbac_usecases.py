"""Use cases for RBAC roles, user grants, last-admin protection, and permission checks."""

from __future__ import annotations

import json
import re
from datetime import datetime
from itertools import batched
from typing import Literal

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, Row, func, or_, select, update

from semantica_agent.core.envelope import PaginatedData, project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import database_session, read_snapshot
from semantica_agent.db.search import literal_page
from semantica_agent.modules.iam.authz import (
    PERMISSION_CATALOG,
    PermissionCatalogItem,
    check_grant_bounds,
    managed_projects,
    require_permission,
)
from semantica_agent.modules.iam.models import IamRole, IamUser
from semantica_agent.modules.iam.permissions import ALL_PERMISSIONS
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _parse_permissions,
    _utc_now,
    audit_membership,
    lock_grant_actor,
    record_actor_audit,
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

    _clean_id = field_validator("id", mode="before")(strip_text)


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
    seen: set[str] = set()
    for code in raw_permissions:
        if code not in _VALID_PERMISSION_SET:
            raise AppError.invalid("VALIDATION_ERROR", f"Unknown permission code '{code}'")
        seen.add(code)
    return [code for code in ALL_PERMISSIONS if code in seen]


def _serialize_role(role: IamRole) -> RoleItem:
    return project_row(
        RoleItem,
        role,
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
    admin_role_ids = set()
    for role in session.scalars(select(IamRole)):
        if role_override and role_override[0] == role.role_id:
            _, perms, enabled = role_override
        else:
            perms, enabled = _parse_permissions(role.permissions_json), role.enabled
        if enabled and "admin:platform" in perms:
            admin_role_ids.add(role.role_id)

    count = (
        select(func.count())
        .select_from(IamUser)
        .where(IamUser.status == "active", IamUser.role_id.in_(admin_role_ids))
    )
    if exclude_user_id:
        count = count.where(IamUser.user_id != exclude_user_id)
    return session.scalar(count)


def list_roles(engine: Engine, *, actor: SessionData) -> RoleListData:
    """List built-in and custom roles alongside the canonical 9-permission catalog."""
    require_permission(actor, "iam:grant_users")
    with database_session(engine) as session:
        rows = session.scalars(
            select(IamRole).order_by(IamRole.is_builtin.desc(), IamRole.role_id)
        ).all()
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
        raise AppError.invalid("VALIDATION_ERROR", "Role id must match ^[a-z][a-z0-9_-]{1,47}$")
    permissions = _validate_permissions(payload.permissions)
    ts = _utc_now(now)
    with database_session(engine) as session:
        actor = lock_grant_actor(session, actor, "admin:platform", now=now)
        if session.get(IamRole, payload.id) is not None:
            raise AppError.conflict("CONFLICT", f"Role '{payload.id}' already exists")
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
        record_actor_audit(
            session,
            actor,
            action="role_created",
            outcome="success",
            request_id=request_id,
            now=ts,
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
    with database_session(engine) as session:
        actor = lock_grant_actor(session, actor, "admin:platform", now=now)
        role = session.get(IamRole, role_id, with_for_update=True)
        if role is None:
            raise AppError.not_found("NOT_FOUND", f"Role '{role_id}' not found")

        if payload.expected_version is not None and payload.expected_version != role.version:
            raise AppError.conflict(
                "CONFLICT",
                f"Role '{role_id}' version conflict: expected {payload.expected_version}, "
                f"current is {role.version}",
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
                raise AppError.conflict(
                    "IAM_LAST_ADMIN_PROTECTED",
                    "Built-in 'admin' role must remain enabled with 'admin:platform'",
                )

        if (
            _count_other_active_admins(
                session,
                role_override=(role_id, next_perms, next_enabled),
            )
            == 0
        ):
            raise AppError.conflict(
                "IAM_LAST_ADMIN_PROTECTED",
                "Cannot disable or strip admin permissions from the last active platform admin",
            )

        if payload.name is not None and payload.name.strip():
            role.name = payload.name.strip()
        if payload.description is not None:
            role.description = payload.description.strip()
        role.permissions_json = json.dumps(next_perms, ensure_ascii=False)
        role.enabled = next_enabled
        role.version = int(role.version) + 1
        role.updated_at = ts
        record_actor_audit(
            session,
            actor,
            action="role_updated",
            outcome="success",
            request_id=request_id,
            now=ts,
            target_id=role_id,
            reason_code=role_id,
        )
        session.commit()
        return _serialize_role(role)


_DIRECTORY = select(
    IamUser.user_id,
    IamUser.username,
    IamUser.display_name,
    IamUser.auth_method,
    IamUser.status,
    IamUser.role_id,
    IamUser.dingtalk_corp_id,
    IamUser.created_at,
    IamUser.updated_at,
).order_by(IamUser.created_at.desc(), IamUser.username)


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
    visible = None if is_platform_admin else managed_projects(actor)
    if engine.dialect.name == "postgresql" and any(
        item and "\0" in item for item in (status, role_id, project_id)
    ):
        return PaginatedData.page_of([], 0, page, page_size)
    filters = []
    members = select(ProjectMember.user_id)
    if visible is not None:
        if not visible:
            return PaginatedData.page_of([], 0, page, page_size)
        filters.append(
            or_(
                IamUser.status.in_(("active", "pending")),
                IamUser.user_id.in_(members.where(ProjectMember.project_id.in_(visible))),
            )
        )
    if project_id:
        filters.append(IamUser.user_id.in_(members.where(ProjectMember.project_id == project_id)))
    if status:
        filters.append(IamUser.status == status)
    if role_id:
        filters.append(IamUser.role_id == role_id)

    start = (page - 1) * page_size
    q = (search or "").strip().lower()
    ordered = _DIRECTORY.where(*filters)
    with read_snapshot(engine, "Database dependency unavailable while querying users") as session:
        total, query = literal_page(
            session,
            ordered,
            IamUser.user_id,
            start,
            page_size,
            q,
            IamUser.username,
            IamUser.display_name,
        )
        items = []
        if start < total:
            rows = session.execute(
                query.add_columns(IamRole.name.label("role_name")).outerjoin(
                    IamRole, IamRole.role_id == IamUser.role_id
                )
            ).all()
            projects = {user.user_id: [] for user in rows}
            memberships = select(ProjectMember.user_id, ProjectMember.project_id).where(
                ProjectMember.user_id.in_(projects)
            )
            for uid, pid in session.execute(memberships):
                if visible is None or pid in visible:
                    projects[uid].append(pid)
            items = [_user_item(u, u.role_name, sorted(projects[u.user_id])) for u in rows]
    return PaginatedData.page_of(items, total, page, page_size)


def _user_item(user: IamUser | Row, role_name: str | None, projects: list[str]) -> IamUserItem:
    return project_row(
        IamUserItem,
        user,
        role_name=role_name if role_name is not None else user.role_id,
        authorized_projects=projects,
        created_at_utc=_format_utc(user.created_at),
        updated_at_utc=_format_utc(user.updated_at),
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
    require_permission(actor, "iam:grant_users")
    target_projects = set(payload.authorized_projects)
    with database_session(engine) as session:
        actor = lock_grant_actor(session, actor, "iam:grant_users", now=now)
        is_platform_admin = "admin:platform" in actor.user.permissions
        managed_project_ids = managed_projects(actor)
        user = session.get(IamUser, payload.user_id, with_for_update=True)
        if user is None:
            raise AppError.not_found("NOT_FOUND", f"User '{payload.user_id}' not found")
        if user.status == "disabled" and not is_platform_admin:
            raise AppError.forbidden(
                "IAM_PERMISSION_DENIED", "Only platform administrators can change revoked access"
            )
        role = session.get(IamRole, payload.role_id)
        if role is None or not role.enabled:
            raise AppError.invalid(
                "VALIDATION_ERROR", f"Target role '{payload.role_id}' not found or disabled"
            )
        target_perms = _parse_permissions(role.permissions_json)

        check_grant_bounds(
            actor,
            target_user_id=user.user_id,
            target_role_permissions=target_perms,
            target_project_ids=sorted(target_projects),
        )

        for group in batched(sorted(target_projects), 512):
            found = session.scalars(select(Project.project_id).where(Project.project_id.in_(group)))
            missing = set(group).difference(found)
            if missing:
                raise AppError.invalid(
                    "VALIDATION_ERROR", f"Project '{min(missing)}' does not exist"
                )

        # Both editors hold lock_membership_writes. Leave unmanageable memberships untouched.
        members = select(ProjectMember).where(ProjectMember.user_id == user.user_id)
        existing_map = {
            m.project_id: m
            for m in session.scalars(members)
            if is_platform_admin or m.project_id in managed_project_ids
        }
        visible_memberships = {pid: m.role_id for pid, m in existing_map.items()}
        if (
            payload.expected_memberships is not None
            and payload.expected_memberships != visible_memberships
            or payload.expected_status is not None
            and payload.expected_status != user.status
            or payload.expected_role_id is not None
            and payload.expected_role_id != user.role_id
        ):
            raise AppError.conflict("GRANT_CONFLICT", "成员当前授权范围已变化，请刷新后重新确认")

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
                raise AppError.conflict(
                    "IAM_LAST_ADMIN_PROTECTED",
                    "Cannot demote or disable the last active platform administrator",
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

        granted = target_projects if payload.status == "active" else set()
        changes = []
        for pid in sorted(existing_map.keys() | granted):
            old = existing_map.get(pid)
            previous = visible_memberships.get(pid)
            updated = role.role_id if pid in granted else None
            if updated != previous:
                changes.append(pid)
                audit_membership(
                    session, actor, request_id, ts, pid, user.user_id, previous, updated
                )
            if old is None:
                session.add(
                    ProjectMember(
                        project_id=pid,
                        user_id=user.user_id,
                        role_id=role.role_id,
                        created_at=ts,
                        updated_at=ts,
                    )
                )
            elif updated is None:
                session.delete(old)
            else:
                old.role_id = updated
                old.updated_at = ts
        for group in batched(changes, 512):
            session.execute(
                update(Project)
                .where(Project.project_id.in_(group))
                .values(members_version=Project.members_version + 1)
            )

        record_actor_audit(
            session,
            actor,
            action="user_grant_updated",
            outcome="success",
            request_id=request_id,
            now=ts,
            target_id=user.user_id,
            reason_code=f"{user.user_id}:{role.role_id}:{payload.status}",
        )
        session.commit()

    return _user_item(user, role.name, sorted(granted))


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
