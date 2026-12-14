"""Zone A multi-folder tree, batch document import, deduplication, and versioned reader."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import datetime
from math import ceil
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from semantica_agent.config import Settings
from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents.models import (
    ZoneADocument,
    ZoneADocumentVersion,
    ZoneAFolder,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.parser import (
    PARSER_VERSION,
    normalize_folder_path,
    parse_document_bytes,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _record_audit,
    _utc_now,
)
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job
from semantica_agent.modules.projects.models import Project

MigrationStatus = Literal["synced", "migrating", "verify_warning", "pending", "failed"]


class CreateFolderInput(BaseModel):
    """Payload for POST /api/v1/knowledge/{project_id}/zone-a/folders."""

    folder_path: str = Field(min_length=1, max_length=240)

    @field_validator("folder_path", mode="before")
    @classmethod
    def _strip_path(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class ZoneAFolderNode(BaseModel):
    """Recursive multi-level folder tree node inside Zone A."""

    path: str
    name: str
    doc_count: int
    matching_count: int
    children: list[ZoneAFolderNode] = Field(default_factory=list)


class ZoneAStatusCounts(BaseModel):
    """Five-state summary counts matching Zone A contract."""

    all: int = 0
    synced: int = 0
    migrating: int = 0
    verify_warning: int = 0
    pending: int = 0
    failed: int = 0


class ZoneADocumentListItem(BaseModel):
    """Paginated Zone A document item inside tree & list views."""

    doc_id: str
    project_id: str
    folder_path: str
    filename: str
    title: str
    file_format: str
    latest_version_id: str
    latest_version_number: int
    published_version_id: str | None = None
    migration_status: MigrationStatus
    is_deprecated: bool = False
    is_frozen: bool = False
    latest_task_id: str | None = None
    updated_at_utc: str


class ZoneATreeData(BaseModel):
    """Response payload for GET /api/v1/knowledge/{project_id}/zone-a/tree."""

    project_id: str
    project_type: str
    folders: list[ZoneAFolderNode]
    status_counts: ZoneAStatusCounts
    items: list[ZoneADocumentListItem]
    page: int
    page_size: int
    total: int
    total_pages: int


class ZoneABatchUploadItemResult(BaseModel):
    """Per-file outcome inside batch upload response."""

    filename: str
    folder_path: str
    outcome: Literal["accepted", "duplicate", "failed"]
    doc_id: str | None = None
    version_id: str | None = None
    version_number: int | None = None
    task_id: str | None = None
    job_id: str | None = None
    content_sha256: str | None = None
    error_code: str | None = None
    message: str


class ZoneABatchUploadData(BaseModel):
    """Response payload for POST /api/v1/knowledge/{project_id}/zone-a/documents."""

    project_id: str
    folder_path: str
    accepted_count: int
    duplicate_count: int
    failed_count: int
    items: list[ZoneABatchUploadItemResult]


class DocumentVersionSummary(BaseModel):
    """Immutable version metadata entry."""

    version_id: str
    version_number: int
    content_sha256: str
    file_format: str
    file_size_bytes: int
    parser_version: str
    migration_status: MigrationStatus
    created_at_utc: str


class DocumentSectionItem(BaseModel):
    """Navigable section/heading anchor inside a document version."""

    section_id: str
    title: str
    level: int
    start_line: int
    end_line: int
    page_number: int | None = None
    paragraph_index: int | None = None
    occurrence: int = 1


class DocumentLineItem(BaseModel):
    """Single numbered line inside a normalized document version."""

    line_no: int
    text: str
    section_id: str
    page_number: int | None = None
    paragraph_index: int | None = None


class HighlightedLineRange(BaseModel):
    """Active line range when jumping to a section anchor."""

    start_line: int
    end_line: int
    section_id: str


class ZoneADocumentDetailData(BaseModel):
    """Response payload for GET /api/v1/knowledge/{project_id}/zone-a/documents/{doc_id}."""

    doc_id: str
    project_id: str
    folder_path: str
    filename: str
    title: str
    file_format: str
    is_deprecated: bool
    is_frozen: bool
    active_version: DocumentVersionSummary
    versions: list[DocumentVersionSummary]
    sections: list[DocumentSectionItem]
    lines: list[DocumentLineItem]
    highlighted_range: HighlightedLineRange | None = None
    editable: bool = False


class ZoneAMigrationTaskItem(BaseModel):
    """Serialized Zone A migration task tracking execution stage & retry count."""

    task_id: str
    project_id: str
    doc_id: str
    version_id: str
    job_id: str | None = None
    status: MigrationStatus
    stage: str
    attempt_count: int
    error_code: str | None = None
    error_detail: str | None = None
    created_at_utc: str
    updated_at_utc: str


def _require_zone_a_project(session, project_id: str, *, require_writable: bool) -> Project:  # type: ignore[no-untyped-def]
    project = session.get(Project, project_id)
    if project is None:
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message=f"Project '{project_id}' not found",
        )
    if require_writable:
        if project.status == "archived":
            raise AppError(
                status_code=409,
                code="PROJECT_ARCHIVED_READ_ONLY",
                message=f"Project '{project_id}' is archived and read-only",
            )
        if project.status != "active":
            raise AppError(
                status_code=409,
                code="PROJECT_NOT_ACTIVE",
                message=f"Project '{project_id}' is not active",
            )
    return project


def _ensure_folder_chain(
    session,  # type: ignore[no-untyped-def]
    *,
    project_id: str,
    folder_path: str,
    actor_user_id: str,
    ts: datetime,
) -> None:
    if not folder_path:
        return
    parts = folder_path.split("/")
    existing = set(
        session.scalars(
            select(ZoneAFolder.folder_path).where(ZoneAFolder.project_id == project_id)
        ).all()
    )
    acc = ""
    for seg in parts:
        acc = f"{acc}/{seg}" if acc else seg
        if acc not in existing:
            session.add(
                ZoneAFolder(
                    folder_id=f"fld_{uuid4().hex[:14]}",
                    project_id=project_id,
                    folder_path=acc,
                    created_by=actor_user_id,
                    created_at=ts,
                )
            )
            existing.add(acc)


def create_zone_a_folder(
    engine: Engine,
    project_id: str,
    payload: CreateFolderInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ZoneAFolderNode:
    """Idempotently create a nested folder path inside an active Zone A project."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    normalized = normalize_folder_path(payload.folder_path)
    if not normalized:
        raise AppError(
            status_code=422,
            code="DOC_INVALID_PATH",
            message="Folder path must not be empty",
        )
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _require_zone_a_project(session, project_id, require_writable=True)
        _ensure_folder_chain(
            session,
            project_id=project_id,
            folder_path=normalized,
            actor_user_id=actor.user.user_id,
            ts=ts,
        )
        _record_audit(
            session,
            action="zone_a_folder_created",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{project_id}:{normalized}",
        )
        session.commit()
    return ZoneAFolderNode(
        path=normalized,
        name=normalized.rsplit("/", 1)[-1],
        doc_count=0,
        matching_count=0,
        children=[],
    )


