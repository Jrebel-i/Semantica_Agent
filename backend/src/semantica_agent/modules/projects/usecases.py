"""Use cases for isolated project creation, resumable provisioning, archiving, and gating."""

from __future__ import annotations

import json
import re
from datetime import datetime
from itertools import batched
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import Engine, delete, insert, or_, select

from semantica_agent.config import Settings
from semantica_agent.core.envelope import as_utc, project_row
from semantica_agent.core.envelope import utc_now as _utc_now
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import begin_sqlite_write, database_session
from semantica_agent.modules.iam.authz import check_grant_bounds, require_permission
from semantica_agent.modules.iam.models import IamRole, IamUser
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _parse_permissions,
    audit_membership,
    lock_grant_actor,
    record_actor_audit,
)
from semantica_agent.modules.projects.models import Project, ProjectMember

from .pg_scope import register

ProjectType = Literal["warehouse", "knowledge_only"]
SqlDialect = Literal["Doris", "Presto"]
ProjectStatus = Literal["provisioning", "active", "init_failed", "archived"]

_STRICT_PROJECT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_RESERVED_PROJECT_IDS = frozenset({"platform", "system", "default", "admin", "all", "new"})


class InitialMemberInput(BaseModel):
    """Initial project membership assignment supplied when creating a project."""

    user_id: str = Field(min_length=1, max_length=64)
    role_id: str = Field(min_length=1, max_length=64)


StorageBackend = Literal["postgresql"]


class CreateProjectInput(BaseModel):
    """Payload for POST /api/v1/projects."""

    storage_backend: StorageBackend = "postgresql"
    id: str = Field(min_length=1, max_length=48)
    name: str = Field(min_length=1, max_length=128)
    description: str = Field(default="", max_length=500)
    type: ProjectType
    default_dialect: SqlDialect | None = None
    git_repo_url: str = Field(default="", max_length=512)
    dtb_pull_secret: str | None = Field(default=None, max_length=512)
    dtb_pull_configured: bool = False
    initial_members: list[InitialMemberInput] = Field(default_factory=list)


class UpdateProjectInput(BaseModel):
    """Payload for PATCH /api/v1/projects/{project_id}."""

    name: str | None = Field(default=None, min_length=1, max_length=128)
    description: str | None = Field(default=None, max_length=500)
    default_dialect: SqlDialect | None = None
    git_repo_url: str | None = Field(default=None, max_length=512)
    dtb_pull_secret: str | None = Field(default=None, max_length=512)
    status: Literal["active", "archived"] | None = None


class ProvisionStepState(BaseModel):
    """Per-step provisioning status for resumable project creation."""

    postgresql: Literal["pending", "done", "failed"] = "pending"


class ProjectItem(BaseModel):
    """Serialized project summary & isolation metadata."""

    project_id: str
    name: str
    description: str
    type: ProjectType
    default_dialect: SqlDialect | None = None
    git_repo_url: str
    dtb_pull_configured: bool
    storage_backend: StorageBackend
    status: ProjectStatus
    provision_state: ProvisionStepState
    last_error: str | None = None
    git_head: str | None = None
    b_table_count: int = 0
    members_version: int = 1
    created_at_utc: str
    updated_at_utc: str
    archived_at_utc: str | None = None


class ProjectMemberItem(BaseModel):
    """Serialized project member entry for RBAC management."""

    user_id: str
    username: str
    display_name: str
    role_id: str
    role_name: str
    user_status: str
    updated_at_utc: str


class ProjectMemberEntryInput(BaseModel):
    """Input entry inside PUT /api/v1/projects/{project_id}/members."""

    user_id: str = Field(min_length=1, max_length=64)
    role_id: str = Field(min_length=1, max_length=64)


class UpdateProjectMembersInput(BaseModel):
    """Optimistic-concurrency batch member replacement payload."""

    expected_version: int = Field(ge=1)
    members: list[ProjectMemberEntryInput] = Field(default_factory=list)


