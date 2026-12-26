"""FastAPI routes for Zone A folder tree, batch import, versioned reader, and tasks."""

from typing import Annotated

from fastapi import APIRouter, File, Form, Query, Request, UploadFile

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.request_context import (
    get_request_id,
    reply,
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
from semantica_agent.modules.iam.dependencies import request_identity, require_actor

router = APIRouter(prefix="/api/v1/knowledge/{project_id}/zone-a", tags=["zone-a-documents"])


@router.get("/tree")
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
    actor = require_actor(request)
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
    return reply(request, data)


@router.post("/folders", status_code=201)
def post_knowledge_zone_a_folder(
    request: Request,
    project_id: str,
    payload: CreateFolderInput,
) -> ApiEnvelope[ZoneAFolderNode]:
    """Create nested folder hierarchy under Zone A repository."""
    data = create_zone_a_folder(
        request.app.state.engine, project_id, payload, **request_identity(request)
    )
    return reply(request, data, "created")


@router.post("/documents")
async def post_knowledge_zone_a_documents(
    request: Request,
    project_id: str,
    files: Annotated[list[UploadFile], File(...)],
    folder_path: Annotated[str, Form()] = "",
) -> ApiEnvelope[ZoneABatchUploadData]:
    """Batch upload Markdown, PDF, or Word documents into a Zone A directory."""
    identity = request_identity(request)
    files_data: list[tuple[str, bytes]] = []
    for f in files:
        raw = await f.read()
        files_data.append((f.filename or "", raw))
    state = request.app.state
    data = upload_zone_a_documents(
        state.engine, state.settings, project_id, files_data, folder_path=folder_path, **identity
    )
    return reply(request, data, "processed")


@router.get("/documents/{doc_id}")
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
    actor = require_actor(request)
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
    return reply(request, data)


@router.get("/migration-tasks")
def get_knowledge_zone_a_migration_tasks(
    request: Request,
    project_id: str,
    status: Annotated[str | None, Query(max_length=32)] = None,
    doc_id: Annotated[str | None, Query(max_length=64)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[PaginatedData[ZoneAMigrationTaskItem]]:
    """Paginate Zone A migration tasks for a project."""
    actor = require_actor(request)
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
    return reply(request, data)


@router.post("/migration-tasks/{task_id}/retry")
def post_retry_zone_a_migration_task(
    request: Request,
    project_id: str,
    task_id: str,
    reconciled_call_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> ApiEnvelope[ZoneAMigrationTaskItem]:
    """Retry a failed Zone A migration task cleanly."""
    actor = require_actor(request)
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
    return reply(request, data, "retried")


@router.post("/migration-tasks/{task_id}/run")
def post_run_zone_a_migration_task(
    request: Request,
    project_id: str,
    task_id: str,
) -> ApiEnvelope[ZoneAMigrationTaskItem]:
    """Execute or checkpoint-resume dual-model migration for a Zone A task."""
    state = request.app.state
    data = execute_zone_a_migration_task(
        state.engine,
        state.settings,
        state.zone_a_migration_client,
        project_id,
        task_id,
        **request_identity(request),
    )
    return reply(request, data, "executed")


@router.patch("/documents/{doc_id}/flags")
def patch_zone_a_document_flags(
    request: Request,
    project_id: str,
    doc_id: str,
    payload: UpdateDocumentFlagsInput,
) -> ApiEnvelope[ZoneADocumentListItem]:
    """Update independent `is_deprecated` / `is_frozen` flags without altering migration status."""
    data = update_zone_a_document_flags(
        request.app.state.engine, project_id, doc_id, payload, **request_identity(request)
    )
    return reply(request, data, "updated")


@router.post("/migration-tasks/{task_id}/confirm")
def confirm_document_snapshot(
    request: Request, project_id: str, task_id: str, payload: ConfirmSnapshot
) -> ApiEnvelope[ZoneAMigrationTaskItem]:
    request_id = get_request_id(request)
    data = confirm_zone_a_snapshot(
        request.app.state.engine,
        project_id,
        task_id,
        payload.manifest_sha256,
        actor=require_actor(request),
        request_id=request_id,
    )
    return reply(request, data, "confirmed")


@router.get("/snapshots")
def list_document_snapshots(request: Request, project_id: str) -> ApiEnvelope[SnapshotHistory]:
    data = zone_a_snapshots(request.app.state.engine, project_id, actor=require_actor(request))
    return reply(request, data)