def _build_folder_tree(
    all_paths: set[str],
    doc_paths_all: list[str],
    doc_paths_matching: list[str],
) -> list[ZoneAFolderNode]:
    expanded_paths: set[str] = set()
    for p in set(all_paths) | set(doc_paths_all):
        if not p:
            continue
        acc = ""
        for seg in p.split("/"):
            acc = f"{acc}/{seg}" if acc else seg
            expanded_paths.add(acc)

    def count_prefix(paths: list[str], prefix: str) -> int:
        sub_prefix = f"{prefix}/"
        return sum(1 for item in paths if item == prefix or item.startswith(sub_prefix))

    children_by_parent: dict[str, list[str]] = {}
    for p in sorted(expanded_paths):
        parent = p.rsplit("/", 1)[0] if "/" in p else ""
        children_by_parent.setdefault(parent, []).append(p)

    def build_node(path: str) -> ZoneAFolderNode:
        return ZoneAFolderNode(
            path=path,
            name=path.rsplit("/", 1)[-1],
            doc_count=count_prefix(doc_paths_all, path),
            matching_count=count_prefix(doc_paths_matching, path),
            children=[build_node(child) for child in children_by_parent.get(path, [])],
        )

    return [build_node(root_path) for root_path in children_by_parent.get("", [])]