class ProjectMembersData(BaseModel):
    """Response payload for GET and PUT /api/v1/projects/{project_id}/members."""

    project_id: str
    members_version: int
    items: list[ProjectMemberItem]


class ProjectListData(BaseModel):
    """Response payload for GET /api/v1/projects."""

    items: list[ProjectItem]
    total: int


class WarehouseOverviewData(BaseModel):
    """Warehouse-only physical binding summary for active warehouse projects."""

    project_id: str
    project_type: Literal["warehouse"] = "warehouse"
    default_dialect: SqlDialect
    storage_backend: StorageBackend
    dtb_pull_configured: bool
    b_table_count: int
    git_head: str | None = None


def _format_utc(dt: datetime | None) -> str | None:
    return None if dt is None else as_utc(dt).isoformat().replace("+00:00", "Z")


def validate_strict_project_id(raw_id: str) -> str:
    """Validate project_id strictly without silent normalization (reject hyphens/uppercase)."""
    if not _STRICT_PROJECT_ID_PATTERN.fullmatch(raw_id):
        raise AppError.invalid(
            "PROJECT_INVALID_ID",
            "project id must match ^[a-z][a-z0-9_]{1,31}$ "
            "(lowercase letters, digits, underscores only; no silent normalization)",
        )
    if raw_id in _RESERVED_PROJECT_IDS:
        raise AppError.invalid("PROJECT_INVALID_ID", f"project id '{raw_id}' is reserved")
    return raw_id


def _parse_provision_state(raw: str) -> ProvisionStepState:
    try:
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            return ProvisionStepState.model_validate(loaded)
    except Exception:
        pass
    return ProvisionStepState()


def _serialize_project(row: Project) -> ProjectItem:
    return project_row(
        ProjectItem,
        row,
        type=row.project_type,
        provision_state=_parse_provision_state(row.provision_state_json),
        created_at_utc=_format_utc(row.created_at) or "",
        updated_at_utc=_format_utc(row.updated_at) or "",
        archived_at_utc=_format_utc(row.archived_at),
    )


def _record_project_audit(
    session,  # type: ignore[no-untyped-def]
    *,
    action: str,
    outcome: str,
    request_id: str,
    now: datetime,
    actor: SessionData,
    reason_code: str | None = None,
) -> None:
    project_id = reason_code.split(":", 1)[0] if reason_code else None
    record_actor_audit(
        session,
        actor,
        project_id=project_id,
        target_id=project_id,
        category="iam" if action == "project_members_updated" else "other",
        action=action,
        outcome=outcome,
        reason_code=reason_code,
        request_id=request_id,
        now=now,
    )


def require_platform_admin(actor: SessionData) -> None:
    """Enforce `admin:platform` permission for platform-level project mutations."""
    if actor.user.status != "active" or "admin:platform" not in actor.user.permissions:
        raise AppError.forbidden(
            "IAM_PERMISSION_DENIED",
            "Platform administrator permission (admin:platform) is required",
        )


def _missing_project(project_id: str) -> AppError:
    return AppError.not_found("NOT_FOUND", f"Project '{project_id}' not found")


def _visible_project(session, actor: SessionData, project_id: str) -> Project:
    if "admin:platform" in actor.user.permissions:
        return get_project_or_404(session, project_id)
    row = session.execute(
        select(Project, ProjectMember.user_id, IamRole.enabled)
        .outerjoin(
            ProjectMember,
            (ProjectMember.project_id == Project.project_id)
            & (ProjectMember.user_id == actor.user.user_id),
        )
        .outerjoin(IamRole, IamRole.role_id == ProjectMember.role_id)
        .where(Project.project_id == project_id)
    ).one_or_none()
    if row is None:
        raise _missing_project(project_id)
    project, member, enabled = row
    if member is None:
        raise AppError.forbidden(
            "IAM_PERMISSION_DENIED", f"User lacks access to project '{project_id}'"
        )
    if not enabled:
        raise AppError.forbidden(
            "IAM_PERMISSION_DENIED", f"Project membership role for '{project_id}' is disabled"
        )
    return project


