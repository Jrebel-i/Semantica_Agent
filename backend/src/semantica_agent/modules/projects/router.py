"""FastAPI routes for isolated project creation, provisioning retry, lifecycle, and members."""

from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session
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

router = APIRouter(tags=["projects"])


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.get("/api/v1/projects", response_model=ApiEnvelope[ProjectListData])
def get_projects(request: Request) -> ApiEnvelope[ProjectListData]:
    """List projects authorized for the authenticated user."""
    actor = _require_actor(request)
    data = list_projects(request.app.state.engine, actor=actor)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post("/api/v1/projects", status_code=201, response_model=ApiEnvelope[ProjectItem])
def post_project(
    request: Request,
    payload: CreateProjectInput,
) -> ApiEnvelope[ProjectItem]:
    """Create a physically isolated warehouse or pure-knowledge project."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    provisioner = getattr(request.app.state, "project_provisioner", None)
    data = create_project(
        request.app.state.engine,
        provisioner,
        payload,
        actor=actor,
        request_id=request_id,
        settings=request.app.state.settings,
    )
    return make_envelope(
        code="OK",
        message="created",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/projects/{project_id}", response_model=ApiEnvelope[ProjectItem])
def get_project(request: Request, project_id: str) -> ApiEnvelope[ProjectItem]:
    """Fetch a single project's metadata and provisioning state."""
    actor = _require_actor(request)
    data = get_project_detail(request.app.state.engine, project_id, actor=actor)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.patch("/api/v1/projects/{project_id}", response_model=ApiEnvelope[ProjectItem])
def patch_project(
    request: Request,
    project_id: str,
    payload: UpdateProjectInput,
) -> ApiEnvelope[ProjectItem]:
    """Update metadata, archive, or restore an existing project."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    provisioner = getattr(request.app.state, "project_provisioner", None)
    data = update_project(
        request.app.state.engine,
        provisioner,
        project_id,
        payload,
        actor=actor,
        request_id=request_id,
        settings=request.app.state.settings,
    )
    return make_envelope(
        code="OK",
        message="updated",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/projects/{project_id}/provision/retry",
    response_model=ApiEnvelope[ProjectItem],
)
def post_retry_project_provisioning(
    request: Request,
    project_id: str,
) -> ApiEnvelope[ProjectItem]:
    """Resume incomplete isolated storage provisioning for an `init_failed` project."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    provisioner = getattr(request.app.state, "project_provisioner", None)
    data = resume_project_provisioning(
        request.app.state.engine,
        provisioner,
        project_id,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="provisioned",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/projects/{project_id}/warehouse-overview",
    response_model=ApiEnvelope[WarehouseOverviewData],
)
def get_project_warehouse_overview(
    request: Request,
    project_id: str,
) -> ApiEnvelope[WarehouseOverviewData]:
    """Return physical warehouse bindings for active warehouse projects only."""
    actor = _require_actor(request)
    data = get_warehouse_overview(request.app.state.engine, project_id, actor=actor)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/projects/{project_id}/members",
    response_model=ApiEnvelope[ProjectMembersData],
)
def get_project_members(request: Request, project_id: str) -> ApiEnvelope[ProjectMembersData]:
    """List authorized project members and optimistic version (`iam:grant_users`)."""
    actor = _require_actor(request)
    data = list_project_members(request.app.state.engine, project_id, actor=actor)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put(
    "/api/v1/projects/{project_id}/members",
    response_model=ApiEnvelope[ProjectMembersData],
)
def put_project_members(
    request: Request,
    project_id: str,
    payload: UpdateProjectMembersInput,
) -> ApiEnvelope[ProjectMembersData]:
    """Batch replace project memberships with optimistic concurrency conflict protection."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = update_project_members(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="updated",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )
