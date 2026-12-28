"""FastAPI routes for Zone A folder tree, batch import, versioned reader, and tasks."""

from contextlib import aclosing
from typing import Annotated

import anyio
from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.routing import APIRoute
from python_multipart.multipart import parse_options_header
from starlette.formparsers import MultiPartException, MultiPartParser

from semantica_agent.core.envelope import ApiEnvelope, PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    get_request_id,
    reply,
)
from semantica_agent.modules.documents.snapshots import (
    ConfirmSnapshot,
    SnapshotHistory,
    list_snapshot_history,
)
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
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.dependencies import request_identity, require_actor

_UPLOAD_CHUNK_BYTES = 64 * 1024
_MAX_BATCH_UPLOAD_MULTIPLIER = 10
_MAX_REQUEST_UPLOAD_BYTES = 100 * 1024 * 1024


def _authorize_zone_a_upload(request: Request, project_id: str) -> dict:
    identity = request_identity(request)
    require_permission(identity["actor"], "knowledge:assets", project_id=project_id)
    return identity


class _BoundedMultiPartParser(MultiPartParser):
    """Cap cumulative multipart file bytes before spooling chunks to temp files."""

    def __init__(self, headers, stream, *, max_file_bytes: int):
        super().__init__(headers, stream)
        self._max_file_bytes = max_file_bytes
        self._total_file_bytes = 0

    def on_part_data(self, data: bytes, start: int, end: int) -> None:
        if self._current_part.file is not None:
            self._total_file_bytes += end - start
            if self._total_file_bytes > self._max_file_bytes:
                raise AppError(
                    status_code=413,
                    code="DOC_TOO_LARGE",
                    message=f"Request size exceeds {self._max_file_bytes} bytes limit",
                )
        super().on_part_data(data, start, end)