def get_project_or_404(session, project_id: str, *, with_for_update: bool = False) -> Project:
    project = session.get(Project, project_id, with_for_update=with_for_update)
    if project is None:
        raise _missing_project(project_id)
    return project


def require_knowledge_project(session, project_id: str, *, require_writable: bool) -> Project:
    """Apply the shared knowledge-zone status rules after any zone-specific write lock."""
    project = get_project_or_404(session, project_id)
    if require_writable:
        if project.status == "archived":
            raise AppError.conflict(
                "PROJECT_ARCHIVED_READ_ONLY", f"Project '{project_id}' is archived and read-only"
            )
        if project.status != "active":
            raise AppError.conflict("PROJECT_NOT_ACTIVE", f"Project '{project_id}' is not active")
    return project


def require_project_access(
    engine: Engine,
    project_id: str | None,
    *,
    require_active_for_write: bool = False,
    require_warehouse: bool = False,
    allow_unregistered: bool = False,
) -> ProjectItem | None:
    """Verify registered project readiness, archive write guard, and warehouse gating."""
    if not project_id:
        return None
    with database_session(engine) as session:
        project = session.get(Project, project_id)
        if project is None:
            if allow_unregistered:
                return None
            raise _missing_project(project_id)
        _check_project_access(project, require_active_for_write, require_warehouse)
        return _serialize_project(project)


def _check_project_access(
    project: Project, require_active_for_write: bool, require_warehouse: bool = False
) -> None:
    project_id = project.project_id
    if project.status in {"provisioning", "init_failed"}:
        raise AppError.conflict(
            "PROJECT_NOT_READY", f"Project '{project_id}' is not ready (status={project.status})"
        )
    if require_active_for_write and project.status == "archived":
        raise AppError.conflict(
            "PROJECT_ARCHIVED", f"Project '{project_id}' is archived and rejects new writes"
        )
    if require_warehouse and project.project_type == "knowledge_only":
        raise AppError.forbidden(
            "PROJECT_WAREHOUSE_FEATURE_DISABLED",
            f"Pure knowledge project '{project_id}' disables warehouse bindings, "
            "mappings, physical exports, and SQL queries",
        )


def _requires_registration(engine: Engine, settings: Settings) -> bool:
    if engine.dialect.name == "postgresql":
        return True
    # Local SQLite supports project lifecycle tests only, without a search schema.
    if engine.dialect.name == "sqlite" and settings.app_env in {"development", "test"}:
        return False
    raise AppError.unavailable("PROJECT_PG_UNAVAILABLE", "当前环境未配置 PostgreSQL")


def _provision_project(
    engine: Engine,
    settings: Settings,
    *,
    project_id: str,
    actor: SessionData,
    request_id: str,
    is_retry: bool,
    now: datetime | None = None,
) -> ProjectItem:
    ts = _utc_now(now)
    with database_session(engine) as session:
        if is_retry:
            actor = lock_grant_actor(session, actor, "admin:platform", now=now)
        else:
            begin_sqlite_write(session)
        project = get_project_or_404(session, project_id, with_for_update=True)
        if is_retry and project.status == "archived":
            raise AppError.conflict(
                "PROJECT_ARCHIVED",
                f"Project '{project_id}' is archived; restore instead of provisioning",
            )
        if project.status not in ("provisioning", "init_failed"):
            return _serialize_project(project)
        state = _parse_provision_state(project.provision_state_json)
        project.updated_at = ts
        try:
            # Roll back a failed registration without releasing the project lock.
            if _requires_registration(engine, settings):
                with session.begin_nested():
                    register(session, project)
        except AppError as exc:
            state.postgresql = "failed"
            project.status = "init_failed"
            project.last_error = f"postgresql: {exc.code}"
            project.provision_state_json = state.model_dump_json()
            _record_project_audit(
                session,
                action="project_provision_failed",
                outcome="failed",
                request_id=request_id,
                now=ts,
                actor=actor,
                reason_code=f"{project_id}:{exc.code}",
            )
            session.commit()
            raise
        state.postgresql = "done"
        project.status = "active"
        project.provision_state_json = state.model_dump_json()
        project.last_error = None
        _record_project_audit(
            session,
            action="project_provision_resumed" if is_retry else "project_created",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor=actor,
            reason_code=project_id,
        )
        session.commit()
        return _serialize_project(project)