def get_zone_a_tree(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    folder_path: str | None = None,
    status: str | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> ZoneATreeData:
    """Return nested folder tree, 5-state counts, and paginated documents for Zone A."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    normalized_folder = normalize_folder_path(folder_path) if folder_path else None
    session_factory = create_session_factory(engine)
    try:
        with session_factory() as session:
            project = _require_zone_a_project(session, project_id, require_writable=False)
            folder_rows = list(
                session.scalars(
                    select(ZoneAFolder.folder_path).where(ZoneAFolder.project_id == project_id)
                ).all()
            )
            docs = list(
                session.scalars(
                    select(ZoneADocument)
                    .where(ZoneADocument.project_id == project_id)
                    .order_by(ZoneADocument.updated_at.desc(), ZoneADocument.doc_id.asc())
                ).all()
            )
            latest_ver_ids = [d.latest_version_id for d in docs if d.latest_version_id]
            ver_text_map: dict[str, str] = {}
            if latest_ver_ids:
                for vid, norm_text in session.execute(
                    select(
                        ZoneADocumentVersion.version_id,
                        ZoneADocumentVersion.normalized_text,
                    ).where(ZoneADocumentVersion.version_id.in_(latest_ver_ids))
                ).all():
                    ver_text_map[str(vid)] = str(norm_text)
    except SQLAlchemyError as exc:
        raise AppError(
            status_code=503,
            code="SERVICE_NOT_READY",
            message="Database dependency unavailable while loading Zone A documents",
        ) from exc

    counts = ZoneAStatusCounts(all=len(docs))
    for doc in docs:
        if doc.migration_status == "synced":
            counts.synced += 1
        elif doc.migration_status == "migrating":
            counts.migrating += 1
        elif doc.migration_status == "verify_warning":
            counts.verify_warning += 1
        elif doc.migration_status == "failed":
            counts.failed += 1
        else:
            counts.pending += 1

    q = search.strip().lower() if search and search.strip() else None

    def matches_search_and_status(d: ZoneADocument) -> bool:
        if status and d.migration_status != status:
            return False
        if q:
            body_text = ver_text_map.get(d.latest_version_id or "", "")
            haystack = f"{d.filename}\n{d.title}\n{d.folder_path}\n{body_text}".lower()
            if q not in haystack:
                return False
        return True

    search_matched = [d for d in docs if matches_search_and_status(d)]
    folder_nodes = _build_folder_tree(
        set(folder_rows),
        [d.folder_path for d in docs],
        [d.folder_path for d in search_matched],
    )

    if normalized_folder is not None and normalized_folder != "":
        sub_prefix = f"{normalized_folder}/"
        filtered_docs = [
            d
            for d in search_matched
            if d.folder_path == normalized_folder or d.folder_path.startswith(sub_prefix)
        ]
    else:
        filtered_docs = search_matched

    total = len(filtered_docs)
    total_pages = ceil(total / page_size) if total > 0 else 0
    start = (page - 1) * page_size
    page_items = filtered_docs[start : start + page_size]

    return ZoneATreeData(
        project_id=project.project_id,
        project_type=project.project_type,
        folders=folder_nodes,
        status_counts=counts,
        items=[
            ZoneADocumentListItem(
                doc_id=d.doc_id,
                project_id=d.project_id,
                folder_path=d.folder_path,
                filename=d.filename,
                title=d.title,
                file_format=d.file_format,
                latest_version_id=d.latest_version_id or "",
                latest_version_number=int(d.latest_version_number),
                published_version_id=d.published_version_id,
                migration_status=d.migration_status,  # type: ignore[arg-type]
                is_deprecated=bool(d.is_deprecated),
                is_frozen=bool(d.is_frozen),
                latest_task_id=d.latest_task_id,
                updated_at_utc=_format_utc(d.updated_at),
            )
            for d in page_items
        ],
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
    )


def upload_zone_a_documents(
    engine: Engine,
    settings: Settings,
    project_id: str,
    files: list[tuple[str, bytes]],
    *,
    folder_path: str = "",
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ZoneABatchUploadData:
    """Validate, parse, deduplicate, and enqueue Zone A document versions atomically per item."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    if not files:
        raise AppError(
            status_code=422,
            code="VALIDATION_ERROR",
            message="At least one document file must be uploaded",
        )
    normalized_folder = normalize_folder_path(folder_path)
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)

    with session_factory() as session:
        _require_zone_a_project(session, project_id, require_writable=True)

    results: list[ZoneABatchUploadItemResult] = []
    accepted_count = 0
    duplicate_count = 0
    failed_count = 0

    for raw_name, raw_bytes in files:
        display_name = raw_name.strip() or "unnamed"
        try:
            parsed = parse_document_bytes(
                filename=raw_name,
                raw_bytes=raw_bytes,
                max_upload_bytes=settings.zone_a_max_upload_bytes,
                max_uncompressed_bytes=settings.zone_a_max_uncompressed_bytes,
            )
        except AppError as exc:
            failed_count += 1
            results.append(
                ZoneABatchUploadItemResult(
                    filename=display_name,
                    folder_path=normalized_folder,
                    outcome="failed",
                    error_code=exc.code,
                    message=exc.message,
                )
            )
            continue

        content_sha256 = hashlib.sha256(raw_bytes).hexdigest()
        lines_json = json.dumps([asdict(line) for line in parsed.lines], ensure_ascii=False)
        sections_json = json.dumps([asdict(sec) for sec in parsed.sections], ensure_ascii=False)

        with session_factory() as session:
            _ensure_folder_chain(
                session,
                project_id=project_id,
                folder_path=normalized_folder,
                actor_user_id=actor.user.user_id,
                ts=ts,
            )
            doc = session.scalar(
                select(ZoneADocument).where(
                    ZoneADocument.project_id == project_id,
                    ZoneADocument.folder_path == normalized_folder,
                    ZoneADocument.filename == display_name,
                )
            )
            if doc is not None:
                existing_ver = session.scalar(
                    select(ZoneADocumentVersion).where(
                        ZoneADocumentVersion.doc_id == doc.doc_id,
                        ZoneADocumentVersion.content_sha256 == content_sha256,
                        ZoneADocumentVersion.parser_version == PARSER_VERSION,
                    )
                )
                if existing_ver is not None:
                    existing_task = session.scalar(
                        select(ZoneAMigrationTask).where(
                            ZoneAMigrationTask.version_id == existing_ver.version_id
                        )
                    )
                    session.commit()
                    duplicate_count += 1
                    results.append(
                        ZoneABatchUploadItemResult(
                            filename=display_name,
                            folder_path=normalized_folder,
                            outcome="duplicate",
                            doc_id=doc.doc_id,
                            version_id=existing_ver.version_id,
                            version_number=int(existing_ver.version_number),
                            task_id=existing_task.task_id if existing_task else None,
                            job_id=existing_task.job_id if existing_task else None,
                            content_sha256=content_sha256,
                            message=(
                                "Duplicate content detected; skipped creating new version or job"
                            ),
                        )
                    )
                    continue
            else:
                doc = ZoneADocument(
                    doc_id=f"doc_{uuid4().hex[:14]}",
                    project_id=project_id,
                    folder_path=normalized_folder,
                    filename=display_name,
                    title=parsed.title,
                    file_format=parsed.file_format,
                    latest_version_id=None,
                    latest_version_number=0,
                    published_version_id=None,
                    migration_status="pending",
                    is_deprecated=False,
                    is_frozen=False,
                    latest_task_id=None,
                    created_by=actor.user.user_id,
                    created_at=ts,
                    updated_at=ts,
                )
                session.add(doc)
                session.flush()

            next_ver_no = int(doc.latest_version_number) + 1
            ver_id = f"ver_{uuid4().hex[:14]}"
            task_id = f"tsk_{uuid4().hex[:14]}"
            dedupe_key = f"zone_a:{doc.doc_id}:{content_sha256[:16]}:{PARSER_VERSION}"

            version_row = ZoneADocumentVersion(
                version_id=ver_id,
                doc_id=doc.doc_id,
                project_id=project_id,
                version_number=next_ver_no,
                content_sha256=content_sha256,
                file_format=parsed.file_format,
                file_size_bytes=len(raw_bytes),
                parser_version=PARSER_VERSION,
                normalized_text=parsed.normalized_text,
                lines_json=lines_json,
                sections_json=sections_json,
                migration_status="pending",
                created_by=actor.user.user_id,
                created_at=ts,
            )
            task_row = ZoneAMigrationTask(
                task_id=task_id,
                project_id=project_id,
                doc_id=doc.doc_id,
                version_id=ver_id,
                job_id=None,
                dedupe_key=dedupe_key,
                status="pending",
                stage="queued",
                attempt_count=1,
                error_code=None,
                error_detail=None,
                created_by=actor.user.user_id,
                created_at=ts,
                updated_at=ts,
            )
            session.add(version_row)
            session.add(task_row)
            doc.title = parsed.title
            doc.latest_version_id = ver_id
            doc.latest_version_number = next_ver_no
            doc.latest_task_id = task_id
            doc.migration_status = "pending"
            doc.updated_at = ts

            try:
                _record_audit(
                    session,
                    action="zone_a_document_imported",
                    outcome="success",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code=f"{project_id}:{doc.doc_id}:v{next_ver_no}",
                )
                session.commit()
            except IntegrityError:
                session.rollback()
                dup_ver = session.scalar(
                    select(ZoneADocumentVersion).where(
                        ZoneADocumentVersion.doc_id == doc.doc_id,
                        ZoneADocumentVersion.content_sha256 == content_sha256,
                        ZoneADocumentVersion.parser_version == PARSER_VERSION,
                    )
                )
                if dup_ver is not None:
                    dup_task = session.scalar(
                        select(ZoneAMigrationTask).where(
                            ZoneAMigrationTask.version_id == dup_ver.version_id
                        )
                    )
                    duplicate_count += 1
                    results.append(
                        ZoneABatchUploadItemResult(
                            filename=display_name,
                            folder_path=normalized_folder,
                            outcome="duplicate",
                            doc_id=doc.doc_id,
                            version_id=dup_ver.version_id,
                            version_number=int(dup_ver.version_number),
                            task_id=dup_task.task_id if dup_task else None,
                            job_id=dup_task.job_id if dup_task else None,
                            content_sha256=content_sha256,
                            message="Concurrent duplicate version skipped cleanly",
                        )
                    )
                    continue
                raise

        job_id: str | None = None
        try:
            job = submit_job(
                engine,
                SubmitJobInput(
                    project_id=project_id,
                    kind="zone_a.migrate",
                    dedupe_key=dedupe_key,
                    input_version=f"v{next_ver_no}",
                    idempotent=True,
                    payload={
                        "doc_id": doc.doc_id,
                        "version_id": ver_id,
                        "task_id": task_id,
                        "content_sha256": content_sha256,
                    },
                ),
                user_id=actor.user.user_id,
                now=ts,
            )
            job_id = job.job_id
        except AppError as exc:
            if exc.code == "JOB_ALREADY_ACTIVE" and exc.data:
                job_id = str(exc.data.get("existing_job_id") or "")
            else:
                raise

        if job_id:
            with session_factory() as session:
                t_row = session.get(ZoneAMigrationTask, task_id)
                if t_row is not None:
                    t_row.job_id = job_id
                    session.commit()

        accepted_count += 1
        results.append(
            ZoneABatchUploadItemResult(
                filename=display_name,
                folder_path=normalized_folder,
                outcome="accepted",
                doc_id=doc.doc_id,
                version_id=ver_id,
                version_number=next_ver_no,
                task_id=task_id,
                job_id=job_id,
                content_sha256=content_sha256,
                message=f"Imported version v{next_ver_no} and queued migration task",
            )
        )

    return ZoneABatchUploadData(
        project_id=project_id,
        folder_path=normalized_folder,
        accepted_count=accepted_count,
        duplicate_count=duplicate_count,
        failed_count=failed_count,
        items=results,
    )