class _AuthorizedUploadRoute(APIRoute):
    """Verify identity/permission and cap wire bytes before FastAPI spools multipart bodies."""

    def get_route_handler(self):
        original = super().get_route_handler()

        async def guarded(request: Request):
            if request.method == "POST" and request.url.path.endswith("/documents"):
                project_id = request.path_params.get("project_id", "")
                request.state._zone_a_upload_identity = await run_in_threadpool(
                    _authorize_zone_a_upload, request, project_id
                )
                max_file = request.app.state.settings.zone_a_max_upload_bytes
                max_request = min(
                    max_file * _MAX_BATCH_UPLOAD_MULTIPLIER, _MAX_REQUEST_UPLOAD_BYTES
                )
                # Bounded overhead for multipart headers/boundaries proportional to batch budget.
                overhead = min(256 * 1024, max(4 * 1024, max_request // 10))
                max_body = max_request + overhead
                content_length = request.headers.get("content-length")
                if content_length is not None:
                    stripped = content_length.strip()
                    if stripped.isdigit() and int(stripped) > max_body:
                        raise AppError(
                            status_code=413,
                            code="DOC_TOO_LARGE",
                            message=f"Request size exceeds {max_request} bytes limit",
                        )
                orig_receive = request._receive
                received = 0
                over_limit = False

                async def bounded_receive():
                    nonlocal received, over_limit
                    message = await orig_receive()
                    if message.get("type") == "http.request":
                        received += len(message.get("body", b""))
                        if received > max_body:
                            over_limit = True
                            raise AppError(
                                status_code=413,
                                code="DOC_TOO_LARGE",
                                message=f"Request size exceeds {max_request} bytes limit",
                            )
                    return message

                request._receive = bounded_receive
                try:
                    content_type, _ = parse_options_header(request.headers.get("Content-Type"))
                    if content_type == b"multipart/form-data":
                        try:
                            async with aclosing(request.stream()) as stream:
                                parser = _BoundedMultiPartParser(
                                    request.headers, stream, max_file_bytes=max_request
                                )
                                request._form = await parser.parse()
                        except MultiPartException as exc:
                            if over_limit:
                                raise AppError(
                                    status_code=413,
                                    code="DOC_TOO_LARGE",
                                    message=f"Request size exceeds {max_request} bytes limit",
                                ) from None
                            raise HTTPException(status_code=400, detail=exc.message) from exc
                    response = await original(request)
                    if over_limit:
                        raise AppError(
                            status_code=413,
                            code="DOC_TOO_LARGE",
                            message=f"Request size exceeds {max_request} bytes limit",
                        )
                    return response
                except Exception:
                    if over_limit:
                        raise AppError(
                            status_code=413,
                            code="DOC_TOO_LARGE",
                            message=f"Request size exceeds {max_request} bytes limit",
                        ) from None
                    raise
                finally:
                    form = getattr(request, "_form", None)
                    if form is not None:
                        with anyio.CancelScope(shield=True):
                            try:
                                await form.close()
                            except Exception:
                                pass
            return await original(request)

        return guarded


router = APIRouter(
    prefix="/api/v1/knowledge/{project_id}/zone-a",
    tags=["zone-a-documents"],
    route_class=_AuthorizedUploadRoute,
)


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


async def _read_uploads(
    files: list[UploadFile],
    *,
    max_file_bytes: int,
    max_request_bytes: int,
) -> list[tuple[str, bytes]]:
    """Read uploaded files in bounded chunks with separate per-file and per-request limits."""
    declared_total = 0
    for file in files:
        if file.size is not None:
            declared_total += file.size
            if declared_total > max_request_bytes:
                raise AppError(
                    status_code=413,
                    code="DOC_TOO_LARGE",
                    message=f"Request size exceeds {max_request_bytes} bytes limit",
                )

    remaining_request = max_request_bytes
    uploads: list[tuple[str, bytes]] = []
    for file in files:
        file_read = 0
        chunks: list[bytes] = []
        while True:
            per_file_room = max_file_bytes - file_read + 1
            read_size = min(_UPLOAD_CHUNK_BYTES, per_file_room, remaining_request + 1)
            chunk = await file.read(read_size)
            if not chunk:
                break
            remaining_request -= len(chunk)
            if remaining_request < 0:
                raise AppError(
                    status_code=413,
                    code="DOC_TOO_LARGE",
                    message=f"Request size exceeds {max_request_bytes} bytes limit",
                )
            chunks.append(chunk)
            file_read += len(chunk)
            if file_read > max_file_bytes:
                # Account for any remaining unread bytes of an oversized file in the batch budget.
                if file.size is not None and file.size > file_read:
                    remaining_request -= file.size - file_read
                    if remaining_request < 0:
                        raise AppError(
                            status_code=413,
                            code="DOC_TOO_LARGE",
                            message=f"Request size exceeds {max_request_bytes} bytes limit",
                        )
                # Stop reading this file at max_file_bytes + 1 so upload_zone_a_documents
                # records per-item DOC_TOO_LARGE without buffering the rest of the stream.
                break
        uploads.append((file.filename or "", b"".join(chunks)))
    return uploads


@router.post("/documents")
async def post_knowledge_zone_a_documents(
    request: Request,
    project_id: str,
    files: Annotated[list[UploadFile], File(...)],
    folder_path: Annotated[str, Form()] = "",
) -> ApiEnvelope[ZoneABatchUploadData]:
    """Batch upload Markdown, PDF, or Word documents into a Zone A directory."""
    state = request.app.state
    max_file_bytes = state.settings.zone_a_max_upload_bytes
    max_request_bytes = min(
        max_file_bytes * _MAX_BATCH_UPLOAD_MULTIPLIER, _MAX_REQUEST_UPLOAD_BYTES
    )
    try:
        identity = getattr(request.state, "_zone_a_upload_identity", None)
        if identity is None:
            identity = await run_in_threadpool(_authorize_zone_a_upload, request, project_id)
        files_data = await _read_uploads(
            files,
            max_file_bytes=max_file_bytes,
            max_request_bytes=max_request_bytes,
        )
    finally:
        with anyio.CancelScope(shield=True):
            for file in files:
                try:
                    await file.close()
                except Exception:
                    pass
    data = await run_in_threadpool(
        upload_zone_a_documents,
        state.engine,
        state.settings,
        project_id,
        files_data,
        folder_path=folder_path,
        **identity,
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
def list_document_snapshots(
    request: Request,
    project_id: str,
    page: Annotated[int, Query(ge=1, le=2_147_483_647)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    include_events: Annotated[bool, Query()] = True,
    include_mentions: Annotated[bool, Query()] = True,
) -> ApiEnvelope[SnapshotHistory]:
    data = list_snapshot_history(
        request.app.state.engine,
        project_id,
        actor=require_actor(request),
        page=page,
        page_size=page_size,
        include_events=include_events,
        include_mentions=include_mentions,
    )
    return reply(request, data)