def _checked_members(session, members, *, initial=False):
    """Resolve in batches but report the first invalid entry in request order."""
    seen = set()
    for group in batched(members, 512):
        users = set(
            session.scalars(
                select(IamUser.user_id).where(
                    IamUser.user_id.in_([m.user_id for m in group]), IamUser.status != "disabled"
                )
            )
        )
        roles = {
            r.role_id: r
            for r in session.scalars(
                select(IamRole).where(
                    IamRole.role_id.in_({m.role_id for m in group}), IamRole.enabled.is_(True)
                )
            )
        }
        for member in group:
            uid, rid = member.user_id, member.role_id
            if uid in seen:
                message = (
                    f"Duplicate initial member '{uid}'"
                    if initial
                    else f"Duplicate member '{uid}' in request"
                )
            elif uid not in users:
                message = (
                    f"Initial member user '{uid}' not found or disabled"
                    if initial
                    else f"User '{uid}' does not exist or is disabled"
                )
            elif rid not in roles:
                message = (
                    f"Initial member role '{rid}' not found or disabled"
                    if initial
                    else f"Role '{rid}' does not exist or is disabled"
                )
            else:
                seen.add(uid)
                yield uid, roles[rid]
                continue
            raise AppError.invalid("VALIDATION_ERROR", message)


def _add_members(session, project_id, roles, ts):
    if roles:
        session.flush()  # A newly created project must exist before the foreign key check.
        session.execute(
            insert(ProjectMember),
            [
                dict(project_id=project_id, user_id=uid, role_id=rid, created_at=ts, updated_at=ts)
                for uid, rid in roles.items()
            ],
        )


def create_project(
    engine: Engine,
    payload: CreateProjectInput,
    *,
    actor: SessionData,
    request_id: str,
    settings: Settings,
    now: datetime | None = None,
) -> ProjectItem:
    """Create a `warehouse` or `knowledge_only` project with PostgreSQL search."""
    from semantica_agent.modules.credentials.usecases import save_project_dtb_pull_key_in_session

    require_platform_admin(actor)
    ts = _utc_now(now)
    project_id = validate_strict_project_id(payload.id)

    has_dtb_secret = payload.dtb_pull_secret is not None and payload.dtb_pull_secret != ""
    if payload.type == "knowledge_only":
        if payload.default_dialect is not None:
            raise AppError.invalid(
                "PROJECT_KNOWLEDGE_ONLY_DISALLOWS_WAREHOUSE_CONFIG",
                "Pure knowledge project must not specify default_dialect",
            )
        if has_dtb_secret or payload.dtb_pull_configured:
            raise AppError.invalid(
                "PROJECT_KNOWLEDGE_ONLY_DISALLOWS_DTB",
                "Pure knowledge project must not configure DTB pull credentials",
            )
        resolved_dialect: str | None = None
        dtb_configured = False
    else:
        resolved_dialect = payload.default_dialect or "Doris"
        dtb_configured = bool(has_dtb_secret or payload.dtb_pull_configured)

    _requires_registration(engine, settings)
    owner_token = f"own_{uuid4().hex}"
    with database_session(
        engine, "Database dependency unavailable while creating project"
    ) as session:
        actor = lock_grant_actor(session, actor, "admin:platform", now=now)
        if session.get(Project, project_id) is not None:
            raise AppError.conflict("PROJECT_ID_CONFLICT", f"Project '{project_id}' already exists")

        initial = {
            uid: role.role_id
            for uid, role in _checked_members(session, payload.initial_members, initial=True)
        }
        project = Project(
            project_id=project_id,
            name=payload.name.strip() or project_id,
            description=payload.description.strip(),
            project_type=payload.type,
            default_dialect=resolved_dialect,
            git_repo_url=payload.git_repo_url.strip(),
            dtb_pull_configured=dtb_configured,
            storage_backend=payload.storage_backend,
            status="provisioning",
            provision_state_json=ProvisionStepState().model_dump_json(),
            last_error=None,
            owner_token=owner_token,
            git_head=None,
            b_table_count=0,
            created_by=actor.user.user_id,
            created_at=ts,
            updated_at=ts,
            archived_at=None,
        )
        session.add(project)
        if payload.type == "warehouse" and has_dtb_secret and payload.dtb_pull_secret:
            save_project_dtb_pull_key_in_session(
                session,
                settings=settings,
                project=project,
                raw_secret=payload.dtb_pull_secret,
                actor=actor,
                request_id=request_id,
                ts=ts,
            )
        for uid, rid in initial.items():
            audit_membership(session, actor, request_id, ts, project_id, uid, None, rid)
        _add_members(session, project_id, initial, ts)
        session.commit()

    return _provision_project(
        engine,
        settings,
        project_id=project_id,
        actor=actor,
        request_id=request_id,
        is_retry=False,
        now=ts,
    )