def _serialize_version(row: ZoneADocumentVersion) -> DocumentVersionSummary:
    return DocumentVersionSummary(
        version_id=row.version_id,
        version_number=int(row.version_number),
        content_sha256=row.content_sha256,
        file_format=row.file_format,
        file_size_bytes=int(row.file_size_bytes),
        parser_version=row.parser_version,
        migration_status=row.migration_status,  # type: ignore[arg-type]
        created_at_utc=_format_utc(row.created_at),
    )


def get_zone_a_document_detail(
    engine: Engine,
    project_id: str,
    doc_id: str,
    *,
    actor: SessionData,
    version_id: str | None = None,
    section_id: str | None = None,
) -> ZoneADocumentDetailData:
    """Read an immutable versioned original with deterministic line & section anchors."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _require_zone_a_project(session, project_id, require_writable=False)
        doc = session.get(ZoneADocument, doc_id)
        if doc is None or doc.project_id != project_id:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Document '{doc_id}' not found in project '{project_id}'",
            )
        versions = list(
            session.scalars(
                select(ZoneADocumentVersion)
                .where(
                    ZoneADocumentVersion.doc_id == doc_id,
                    ZoneADocumentVersion.project_id == project_id,
                )
                .order_by(ZoneADocumentVersion.version_number.desc())
            ).all()
        )
        if not versions:
            raise AppError(
                status_code=404,
                code="DOC_VERSION_NOT_FOUND",
                message=f"No imported versions found for document '{doc_id}'",
            )

        if version_id:
            active = next((v for v in versions if v.version_id == version_id), None)
            if active is None:
                # Refuse falling back to latest version when historical version is missing.
                raise AppError(
                    status_code=404,
                    code="DOC_VERSION_NOT_FOUND",
                    message=f"Document version '{version_id}' is missing or unavailable",
                )
        else:
            active = versions[0]

    raw_sections = json.loads(active.sections_json)
    raw_lines = json.loads(active.lines_json)
    sections = [DocumentSectionItem.model_validate(s) for s in raw_sections]
    lines = [DocumentLineItem.model_validate(ln) for ln in raw_lines]

    highlighted: HighlightedLineRange | None = None
    if section_id:
        sec_match = next((s for s in sections if s.section_id == section_id), None)
        if sec_match is not None:
            highlighted = HighlightedLineRange(
                start_line=sec_match.start_line,
                end_line=sec_match.end_line,
                section_id=sec_match.section_id,
            )

    return ZoneADocumentDetailData(
        doc_id=doc.doc_id,
        project_id=doc.project_id,
        folder_path=doc.folder_path,
        filename=doc.filename,
        title=doc.title,
        file_format=doc.file_format,
        is_deprecated=bool(doc.is_deprecated),
        is_frozen=bool(doc.is_frozen),
        active_version=_serialize_version(active),
        versions=[_serialize_version(v) for v in versions],
        sections=sections,
        lines=lines,
        highlighted_range=highlighted,
        editable=False,
    )


def _serialize_task(row: ZoneAMigrationTask) -> ZoneAMigrationTaskItem:
    return ZoneAMigrationTaskItem(
        task_id=row.task_id,
        project_id=row.project_id,
        doc_id=row.doc_id,
        version_id=row.version_id,
        job_id=row.job_id,
        status=row.status,  # type: ignore[arg-type]
        stage=row.stage,
        attempt_count=int(row.attempt_count),
        error_code=row.error_code,
        error_detail=row.error_detail,
        created_at_utc=_format_utc(row.created_at),
        updated_at_utc=_format_utc(row.updated_at),
    )


def list_zone_a_migration_tasks(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    status: str | None = None,
    doc_id: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> PaginatedData[ZoneAMigrationTaskItem]:
    """Return paginated Zone A migration tasks scoped to `project_id`."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _require_zone_a_project(session, project_id, require_writable=False)
        stmt = select(ZoneAMigrationTask).where(ZoneAMigrationTask.project_id == project_id)
        if status:
            stmt = stmt.where(ZoneAMigrationTask.status == status)
        if doc_id:
            stmt = stmt.where(ZoneAMigrationTask.doc_id == doc_id)
        rows = list(
            session.scalars(
                stmt.order_by(
                    ZoneAMigrationTask.updated_at.desc(), ZoneAMigrationTask.task_id.asc()
                )
            ).all()
        )
    total = len(rows)
    total_pages = ceil(total / page_size) if total > 0 else 0
    start = (page - 1) * page_size
    return PaginatedData(
        items=[_serialize_task(r) for r in rows[start : start + page_size]],
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
    )


