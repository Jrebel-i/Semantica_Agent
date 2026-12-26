"""FastAPI routes for isolated project creation, provisioning retry, lifecycle, and members."""

from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.request_context import (
    reply,
)
from semantica_agent.modules.iam.dependencies import request_identity, require_actor
from semantica_agent.modules.projects.usecases import (
    CreateProjectInput,
    ProjectItem,
    ProjectListData,
    ProjectMembersData,
    UpdateProjectInput,
    UpdateProjectMembersInput,
    WarehouseOverviewData,
    create_project,
    get_project_detail,
    get_warehouse_overview,
    list_project_members,
    list_projects,
    resume_project_provisioning,
    update_project,
    update_project_members,
)

router = APIRouter(prefix="/api/v1/projects", tags=["projects"])


@router.get("")
def get_projects(request: Request) -> ApiEnvelope[ProjectListData]:
    """List projects authorized for the authenticated user."""
    actor = require_actor(request, view="platform")
    data = list_projects(request.app.state.engine, actor=actor)
    return reply(request, data)


@router.post("", status_code=201)
def post_project(
    request: Request,
    payload: CreateProjectInput,
) -> ApiEnvelope[ProjectItem]:
    """Create a project-scoped warehouse or pure-knowledge project."""
    state = request.app.state
    data = create_project(
        state.engine,
        payload,
        **request_identity(request, view="platform"),
        settings=state.settings,
    )
    return reply(request, data, "created")


@router.get("/{project_id}")
def get_project(request: Request, project_id: str) -> ApiEnvelope[ProjectItem]:
    """Fetch a single project's metadata and provisioning state."""
    actor = require_actor(request, view="platform")
    data = get_project_detail(request.app.state.engine, project_id, actor=actor)
    return reply(request, data)


@router.patch("/{project_id}")
def patch_project(
    request: Request,
    project_id: str,
    payload: UpdateProjectInput,
) -> ApiEnvelope[ProjectItem]:
    """Update metadata, archive, or restore an existing project."""
    state = request.app.state
    data = update_project(
        state.engine,
        project_id,
        payload,
        **request_identity(request, view="platform"),
        settings=state.settings,
    )
    return reply(request, data, "updated")


@router.post("/{project_id}/provision/retry")
def post_retry_project_provisioning(
    request: Request,
    project_id: str,
) -> ApiEnvelope[ProjectItem]:
    """Resume incomplete isolated storage provisioning for an `init_failed` project."""
    state = request.app.state
    data = resume_project_provisioning(
        state.engine, state.settings, project_id, **request_identity(request, view="platform")
    )
    return reply(request, data, "provisioned")


@router.get("/{project_id}/warehouse-overview")
def get_project_warehouse_overview(
    request: Request,
    project_id: str,
) -> ApiEnvelope[WarehouseOverviewData]:
    """Return physical warehouse bindings for active warehouse projects only."""
    actor = require_actor(request, view="platform")
    data = get_warehouse_overview(request.app.state.engine, project_id, actor=actor)
    return reply(request, data)


@router.get("/{project_id}/members")
def get_project_members(request: Request, project_id: str) -> ApiEnvelope[ProjectMembersData]:
    """List authorized project members and optimistic version (`iam:grant_users`)."""
    actor = require_actor(request)
    data = list_project_members(request.app.state.engine, project_id, actor=actor)
    return reply(request, data)


@router.put("/{project_id}/members")
def put_project_members(
    request: Request,
    project_id: str,
    payload: UpdateProjectMembersInput,
) -> ApiEnvelope[ProjectMembersData]:
    """Batch replace project memberships with optimistic concurrency conflict protection."""
    data = update_project_members(
        request.app.state.engine, project_id, payload, **request_identity(request)
    )
    return reply(request, data, "updated")