def resume_project_provisioning(
    engine: Engine,
    settings: Settings,
    project_id: str,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ProjectItem:
    """Resume incomplete provisioning steps for an `init_failed` project."""
    require_platform_admin(actor)
    return _provision_project(
        engine,
        settings,
        project_id=project_id,
        actor=actor,
        request_id=request_id,
        is_retry=True,
        now=now,
    )


def list_projects(engine: Engine, *, actor: SessionData) -> ProjectListData:
    """Return projects visible to the authenticated user."""
    with database_session(
        engine, "Database dependency unavailable while listing projects"
    ) as session:
        stmt = select(Project).order_by(Project.created_at.desc(), Project.project_id.asc())
        if "admin:platform" not in actor.user.permissions:
            stmt = (
                stmt.join(ProjectMember, ProjectMember.project_id == Project.project_id)
                .join(IamRole, IamRole.role_id == ProjectMember.role_id)
                .where(ProjectMember.user_id == actor.user.user_id, IamRole.enabled.is_(True))
            )
        items = [_serialize_project(row) for row in session.scalars(stmt)]
        return ProjectListData(items=items, total=len(items))


def get_project_detail(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
) -> ProjectItem:
    """Fetch project details scoped by user authorization."""
    with database_session(engine) as session:
        return _serialize_project(_visible_project(session, actor, project_id))


def update_project(
    engine: Engine,
    project_id: str,
    payload: UpdateProjectInput,
    *,
    actor: SessionData,
    request_id: str,
    settings: Settings,
    now: datetime | None = None,
) -> ProjectItem:
    """Update project metadata or transition between `active` and `archived`."""
    from semantica_agent.modules.credentials.usecases import save_project_dtb_pull_key_in_session

    require_platform_admin(actor)
    ts = _utc_now(now)
    with database_session(engine) as session:
        actor = lock_grant_actor(session, actor, "admin:platform", now=now)
        project = get_project_or_404(session, project_id, with_for_update=True)

        has_dtb_secret = payload.dtb_pull_secret is not None and payload.dtb_pull_secret != ""
        if project.project_type == "knowledge_only":
            if payload.default_dialect is not None:
                raise AppError.invalid(
                    "PROJECT_KNOWLEDGE_ONLY_DISALLOWS_WAREHOUSE_CONFIG",
                    "Pure knowledge project must not configure default_dialect",
                )
            if has_dtb_secret:
                raise AppError.invalid(
                    "PROJECT_KNOWLEDGE_ONLY_DISALLOWS_DTB",
                    "Pure knowledge project must not configure DTB pull credentials",
                )

        if payload.status == "archived":
            if project.status in {"provisioning", "init_failed"}:
                raise AppError.conflict(
                    "PROJECT_NOT_READY", "Cannot archive a project before provisioning completes"
                )
            project.status = "archived"
            project.archived_at = ts
            _record_project_audit(
                session,
                action="project_archived",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor=actor,
                reason_code=project_id,
            )
        elif payload.status == "active" and project.status != "active":
            if project.status in {"provisioning", "init_failed"}:
                raise AppError.conflict(
                    "PROJECT_NOT_READY",
                    "Use provision retry endpoint to finish initializing failed project",
                )
            # Re-verify administrator/member authorizations and PostgreSQL registration on restore.
            admin = select(IamUser.user_id).where(
                IamUser.role_id == "admin", IamUser.status == "active"
            )
            if session.scalar(admin.limit(1)) is None:
                raise AppError.conflict(
                    "PROJECT_RESTORE_CHECK_FAILED",
                    "Cannot restore project without an active platform administrator",
                )
            invalid = session.scalar(
                select(ProjectMember.user_id)
                .outerjoin(IamUser, IamUser.user_id == ProjectMember.user_id)
                .outerjoin(IamRole, IamRole.role_id == ProjectMember.role_id)
                .where(
                    ProjectMember.project_id == project_id,
                    or_(
                        IamUser.user_id.is_(None),
                        IamUser.status == "disabled",
                        IamRole.enabled.is_not(True),
                    ),
                )
                .limit(1)
            )
            if invalid is not None:
                raise AppError.conflict(
                    "PROJECT_RESTORE_CHECK_FAILED",
                    f"Member '{invalid}' authorization is invalid for restore",
                )
            if _requires_registration(engine, settings):
                register(session, project, restore=True)
            project.status = "active"
            project.archived_at = None
            _record_project_audit(
                session,
                action="project_restored",
                outcome="success",
                request_id=request_id,
                now=ts,
                actor=actor,
                reason_code=project_id,
            )

        if payload.name is not None:
            stripped = payload.name.strip()
            if stripped:
                project.name = stripped
        if payload.description is not None:
            project.description = payload.description.strip()
        if payload.git_repo_url is not None:
            project.git_repo_url = payload.git_repo_url.strip()
        if project.project_type == "warehouse":
            if payload.default_dialect is not None:
                project.default_dialect = payload.default_dialect
            if has_dtb_secret and payload.dtb_pull_secret:
                save_project_dtb_pull_key_in_session(
                    session,
                    settings=settings,
                    project=project,
                    raw_secret=payload.dtb_pull_secret,
                    actor=actor,
                    request_id=request_id,
                    ts=ts,
                )

        project.updated_at = ts
        session.commit()
        return _serialize_project(project)


def get_warehouse_overview(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
) -> WarehouseOverviewData:
    """Return physical bindings for an active warehouse project; forbid knowledge-only projects."""
    with database_session(engine) as session:
        project = _visible_project(session, actor, project_id)
        _check_project_access(project, require_active_for_write=False, require_warehouse=True)
        return project_row(
            WarehouseOverviewData, project, default_dialect=project.default_dialect or "Doris"
        )


def _read_project_members(session, project_id: str) -> ProjectMembersData:
    # The outer join yields one version even for an empty membership. One
    # statement prevents a later write from pairing new members with an old version.
    rows = session.execute(
        select(
            Project.members_version,
            ProjectMember.user_id,
            ProjectMember.role_id,
            ProjectMember.updated_at,
            IamUser.username,
            IamUser.display_name,
            IamUser.status,
            IamRole.name,
        )
        .select_from(Project)
        .outerjoin(ProjectMember, ProjectMember.project_id == Project.project_id)
        .outerjoin(IamUser, IamUser.user_id == ProjectMember.user_id)
        .outerjoin(IamRole, IamRole.role_id == ProjectMember.role_id)
        .where(Project.project_id == project_id)
        .order_by(ProjectMember.user_id)
    ).all()
    if not rows:
        raise _missing_project(project_id)
    items = [
        ProjectMemberItem(
            user_id=uid,
            username=username if username is not None else uid,
            display_name=display if display is not None else uid,
            role_id=rid,
            role_name=name if name is not None else rid,
            user_status=status if status is not None else "unknown",
            updated_at_utc=_format_utc(updated) or "",
        )
        for _, uid, rid, updated, username, display, status, name in rows
        if uid is not None
    ]
    return ProjectMembersData(
        project_id=project_id, members_version=rows[0].members_version, items=items
    )


def list_project_members(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
) -> ProjectMembersData:
    """List current project members & optimistic lock version (`iam:grant_users`)."""
    require_permission(actor, "iam:grant_users", project_id=project_id)
    with database_session(engine) as session:
        return _read_project_members(session, project_id)


def update_project_members(
    engine: Engine,
    project_id: str,
    payload: UpdateProjectMembersInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ProjectMembersData:
    """Replace project memberships atomically with optimistic version & grant-bound checks."""
    require_permission(actor, "iam:grant_users", project_id=project_id)
    ts = _utc_now(now)
    with database_session(engine) as session:
        actor = lock_grant_actor(session, actor, "iam:grant_users", project_id=project_id, now=now)
        is_platform_admin = "admin:platform" in actor.user.permissions
        project = get_project_or_404(session, project_id, with_for_update=True)
        _check_project_access(project, require_active_for_write=True)

        if payload.expected_version != int(project.members_version):
            snapshot = _read_project_members(session, project_id)
            raise AppError.conflict(
                "CONFLICT",
                f"Project members version conflict: expected {payload.expected_version}, "
                f"current is {project.members_version}",
                data={
                    "current_version": int(project.members_version),
                    "current_members": [item.model_dump() for item in snapshot.items],
                },
            )

        project_members = ProjectMember.project_id == project_id
        existing_role_by_user = dict(
            session.execute(
                select(ProjectMember.user_id, ProjectMember.role_id).where(project_members)
            ).all()
        )

        updated_roles = {}
        for uid, role in _checked_members(session, payload.members):
            if not is_platform_admin and existing_role_by_user.get(uid) != role.role_id:
                check_grant_bounds(
                    actor,
                    target_user_id=uid,
                    target_role_permissions=_parse_permissions(role.permissions_json),
                    target_project_ids=[project_id],
                )
            updated_roles[uid] = role.role_id

        if not is_platform_admin:
            actor_perms = set(actor.user.permissions)
            removed_roles = {
                role for uid, role in existing_role_by_user.items() if uid not in updated_roles
            }
            for group in batched(removed_roles, 512):
                for perms in session.scalars(
                    select(IamRole.permissions_json).where(IamRole.role_id.in_(group))
                ):
                    if not set(_parse_permissions(perms)).issubset(actor_perms):
                        raise AppError.forbidden(
                            "IAM_PRIVILEGE_ESCALATION_DENIED",
                            "Non-admin project managers cannot remove members with higher "
                            "role permissions",
                        )

        for uid in sorted(existing_role_by_user.keys() | updated_roles.keys()):
            audit_membership(
                session,
                actor,
                request_id,
                ts,
                project_id,
                uid,
                existing_role_by_user.get(uid),
                updated_roles.get(uid),
            )
        session.execute(delete(ProjectMember).where(project_members))
        _add_members(session, project_id, updated_roles, ts)
        project.members_version = int(project.members_version) + 1
        project.updated_at = ts
        _record_project_audit(
            session,
            action="project_members_updated",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor=actor,
            reason_code=f"{project_id}:v{project.members_version}",
        )
        session.flush()
        result = _read_project_members(session, project_id)
        session.commit()
        return result