def retry_zone_a_migration_task(
    engine: Engine,
    project_id: str,
    task_id: str,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ZoneAMigrationTaskItem:
    """Retry a failed/verify_warning migration task while preserving history."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _require_zone_a_project(session, project_id, require_writable=True)
        task = session.get(ZoneAMigrationTask, task_id)
        if task is None or task.project_id != project_id:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Migration task '{task_id}' not found in project '{project_id}'",
            )
        if task.status not in {"failed", "verify_warning"}:
            raise AppError(
                status_code=409,
                code="TASK_NOT_RETRYABLE",
                message=f"Migration task status '{task.status}' cannot be retried",
            )
        task.attempt_count = int(task.attempt_count) + 1
        task.status = "pending"
        task.stage = "queued"
        task.error_code = None
        task.error_detail = None
        task.updated_at = ts
        doc = session.get(ZoneADocument, task.doc_id)
        if doc is not None:
            doc.migration_status = "pending"
            doc.updated_at = ts
        retry_dedupe = f"{task.dedupe_key}:r{task.attempt_count}"
        ver_id = task.version_id
        doc_id = task.doc_id
        attempt = int(task.attempt_count)
        session.commit()

    job = submit_job(
        engine,
        SubmitJobInput(
            project_id=project_id,
            kind="zone_a.migrate",
            dedupe_key=retry_dedupe,
            input_version=f"retry-{attempt}",
            idempotent=True,
            payload={"doc_id": doc_id, "version_id": ver_id, "task_id": task_id},
        ),
        user_id=actor.user.user_id,
        now=ts,
    )
    with session_factory() as session:
        refreshed = session.get(ZoneAMigrationTask, task_id)
        assert refreshed is not None
        refreshed.job_id = job.job_id
        session.commit()
        return _serialize_task(refreshed)
