"""FastAPI routes for Zone A folder tree, batch import, versioned reader, and tasks."""

from typing import Annotated

from fastapi import APIRouter, File, Form, Query, Request, UploadFile

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.documents.snapshots import ConfirmSnapshot, SnapshotHistory
from semantica_agent.modules.documents.usecases import (
    CreateFolderInput,
    UpdateDocumentFlagsInput,
    ZoneABatchUploadData,
    ZoneADocumentDetailData,
    ZoneADocumentListItem,
    ZoneAFolderNode,
    ZoneAMigrationTaskItem,
    ZoneATreeData,
    confirm_zone_a_snapshot,
    create_zone_a_folder,
    execute_zone_a_migration_task,
    get_zone_a_document_detail,
    get_zone_a_tree,
    list_zone_a_migration_tasks,
    retry_zone_a_migration_task,
    update_zone_a_document_flags,
    upload_zone_a_documents,
    zone_a_snapshots,
)
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session

router = APIRouter(tags=["zone-a-documents"])


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.get(
    "/api/v1/knowledge/{project_id}/zone-a/tree",
    response_model=ApiEnvelope[ZoneATreeData],
)
def get_knowledge_zone_a_tree(
    request: Request,
    project_id: str,
    folder_path: Annotated[str | None, Query(max_length=240)] = None,
    status: Annotated[str | None, Query(max_length=32)] = None,
    search: Annotated[str | None, Query(max_length=120)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[ZoneATreeData]:
    """Return nested folder tree, 5-state summary counts, and paginated documents."""
    actor = _require_actor(request)
    data = get_zone_a_tree(
        request.app.state.engine,
        project_id,
        actor=actor,
        folder_path=folder_path,
        status=status,
        search=search,
        page=page,
        page_size=page_size,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/knowledge/{project_id}/zone-a/folders",
    status_code=201,
    response_model=ApiEnvelope[ZoneAFolderNode],
)
def post_knowledge_zone_a_folder(
    request: Request,
    project_id: str,
    payload: CreateFolderInput,
) -> ApiEnvelope[ZoneAFolderNode]:
    """Create nested folder hierarchy under Zone A repository."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = create_zone_a_folder(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="created",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/knowledge/{project_id}/zone-a/documents",
    response_model=ApiEnvelope[ZoneABatchUploadData],
)
async def post_knowledge_zone_a_documents(
    request: Request,
    project_id: str,
    files: Annotated[list[UploadFile], File(...)],
    folder_path: Annotated[str, Form()] = "",
) -> ApiEnvelope[ZoneABatchUploadData]:
    """Batch upload Markdown, PDF, or Word documents into a Zone A directory."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    files_data: list[tuple[str, bytes]] = []
    for f in files:
        raw = await f.read()
        files_data.append((f.filename or "", raw))
    data = upload_zone_a_documents(
        request.app.state.engine,
        request.app.state.settings,
        project_id,
        files_data,
        folder_path=folder_path,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="processed",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/knowledge/{project_id}/zone-a/documents/{doc_id}",
    response_model=ApiEnvelope[ZoneADocumentDetailData],
)
def get_knowledge_zone_a_document(
    request: Request,
    project_id: str,
    doc_id: str,
    version_id: Annotated[str | None, Query(max_length=64)] = None,
    section_id: Annotated[str | None, Query(max_length=64)] = None,
    start_line: Annotated[int | None, Query(ge=1)] = None,
    end_line: Annotated[int | None, Query(ge=1)] = None,
) -> ApiEnvelope[ZoneADocumentDetailData]:
    """Read immutable versioned document original with section anchors and line numbers."""
    actor = _require_actor(request)
    data = get_zone_a_document_detail(
        request.app.state.engine,
        project_id,
        doc_id,
        actor=actor,
        settings=request.app.state.settings,
        version_id=version_id,
        section_id=section_id,
        start_line=start_line,
        end_line=end_line,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/knowledge/{project_id}/zone-a/migration-tasks",
    response_model=ApiEnvelope[PaginatedData[ZoneAMigrationTaskItem]],
)
def get_knowledge_zone_a_migration_tasks(
    request: Request,
    project_id: str,
    status: Annotated[str | None, Query(max_length=32)] = None,
    doc_id: Annotated[str | None, Query(max_length=64)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[PaginatedData[ZoneAMigrationTaskItem]]:
    """Paginate Zone A migration tasks for a project."""
    actor = _require_actor(request)
    data = list_zone_a_migration_tasks(
        request.app.state.engine,
        project_id,
        actor=actor,
        status=status,
        doc_id=doc_id,
        page=page,
        page_size=page_size,
        settings=request.app.state.settings,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/knowledge/{project_id}/zone-a/migration-tasks/{task_id}/retry",
    response_model=ApiEnvelope[ZoneAMigrationTaskItem],
)
def post_retry_zone_a_migration_task(
    request: Request,
    project_id: str,
    task_id: str,
    reconciled_call_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> ApiEnvelope[ZoneAMigrationTaskItem]:
    """Retry a failed Zone A migration task cleanly."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = retry_zone_a_migration_task(
        request.app.state.engine,
        project_id,
        task_id,
        actor=actor,
        reconciled_call_id=reconciled_call_id,
        request_id=request_id,
        settings=request.app.state.settings,
    )
    return make_envelope(
        code="OK",
        message="retried",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/knowledge/{project_id}/zone-a/migration-tasks/{task_id}/run",
    response_model=ApiEnvelope[ZoneAMigrationTaskItem],
)
def post_run_zone_a_migration_task(
    request: Request,
    project_id: str,
    task_id: str,
) -> ApiEnvelope[ZoneAMigrationTaskItem]:
    """Execute or checkpoint-resume dual-model migration for a Zone A task."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = execute_zone_a_migration_task(
        request.app.state.engine,
        request.app.state.settings,
        request.app.state.zone_a_migration_client,
        project_id,
        task_id,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="executed",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.patch(
    "/api/v1/knowledge/{project_id}/zone-a/documents/{doc_id}/flags",
    response_model=ApiEnvelope[ZoneADocumentListItem],
)
def patch_zone_a_document_flags(
    request: Request,
    project_id: str,
    doc_id: str,
    payload: UpdateDocumentFlagsInput,
) -> ApiEnvelope[ZoneADocumentListItem]:
    """Update independent `is_deprecated` / `is_frozen` flags without altering migration status."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = update_zone_a_document_flags(
        request.app.state.engine,
        project_id,
        doc_id,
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


@router.post("/api/v1/knowledge/{project_id}/zone-a/migration-tasks/{task_id}/confirm")
def confirm_document_snapshot(
    request: Request, project_id: str, task_id: str, payload: ConfirmSnapshot
) -> ApiEnvelope[ZoneAMigrationTaskItem]:
    request_id = get_request_id(request)
    data = confirm_zone_a_snapshot(
        request.app.state.engine,
        project_id,
        task_id,
        payload.manifest_sha256,
        actor=_require_actor(request),
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="confirmed",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/knowledge/{project_id}/zone-a/snapshots")
def list_document_snapshots(request: Request, project_id: str) -> ApiEnvelope[SnapshotHistory]:
    data = zone_a_snapshots(request.app.state.engine, project_id, actor=_require_actor(request))
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )
