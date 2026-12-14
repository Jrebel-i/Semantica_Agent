"""Use cases for isolated project creation, resumable provisioning, archiving, and gating."""

from __future__ import annotations

import json
import logging
import re
from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import Engine, select
from sqlalchemy.exc import SQLAlchemyError

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.models import AuthAuditLog, IamRole, IamUser
from semantica_agent.modules.iam.usecases import SessionData
from semantica_agent.modules.projects.models import Project, ProjectMember
from semantica_agent.modules.projects.provisioner import (
    DatabaseBackedStorageProvisioner,
    ProjectStorageProvisioner,
)

logger = logging.getLogger("semantica_agent.projects")

ProjectType = Literal["warehouse", "knowledge_only"]
SqlDialect = Literal["Doris", "Presto"]
ProjectStatus = Literal["provisioning", "active", "init_failed", "archived"]

_STRICT_PROJECT_ID_PATTERN = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
_RESERVED_PROJECT_IDS = frozenset({"platform", "system", "default", "neo4j", "admin", "all", "new"})


class InitialMemberInput(BaseModel):
    """Initial project membership assignment supplied when creating a project."""

    user_id: str = Field(min_length=1, max_length=64)
    role_id: str = Field(min_length=1, max_length=64)


class CreateProjectInput(BaseModel):
    """Payload for POST /api/v1/projects."""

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

    graph_db: Literal["pending", "done", "failed"] = "pending"
    vector_collection: Literal["pending", "done", "failed"] = "pending"


class ProjectItem(BaseModel):
    """Serialized project summary & isolation metadata."""

    project_id: str
    name: str
    description: str
    type: ProjectType
    default_dialect: SqlDialect | None = None
    git_repo_url: str
    dtb_pull_configured: bool
    neo4j_db: str
    milvus_collection: str
    status: ProjectStatus
    provision_state: ProvisionStepState
    last_error: str | None = None
    git_head: str | None = None
    b_table_count: int = 0
    created_at_utc: str
    updated_at_utc: str
    archived_at_utc: str | None = None


class ProjectListData(BaseModel):
    """Response payload for GET /api/v1/projects."""

    items: list[ProjectItem]
    total: int


class WarehouseOverviewData(BaseModel):
    """Warehouse-only physical binding summary for active warehouse projects."""

    project_id: str
    project_type: Literal["warehouse"] = "warehouse"
    default_dialect: SqlDialect
    neo4j_db: str
    milvus_collection: str
    dtb_pull_configured: bool
    b_table_count: int
    git_head: str | None = None


def _utc_now(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(UTC)
    if now.tzinfo is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def _format_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    val = dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return val.astimezone(UTC).isoformat().replace("+00:00", "Z")


def validate_strict_project_id(raw_id: str) -> str:
    """Validate project_id strictly without silent normalization (reject hyphens/uppercase)."""
    if not _STRICT_PROJECT_ID_PATTERN.fullmatch(raw_id):
        raise AppError(
            status_code=422,
            code="PROJECT_INVALID_ID",
            message=(
                "project id must match ^[a-z][a-z0-9_]{1,31}$ "
                "(lowercase letters, digits, underscores only; no silent normalization)"
            ),
        )
    if raw_id in _RESERVED_PROJECT_IDS:
        raise AppError(
            status_code=422,
            code="PROJECT_INVALID_ID",
            message=f"project id '{raw_id}' is reserved",
        )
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
    return ProjectItem(
        project_id=row.project_id,
        name=row.name,
        description=row.description,
        type=row.project_type,  # type: ignore[arg-type]
        default_dialect=row.default_dialect,  # type: ignore[arg-type]
        git_repo_url=row.git_repo_url,
        dtb_pull_configured=bool(row.dtb_pull_configured),
        neo4j_db=row.neo4j_db,
        milvus_collection=row.milvus_collection,
        status=row.status,  # type: ignore[arg-type]
        provision_state=_parse_provision_state(row.provision_state_json),
        last_error=row.last_error,
        git_head=row.git_head,
        b_table_count=int(row.b_table_count),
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
    session.add(
        AuthAuditLog(
            audit_id=f"aud_{uuid4().hex[:12]}",
            action=action,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            outcome=outcome,
            reason_code=reason_code,
            request_id=request_id,
            created_at=now,
        )
    )


def require_platform_admin(actor: SessionData) -> None:
    """Enforce `admin:platform` permission for platform-level project mutations."""
    if actor.user.status != "active" or "admin:platform" not in actor.user.permissions:
        raise AppError(
            status_code=403,
            code="IAM_PERMISSION_DENIED",
            message="Platform administrator permission (admin:platform) is required",
        )


def _require_project_visibility(session, actor: SessionData, project_id: str) -> None:
    if "admin:platform" in actor.user.permissions or "iam:grant_users" in actor.user.permissions:
        return
    member = session.get(ProjectMember, (project_id, actor.user.user_id))
    if member is None:
        raise AppError(
            status_code=403,
            code="IAM_PERMISSION_DENIED",
            message=f"User lacks access to project '{project_id}'",
        )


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
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        project = session.get(Project, project_id)
        if project is None:
            if allow_unregistered:
                return None
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Project '{project_id}' not found",
            )
        if project.status in {"provisioning", "init_failed"}:
            raise AppError(
                status_code=409,
                code="PROJECT_NOT_READY",
                message=f"Project '{project_id}' is not ready (status={project.status})",
            )
        if require_active_for_write and project.status == "archived":
            raise AppError(
                status_code=409,
                code="PROJECT_ARCHIVED",
                message=f"Project '{project_id}' is archived and rejects new writes",
            )
        if require_warehouse and project.project_type == "knowledge_only":
            raise AppError(
                status_code=403,
                code="PROJECT_WAREHOUSE_FEATURE_DISABLED",
                message=(
                    f"Pure knowledge project '{project_id}' disables warehouse bindings, "
                    "mappings, physical exports, and SQL queries"
                ),
            )
        return _serialize_project(project)


def _execute_provisioning_steps(
    engine: Engine,
    provisioner: ProjectStorageProvisioner,
    *,
    project_id: str,
    actor: SessionData,
    request_id: str,
    is_retry: bool,
    now: datetime | None = None,
) -> ProjectItem:
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Project '{project_id}' not found",
            )
        state = _parse_provision_state(project.provision_state_json)
        neo4j_db = project.neo4j_db
        milvus_collection = project.milvus_collection
        owner_token = project.owner_token

    steps: list[tuple[Literal["graph_db", "vector_collection"], str]] = [
        ("graph_db", neo4j_db),
        ("vector_collection", milvus_collection),
    ]

    for step_key, resource_name in steps:
        current_step_status = getattr(state, step_key)
        if current_step_status == "done":
            continue
        try:
            if step_key == "graph_db":
                provisioner.provision_graph_db(
                    resource_name,
                    project_id=project_id,
                    owner_token=owner_token,
                )
            else:
                provisioner.provision_vector_collection(
                    resource_name,
                    project_id=project_id,
                    owner_token=owner_token,
                )
            setattr(state, step_key, "done")
            with session_factory() as session:
                project = session.get(Project, project_id)
                if project is not None:
                    project.provision_state_json = state.model_dump_json()
                    project.updated_at = ts
                    session.commit()
        except AppError as exc:
            setattr(state, step_key, "failed")
            with session_factory() as session:
                project = session.get(Project, project_id)
                if project is not None:
                    project.status = "init_failed"
                    project.provision_state_json = state.model_dump_json()
                    project.last_error = f"{step_key}: {exc.code}"
                    project.updated_at = ts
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
        except Exception as exc:
            setattr(state, step_key, "failed")
            safe_err = f"{step_key}: {type(exc).__name__}"
            logger.warning(
                "Project %s provisioning step %s failed (%s)", project_id, step_key, safe_err
            )
            with session_factory() as session:
                project = session.get(Project, project_id)
                if project is not None:
                    project.status = "init_failed"
                    project.provision_state_json = state.model_dump_json()
                    project.last_error = safe_err
                    project.updated_at = ts
                    _record_project_audit(
                        session,
                        action="project_provision_failed",
                        outcome="failed",
                        request_id=request_id,
                        now=ts,
                        actor=actor,
                        reason_code=f"{project_id}:PROVISION_FAILED",
                    )
                    session.commit()
            raise AppError(
                status_code=502,
                code="PROJECT_PROVISION_FAILED",
                message=(
                    f"Project '{project_id}' initialization failed at step '{step_key}'; "
                    "retry with the same project_id to resume remaining steps"
                ),
            ) from exc

    with session_factory() as session:
        project = session.get(Project, project_id)
        assert project is not None
        project.status = "active"
        project.provision_state_json = state.model_dump_json()
        project.last_error = None
        project.updated_at = ts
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


def create_project(
    engine: Engine,
    provisioner: ProjectStorageProvisioner | None,
    payload: CreateProjectInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ProjectItem:
    """Create a `warehouse` or `knowledge_only` project with isolated store bindings."""
    require_platform_admin(actor)
    ts = _utc_now(now)
    project_id = validate_strict_project_id(payload.id)

    has_dtb_secret = payload.dtb_pull_secret is not None and payload.dtb_pull_secret != ""
    if payload.type == "knowledge_only":
        if payload.default_dialect is not None:
            raise AppError(
                status_code=422,
                code="PROJECT_KNOWLEDGE_ONLY_DISALLOWS_WAREHOUSE_CONFIG",
                message="Pure knowledge project must not specify default_dialect",
            )
        if has_dtb_secret or payload.dtb_pull_configured:
            raise AppError(
                status_code=422,
                code="PROJECT_KNOWLEDGE_ONLY_DISALLOWS_DTB",
                message="Pure knowledge project must not configure DTB pull credentials",
            )
        resolved_dialect: str | None = None
        dtb_configured = False
    else:
        resolved_dialect = payload.default_dialect or "Doris"
        dtb_configured = bool(has_dtb_secret or payload.dtb_pull_configured)

    neo4j_db = f"sda_{project_id}"
    milvus_collection = f"sda_{project_id}_chunks"
    owner_token = f"own_{uuid4().hex}"
    resolved_provisioner = provisioner or DatabaseBackedStorageProvisioner(engine)
    session_factory = create_session_factory(engine)

    try:
        with session_factory() as session:
            conflict = session.scalar(
                select(Project).where(
                    (Project.project_id == project_id)
                    | (Project.neo4j_db == neo4j_db)
                    | (Project.milvus_collection == milvus_collection)
                )
            )
            if conflict is not None:
                raise AppError(
                    status_code=409,
                    code="PROJECT_ID_CONFLICT",
                    message=f"Project '{project_id}' or its isolated store names already exist",
                )

            seen_users: set[str] = set()
            for member in payload.initial_members:
                if member.user_id in seen_users:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION_ERROR",
                        message=f"Duplicate initial member '{member.user_id}'",
                    )
                seen_users.add(member.user_id)
                user = session.get(IamUser, member.user_id)
                role = session.get(IamRole, member.role_id)
                if user is None or user.status == "disabled":
                    raise AppError(
                        status_code=422,
                        code="VALIDATION_ERROR",
                        message=f"Initial member user '{member.user_id}' not found or disabled",
                    )
                if role is None or not role.enabled:
                    raise AppError(
                        status_code=422,
                        code="VALIDATION_ERROR",
                        message=f"Initial member role '{member.role_id}' not found or disabled",
                    )

            project = Project(
                project_id=project_id,
                name=payload.name.strip() or project_id,
                description=payload.description.strip(),
                project_type=payload.type,
                default_dialect=resolved_dialect,
                git_repo_url=payload.git_repo_url.strip(),
                dtb_pull_configured=dtb_configured,
                neo4j_db=neo4j_db,
                milvus_collection=milvus_collection,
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
            for member in payload.initial_members:
                session.add(
                    ProjectMember(
                        project_id=project_id,
                        user_id=member.user_id,
                        role_id=member.role_id,
                        created_at=ts,
                        updated_at=ts,
                    )
                )
            session.commit()
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while creating project",
        ) from exc

    return _execute_provisioning_steps(
        engine,
        resolved_provisioner,
        project_id=project_id,
        actor=actor,
        request_id=request_id,
        is_retry=False,
        now=ts,
    )


def resume_project_provisioning(
    engine: Engine,
    provisioner: ProjectStorageProvisioner | None,
    project_id: str,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ProjectItem:
    """Resume incomplete provisioning steps for an `init_failed` project."""
    require_platform_admin(actor)
    resolved_provisioner = provisioner or DatabaseBackedStorageProvisioner(engine)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Project '{project_id}' not found",
            )
        if project.status == "active":
            return _serialize_project(project)
        if project.status == "archived":
            raise AppError(
                status_code=409,
                code="PROJECT_ARCHIVED",
                message=f"Project '{project_id}' is archived; restore instead of provisioning",
            )

    return _execute_provisioning_steps(
        engine,
        resolved_provisioner,
        project_id=project_id,
        actor=actor,
        request_id=request_id,
        is_retry=True,
        now=now,
    )


def list_projects(engine: Engine, *, actor: SessionData) -> ProjectListData:
    """Return projects visible to the authenticated user."""
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            stmt = select(Project).order_by(Project.created_at.desc(), Project.project_id.asc())
            if (
                "admin:platform" not in actor.user.permissions
                and "iam:grant_users" not in actor.user.permissions
            ):
                member_ids = list(
                    session.scalars(
                        select(ProjectMember.project_id).where(
                            ProjectMember.user_id == actor.user.user_id
                        )
                    ).all()
                )
                if not member_ids:
                    return ProjectListData(items=[], total=0)
                stmt = stmt.where(Project.project_id.in_(member_ids))
            rows = list(session.scalars(stmt).all())
            items = [_serialize_project(row) for row in rows]
            return ProjectListData(items=items, total=len(items))
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while listing projects",
        ) from exc


def get_project_detail(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
) -> ProjectItem:
    """Fetch project details scoped by user authorization."""
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise AppError(
                status_code=404, code="NOT_FOUND", message=f"Project '{project_id}' not found"
            )
        _require_project_visibility(session, actor, project_id)
        return _serialize_project(project)


def update_project(
    engine: Engine,
    provisioner: ProjectStorageProvisioner | None,
    project_id: str,
    payload: UpdateProjectInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ProjectItem:
    """Update project metadata or transition between `active` and `archived`."""
    require_platform_admin(actor)
    ts = _utc_now(now)
    resolved_provisioner = provisioner or DatabaseBackedStorageProvisioner(engine)
    session_factory = create_session_factory(engine)

    with session_factory() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Project '{project_id}' not found",
            )

        has_dtb_secret = payload.dtb_pull_secret is not None and payload.dtb_pull_secret != ""
        if project.project_type == "knowledge_only":
            if payload.default_dialect is not None:
                raise AppError(
                    status_code=422,
                    code="PROJECT_KNOWLEDGE_ONLY_DISALLOWS_WAREHOUSE_CONFIG",
                    message="Pure knowledge project must not configure default_dialect",
                )
            if has_dtb_secret:
                raise AppError(
                    status_code=422,
                    code="PROJECT_KNOWLEDGE_ONLY_DISALLOWS_DTB",
                    message="Pure knowledge project must not configure DTB pull credentials",
                )

        if payload.status == "archived":
            if project.status in {"provisioning", "init_failed"}:
                raise AppError(
                    status_code=409,
                    code="PROJECT_NOT_READY",
                    message="Cannot archive a project before provisioning completes",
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
                raise AppError(
                    status_code=409,
                    code="PROJECT_NOT_READY",
                    message="Use provision retry endpoint to finish initializing failed project",
                )
            # Re-verify administrator/member authorizations and isolated store ownership on restore.
            admin_users = session.scalars(
                select(IamUser).where(IamUser.role_id == "admin", IamUser.status == "active")
            ).all()
            if not admin_users:
                raise AppError(
                    status_code=409,
                    code="PROJECT_RESTORE_CHECK_FAILED",
                    message="Cannot restore project without an active platform administrator",
                )
            members = session.scalars(
                select(ProjectMember).where(ProjectMember.project_id == project_id)
            ).all()
            for member in members:
                m_user = session.get(IamUser, member.user_id)
                m_role = session.get(IamRole, member.role_id)
                if (
                    m_user is None
                    or m_user.status == "disabled"
                    or m_role is None
                    or not m_role.enabled
                ):
                    raise AppError(
                        status_code=409,
                        code="PROJECT_RESTORE_CHECK_FAILED",
                        message=(f"Member '{member.user_id}' authorization is invalid for restore"),
                    )
            resolved_provisioner.verify_ownership(
                neo4j_db=project.neo4j_db,
                milvus_collection=project.milvus_collection,
                project_id=project.project_id,
                owner_token=project.owner_token,
            )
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
            if has_dtb_secret:
                project.dtb_pull_configured = True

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
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        project = session.get(Project, project_id)
        if project is None:
            raise AppError(
                status_code=404, code="NOT_FOUND", message=f"Project '{project_id}' not found"
            )
        _require_project_visibility(session, actor, project_id)

    verified = require_project_access(
        engine,
        project_id,
        require_active_for_write=False,
        require_warehouse=True,
        allow_unregistered=False,
    )
    assert verified is not None
    return WarehouseOverviewData(
        project_id=verified.project_id,
        default_dialect=verified.default_dialect or "Doris",
        neo4j_db=verified.neo4j_db,
        milvus_collection=verified.milvus_collection,
        dtb_pull_configured=verified.dtb_pull_configured,
        b_table_count=verified.b_table_count,
        git_head=verified.git_head,
    )
