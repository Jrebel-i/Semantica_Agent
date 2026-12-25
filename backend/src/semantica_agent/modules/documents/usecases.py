"""Zone A multi-folder tree, batch document import, deduplication, and versioned reader."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from datetime import datetime, timedelta
from math import ceil
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, and_, delete, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session, defer, object_session, selectinload

from semantica_agent.config import Settings, zone_a_active_horizon_seconds
from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_PLATFORM_LLM_SK,
    resolve_credential_secret,
)
from semantica_agent.modules.documents.migrator import (
    DualModelCallError,
    DualModelMigrationClient,
    audit_dual_model_outputs,
)
from semantica_agent.modules.documents.models import (
    ZoneAConceptMention,
    ZoneADocument,
    ZoneADocumentVersion,
    ZoneAFolder,
    ZoneAMigrationBatch,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.parser import (
    PARSER_VERSION,
    normalize_folder_path,
    parse_document_bytes,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _record_audit,
    _utc_now,
)
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session
from semantica_agent.modules.operations.model_policy import resolve_model_policy
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.modules.projects.models import Project

from . import (
    batches,
    notices,
    references,
    review,
    semantic_migration,
    semantic_v2_compat,
    snapshots,
)
from .checkpoints import (
    STAGE1_PROTOCOL_V2,
    STAGE1_PROTOCOL_V3,
    Checkpoints,
    Superseded,
    is_frozen_replacement,
    latest_migration_call,
    stage1_limits,
)
from .preflight import lint_zone_a_document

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
    effective_version_id: str | None = None
    migration_status: MigrationStatus
    is_deprecated: bool = False
    is_frozen: bool = False
    latest_task_id: str | None = None
    partial_quarantine: bool = False
    quarantined_count: int = 0
    quarantined_sources: list[dict[str, Any]] = Field(default_factory=list)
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

    snapshot_sha256: str | None = None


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


class ZoneAConceptMentionItem(BaseModel):
    """Extracted and line-anchored Zone A concept/rule mention."""

    mention_id: str
    parser_version: str
    section_id: str
    start_line: int
    end_line: int
    start_offset: int | None = None
    end_offset: int | None = None
    normalized_term: str
    triage_category: str
    mention_role: str
    summary_claim: str
    unresolved_terms: list[str] = Field(default_factory=list)
    business_domain: str = ""
    applicable_scope: str = ""
    effective_from: str | None = None
    effective_to: str | None = None
    statement_type: str = ""
    source_authority: str | None = None
    matched_entity_ref: str | None = None


class UpdateDocumentFlagsInput(BaseModel):
    """Payload for PATCH /api/v1/knowledge/{project_id}/zone-a/documents/{doc_id}/flags."""

    is_deprecated: bool | None = None
    is_frozen: bool | None = None


class BatchProgress(BaseModel):
    number: int
    stage: str
    start_line: int
    end_line: int
    start_offset: int | None = None
    end_offset: int | None = None
    page_number: int | None = None
    paragraph_index: int | None = None
    context: list[dict[str, Any]]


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
    failure_stage: str | None = None
    outstanding_call_id: str | None = None
    batches: list[BatchProgress] = Field(default_factory=list)
    completed_stages: list[str] = Field(default_factory=list)
    generate_model: str | None = None
    verify_model: str | None = None
    candidate_manifest_sha256: str | None = None
    legacy_baseline: bool = False
    stale_ignored: bool = False
    requires_human_review: bool = True
    partial_quarantine: bool = False
    quarantined_count: int = 0
    quarantined_sources: list[dict[str, Any]] = Field(default_factory=list)
    error_code: str | None = None
    error_detail: str | None = None
    created_at_utc: str
    updated_at_utc: str


class BusinessQuestion(BaseModel):
    kind: Literal["scope", "definition", "calculation", "condition", "exception"]
    question: str
    impact: str
    start_line: int
    end_line: int
    first: str
    second: str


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
    published_version_id: str | None = None
    effective_version_id: str | None = None
    active_version: DocumentVersionSummary
    versions: list[DocumentVersionSummary]
    sections: list[DocumentSectionItem]
    lines: list[DocumentLineItem]
    highlighted_range: HighlightedLineRange | None = None
    outbound_hints: list[dict[str, Any]] = Field(default_factory=list)
    parser_warnings: list[dict[str, Any]] = Field(default_factory=list)
    latest_task: ZoneAMigrationTaskItem | None = None
    structured_candidates: list[dict[str, Any]] = Field(default_factory=list)
    verification_diffs: list[dict[str, Any]] = Field(default_factory=list)
    business_questions: list[BusinessQuestion] | None = None
    review_notices: list[dict[str, Any]] = Field(default_factory=list)
    pending_verification_items: list[dict[str, Any]] = Field(default_factory=list)
    mentions: list[ZoneAConceptMentionItem] = Field(default_factory=list)
    requires_human_review: bool = True
    partial_quarantine: bool = False
    quarantined_count: int = 0
    quarantined_sources: list[dict[str, Any]] = Field(default_factory=list)
    candidate_manifest_sha256: str | None = None
    editable: bool = False


def _require_zone_a_project(session, project_id: str, *, require_writable: bool) -> Project:  # type: ignore[no-untyped-def]
    project = session.get(Project, project_id)
    if project is None:
        raise AppError(
            status_code=404,
            code="NOT_FOUND",
            message=f"Project '{project_id}' not found",
        )
    if require_writable:
        from semantica_agent.modules.builds.document_policy import guard_write

        guard_write(session, project_id)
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


def _effective_versions(session: Session, project_id: str) -> dict[str, str]:
    from semantica_agent.modules.builds.views import effective_document_versions

    return effective_document_versions(session, project_id)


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
            effective = _effective_versions(session, project_id) if docs else {}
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
    task_ids = [d.latest_task_id for d in page_items if d.latest_task_id]
    with session_factory() as session:
        quarantine_by_task = (
            {
                key: _quarantine_fields(_safe_json_obj(raw, {}))
                for key, raw in session.execute(
                    select(
                        ZoneAMigrationTask.task_id, ZoneAMigrationTask.verification_payload_json
                    ).where(
                        ZoneAMigrationTask.project_id == project_id,
                        ZoneAMigrationTask.task_id.in_(task_ids),
                    )
                )
            }
            if task_ids
            else {}
        )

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
                effective_version_id=effective.get(d.doc_id),
                migration_status=d.migration_status,  # type: ignore[arg-type]
                is_deprecated=bool(d.is_deprecated),
                is_frozen=bool(d.is_frozen),
                latest_task_id=d.latest_task_id,
                **quarantine_by_task.get(d.latest_task_id, {}),
                updated_at_utc=_format_utc(d.updated_at),
            )
            for d in page_items
        ],
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
    )


def _ensure_migration_job(
    session: Session,
    task: ZoneAMigrationTask,
    version: ZoneADocumentVersion,
    *,
    user_id: str,
    now: datetime,
    repair: bool = False,
) -> bool:
    """Link the current attempt in the caller's transaction, including pre-fix orphans."""
    attempt = task.attempt_count
    key = task.dedupe_key if attempt == 1 else f"{task.dedupe_key}:r{attempt}"
    payload = {"doc_id": task.doc_id, "version_id": task.version_id, "task_id": task.task_id}
    if attempt == 1:
        payload["content_sha256"] = version.content_sha256
    if repair:
        # Interrupted retries may still reference an earlier attempt. Only a missing
        # job or a rejected kind is known to have had no migration side effects.
        matching = select(BackgroundJob).where(
            BackgroundJob.project_id == task.project_id,
            BackgroundJob.kind == "zone_a.migrate",
            BackgroundJob.dedupe_key == key,
        )
        existing = (
            session.scalar(matching.where(BackgroundJob.job_id == task.job_id))
            if task.job_id
            else None
        )
        if existing is None:
            existing = session.scalar(matching.order_by(BackgroundJob.created_at.desc()).limit(1))
        if existing is not None and not (
            existing.state == "failed" and existing.error_code == "UNKNOWN_JOB_KIND"
        ):
            if existing.job_id == task.job_id:
                return False
            if _safe_json_obj(existing.payload_json, None) != payload:
                raise AppError(
                    status_code=409,
                    code="JOB_ALREADY_ACTIVE",
                    message="Migration job belongs to a different task",
                )
            task.job_id = existing.job_id
            return True

    try:
        job = submit_job_in_session(
            session,
            SubmitJobInput(
                project_id=task.project_id,
                kind="zone_a.migrate",
                dedupe_key=key,
                input_version=f"v{version.version_number}" if attempt == 1 else f"retry-{attempt}",
                payload=payload,
            ),
            user_id=user_id,
            now=now,
        )
        task.job_id = job.job_id
    except AppError as exc:
        # Another request may have repaired this attempt concurrently.
        if exc.code != "JOB_ALREADY_ACTIVE" or not exc.data:
            raise
        existing = session.get(BackgroundJob, exc.data["existing_job_id"])
        if existing is None or _safe_json_obj(existing.payload_json, None) != payload:
            raise
        task.job_id = existing.job_id
    return True


def _duplicate_upload(
    session: Session,
    version: ZoneADocumentVersion,
    *,
    filename: str,
    folder_path: str,
    user_id: str,
    now: datetime,
) -> ZoneABatchUploadItemResult:
    task = session.scalar(
        select(ZoneAMigrationTask)
        .where(ZoneAMigrationTask.version_id == version.version_id)
        .order_by(ZoneAMigrationTask.stale_ignored.asc(), ZoneAMigrationTask.created_at.desc())
        .with_for_update()
    )
    if task is not None and task.status == "pending":
        _ensure_migration_job(session, task, version, user_id=user_id, now=now, repair=True)
    session.commit()
    return ZoneABatchUploadItemResult(
        filename=filename,
        folder_path=folder_path,
        outcome="duplicate",
        doc_id=version.doc_id,
        version_id=version.version_id,
        version_number=version.version_number,
        task_id=task.task_id if task else None,
        job_id=task.job_id if task else None,
        content_sha256=version.content_sha256,
        message="Duplicate content detected; reused existing version",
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
            _require_zone_a_project(session, project_id, require_writable=True)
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
                    results.append(
                        _duplicate_upload(
                            session,
                            existing_ver,
                            filename=display_name,
                            folder_path=normalized_folder,
                            user_id=actor.user.user_id,
                            now=ts,
                        )
                    )
                    duplicate_count += 1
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
                outbound_hints_json=json.dumps(parsed.outbound_hints, ensure_ascii=False),
                parser_warnings_json=json.dumps(parsed.parser_warnings, ensure_ascii=False),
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
                session.flush()
                _ensure_migration_job(
                    session, task_row, version_row, user_id=actor.user.user_id, now=ts
                )
                session.commit()
            except IntegrityError:
                session.rollback()
                _require_zone_a_project(session, project_id, require_writable=True)
                dup_ver = session.scalar(
                    select(ZoneADocumentVersion).where(
                        ZoneADocumentVersion.doc_id == doc.doc_id,
                        ZoneADocumentVersion.content_sha256 == content_sha256,
                        ZoneADocumentVersion.parser_version == PARSER_VERSION,
                    )
                )
                if dup_ver is not None:
                    results.append(
                        _duplicate_upload(
                            session,
                            dup_ver,
                            filename=display_name,
                            folder_path=normalized_folder,
                            user_id=actor.user.user_id,
                            now=ts,
                        )
                    )
                    duplicate_count += 1
                    continue
                raise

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
                job_id=task_row.job_id,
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
        snapshot_sha256=row.snapshot_sha256,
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
    start_line: int | None = None,
    settings: Settings | None = None,
    end_line: int | None = None,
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

        effective = _effective_versions(session, project_id)
        frozen = None
        if active.snapshot_sha256:
            frozen = snapshots.verified_payload(
                session, project_id, doc_id, active.version_id, active.snapshot_sha256
            )
            if (
                frozen["content_sha256"] != active.content_sha256
                or frozen["parser_version"] != active.parser_version
            ):
                raise AppError(
                    status_code=404, code="DOC_VERSION_NOT_FOUND", message="原始版本证据不可用"
                )
        version_task = session.scalar(
            select(ZoneAMigrationTask)
            .options(selectinload(ZoneAMigrationTask.batches))
            .where(
                ZoneAMigrationTask.project_id == project_id,
                ZoneAMigrationTask.version_id == active.version_id,
            )
            .order_by(ZoneAMigrationTask.stale_ignored.asc(), ZoneAMigrationTask.created_at.desc())
        )
        serialized_task = (
            _serialize_task(
                version_task,
                timeout_seconds=(settings.zone_a_migration_timeout_seconds if settings else 180),
            )
            if version_task is not None
            else None
        )
        mention_rows = list(
            session.scalars(
                select(ZoneAConceptMention)
                .where(
                    ZoneAConceptMention.project_id == project_id,
                    ZoneAConceptMention.version_id == active.version_id,
                )
                .order_by(
                    ZoneAConceptMention.start_line.asc(), ZoneAConceptMention.mention_id.asc()
                )
            ).all()
        )

    raw_sections = frozen["sections"] if frozen else json.loads(active.sections_json)
    raw_lines = frozen["lines"] if frozen else json.loads(active.lines_json)
    sections = [DocumentSectionItem.model_validate(s) for s in raw_sections]
    lines = [DocumentLineItem.model_validate(ln) for ln in raw_lines]

    highlighted: HighlightedLineRange | None = None
    if section_id:
        sec_match = next((s for s in sections if s.section_id == section_id), None)
        if sec_match is None or (not version_id and len(versions) > 1):
            raise AppError(
                status_code=422, code="DOC_INVALID_RANGE", message="请明确原文版本并核对章节"
            )
        highlighted = HighlightedLineRange(
            start_line=sec_match.start_line,
            end_line=sec_match.end_line,
            section_id=sec_match.section_id,
        )

    if start_line is not None or end_line is not None:
        anchor = next((line for line in lines if line.line_no == start_line), None)
        if (
            not version_id
            or not start_line
            or not end_line
            or not anchor
            or end_line < start_line
            or not lines
            or end_line > lines[-1].line_no
            or (
                section_id
                and (
                    not highlighted
                    or start_line < highlighted.start_line
                    or end_line > highlighted.end_line
                )
            )
        ):
            raise AppError(
                status_code=422, code="DOC_INVALID_RANGE", message="原文行号与指定版本或章节不符"
            )
        highlighted = HighlightedLineRange(
            start_line=start_line, end_line=end_line, section_id=anchor.section_id
        )
    gen_payload = _safe_json_obj(version_task.generated_payload_json if version_task else None, {})
    ver_payload = _safe_json_obj(
        version_task.verification_payload_json if version_task else None, {}
    )
    candidates_list = (
        ver_payload.get("candidates")
        if isinstance(ver_payload.get("candidates"), list)
        else gen_payload.get("candidates", [])
    )
    diffs_list = (
        ver_payload.get("verification_diffs")
        if isinstance(ver_payload.get("verification_diffs"), list)
        else []
    )
    pending_list = (
        ver_payload.get("pending_verification_items")
        if isinstance(ver_payload.get("pending_verification_items"), list)
        else gen_payload.get("pending_verification_items", [])
    )
    outbound_hints = _safe_json_obj(active.outbound_hints_json, [])
    parser_warnings = _safe_json_obj(active.parser_warnings_json, [])

    if frozen:
        candidates_list = frozen["candidates"]
        outbound_hints = frozen["outbound_hints"]
        parser_warnings = frozen["parser_warnings"]
    preflight_notices = [
        notice.as_dict() for notice in lint_zone_a_document(lines, sections, outbound_hints)
    ]
    existing_review_notices = ver_payload.get("review_notices", [])
    review_notice_items = (
        list(existing_review_notices) if isinstance(existing_review_notices, list) else []
    )
    review_notice_items.extend(preflight_notices)
    return ZoneADocumentDetailData(
        doc_id=doc.doc_id,
        project_id=doc.project_id,
        folder_path=doc.folder_path,
        filename=doc.filename,
        title=doc.title,
        file_format=doc.file_format,
        is_deprecated=bool(doc.is_deprecated),
        is_frozen=bool(doc.is_frozen),
        published_version_id=doc.published_version_id,
        effective_version_id=effective.get(doc.doc_id),
        active_version=_serialize_version(active),
        versions=[_serialize_version(v) for v in versions],
        sections=sections,
        lines=lines,
        highlighted_range=highlighted,
        outbound_hints=outbound_hints if isinstance(outbound_hints, list) else [],
        parser_warnings=parser_warnings if isinstance(parser_warnings, list) else [],
        latest_task=serialized_task,
        structured_candidates=candidates_list if isinstance(candidates_list, list) else [],
        business_questions=ver_payload.get("business_questions"),
        review_notices=review_notice_items,
        verification_diffs=review.feedback(diffs_list),
        pending_verification_items=review.feedback(pending_list, pending=True)
        if isinstance(pending_list, list)
        else [],
        mentions=[ZoneAConceptMentionItem.model_validate(m) for m in frozen["mentions"]]
        if frozen
        else [
            ZoneAConceptMentionItem(
                mention_id=m.mention_id,
                parser_version=m.parser_version,
                section_id=m.section_id,
                start_line=int(m.start_line),
                end_line=int(m.end_line),
                normalized_term=m.normalized_term,
                start_offset=m.start_offset,
                end_offset=m.end_offset,
                triage_category=m.triage_category,
                mention_role=m.mention_role,
                summary_claim=m.summary_claim,
                unresolved_terms=[str(x) for x in _safe_json_obj(m.unresolved_terms_json, [])],
                business_domain=m.business_domain,
                applicable_scope=m.applicable_scope,
                effective_from=m.effective_from,
                effective_to=m.effective_to,
                statement_type=m.statement_type,
                source_authority=m.source_authority,
                matched_entity_ref=m.matched_entity_ref,
            )
            for m in mention_rows
        ],
        requires_human_review=(
            bool(version_task.requires_human_review) if version_task is not None else True
        ),
        **_quarantine_fields(ver_payload),
        candidate_manifest_sha256=(
            version_task.candidate_manifest_sha256 if version_task is not None else None
        ),
        editable=False,
    )


def _safe_json_obj(raw: str | None, fallback: Any) -> Any:
    if not raw:
        return fallback
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return fallback


def _quarantine_fields(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict) or not payload.get("partial_quarantine"):
        return {}
    from semantica_agent.semantic_audit.quarantine import stage1_entry_quarantinable, valid_span

    sources = payload.get("quarantined_sources")
    if (
        payload["partial_quarantine"] is not True
        or not isinstance(sources, list)
        or not sources
        or not all(valid_span(s) and stage1_entry_quarantinable(s) for s in sources)
    ):
        raise snapshots._invalid()
    return dict(
        partial_quarantine=True, quarantined_count=len(sources), quarantined_sources=sources
    )


def _call_is_active(task: ZoneAMigrationTask, now: datetime, *, timeout_seconds: int = 180) -> bool:
    # Allow a full gateway timeout plus a grace period for a lost worker.
    # Legacy calls have no plan and already require operator reconciliation.
    return bool(
        task.outstanding_call_id
        and task.batch_plan_sha256
        and task.stage in {"generating", "verifying"}
        and now
        < _utc_now(task.updated_at)
        + timedelta(seconds=zone_a_active_horizon_seconds(timeout_seconds))
    )


def _serialize_task(
    row: ZoneAMigrationTask, *, timeout_seconds: int = 180
) -> ZoneAMigrationTaskItem:
    completed = _safe_json_obj(row.completed_stages_json, [])
    verification = _safe_json_obj(row.verification_payload_json, {})
    outstanding = (
        None
        if _call_is_active(row, _utc_now(), timeout_seconds=timeout_seconds)
        else row.outstanding_call_id
    )
    if (
        outstanding is None
        and row.status == "failed"
        and row.error_code == "MODEL_USAGE_OVERRUN"
        and not row.stale_ignored
    ):
        sess = object_session(row)
        if sess is not None:
            unreconciled = _unreconciled_overrun_call_ids(sess, row.project_id, row.task_id)
            if unreconciled:
                outstanding = unreconciled[0]
    return ZoneAMigrationTaskItem(
        task_id=row.task_id,
        project_id=row.project_id,
        doc_id=row.doc_id,
        version_id=row.version_id,
        job_id=row.job_id,
        status=row.status,  # type: ignore[arg-type]
        stage=row.stage,
        attempt_count=int(row.attempt_count),
        failure_stage=row.failure_stage,
        outstanding_call_id=outstanding,
        batches=[
            BatchProgress(
                number=b.number,
                stage=b.stage,
                **{k: v for k, v in json.loads(b.anchor_json).items() if k != "_execution"},
            )
            for b in row.batches
        ],
        completed_stages=[str(x) for x in completed] if isinstance(completed, list) else [],
        generate_model=row.generate_model,
        verify_model=row.verify_model,
        candidate_manifest_sha256=row.candidate_manifest_sha256,
        legacy_baseline=bool(row.legacy_baseline),
        stale_ignored=bool(row.stale_ignored),
        requires_human_review=bool(row.requires_human_review),
        **_quarantine_fields(verification),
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
    settings: Settings | None = None,
) -> PaginatedData[ZoneAMigrationTaskItem]:
    """Return paginated Zone A migration tasks scoped to `project_id`."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        _require_zone_a_project(session, project_id, require_writable=False)
        filters = [ZoneAMigrationTask.project_id == project_id]
        if status:
            filters.append(ZoneAMigrationTask.status == status)
        if doc_id:
            filters.append(ZoneAMigrationTask.doc_id == doc_id)
        total = session.scalar(select(func.count(ZoneAMigrationTask.task_id)).where(*filters))
        stmt = (
            select(ZoneAMigrationTask)
            .options(
                selectinload(ZoneAMigrationTask.batches),
                defer(ZoneAMigrationTask.generated_payload_json),
            )
            .where(*filters)
            .order_by(ZoneAMigrationTask.updated_at.desc(), ZoneAMigrationTask.task_id.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = session.scalars(stmt).all()
        timeout_seconds = settings.zone_a_migration_timeout_seconds if settings is not None else 180
        items = [_serialize_task(r, timeout_seconds=timeout_seconds) for r in rows]
    total_pages = ceil(total / page_size) if total > 0 else 0
    return PaginatedData(
        items=items,
        page=page,
        page_size=page_size,
        total=total,
        total_pages=total_pages,
    )


def _migration_source(session, settings, doc, version, project_type, lines):
    facts, wave3_facts, target_bodies = references.checks_with_wave3(
        session, settings, doc, project_type, lines
    )
    lineage = []
    if project_type == "warehouse":
        from ..warehouse.usecases import migration_lineage

        lineage = migration_lineage(session, settings, doc.project_id, facts)
    notes = notices.collect(lines, facts, lineage)
    result = dict(
        project_id=doc.project_id,
        project_type=project_type,
        doc_id=doc.doc_id,
        version_id=version.version_id,
        filename=doc.filename,
        reference_checks=facts,
        review_notices=notes,
        linked_excerpts=notices.excerpts(
            session, doc.project_id, lines, facts, notes, bodies=target_bodies
        ),
    )
    result["_wave4_notices"] = notices.collect(lines, facts, lineage, policy="wave4")
    if wave3_facts is not None:
        wave3_notes = notices.collect(lines, wave3_facts, lineage, policy="wave4")
        result["_wave3_replay"] = dict(
            reference_checks=wave3_facts,
            review_notices=wave3_notes,
            linked_excerpts=notices.excerpts(
                session,
                doc.project_id,
                lines,
                wave3_facts,
                wave3_notes,
                bodies=target_bodies,
            ),
        )
    return result


def _window_replacement(session, settings, task, doc, version, project_type):
    batch = task.batches[0]
    receipt = _safe_json_obj(batch.generated_json, None)
    lines = _safe_json_obj(version.lines_json, [])
    config = session.get(PlatformModelConfig, "default")
    if not (
        settings
        and config
        and config.base_url
        and config.default_distill_model
        and task.batch_plan_sha256
        and task.outstanding_call_id is None
        and task.verification_payload_json is None
        and _safe_json_obj(task.completed_stages_json, None) == ["generated"]
        and batch.number == 1
        and batch.stage == "verify_failed"
        and batch.verified_json is None
        and isinstance(receipt, dict)
        and not receipt.get("truncated")
        and all(
            isinstance(receipt.get(k), list) and all(isinstance(i, dict) for i in receipt[k])
            for k in batches.EMPTY
        )
        and all(batches.valid_mention(m) for m in receipt["mentions"])
        and lines
        and _safe_json_obj(batch.anchor_json, None) == batches.Piece(lines, []).anchor()
        and "\n".join(r["text"] for r in lines) == version.normalized_text
    ):
        return None
    source = _migration_source(session, settings, doc, version, project_type, lines)
    names = (
        config.default_distill_model.strip(),
        (config.default_verify_model or config.default_distill_model).strip(),
    )
    try:
        _, (_, pieces, digest), _ = batches.migration_plan(
            settings,
            names,
            source,
            lines,
            _safe_json_obj(version.sections_json, None),
            version.parser_version,
            version.content_sha256,
            config.base_url.strip(),
            None,
            False,
        )
    except DualModelCallError:
        return None
    if len(pieces) > 1 and digest != task.batch_plan_sha256:
        return names, pieces, digest
    return None


def _has_semantic_calls(session, task_id):
    return (
        session.scalar(
            select(ZoneAMigrationCall.call_id)
            .where(
                ZoneAMigrationCall.task_id == task_id,
                ZoneAMigrationCall.role.in_(("primary", "verifier_1", "verifier_2")),
            )
            .limit(1)
        )
        is not None
    )


def _frozen_protocol(session, task, settings):
    protocols = set()
    for batch in task.batches:
        anchor = _safe_json_obj(batch.anchor_json, None)
        if not isinstance(anchor, dict):
            return "invalid"
        execution = anchor.get("_execution", {})
        if not isinstance(execution, dict):
            return "invalid"
        protocol = execution.get("protocol")
        if "_execution" in anchor and protocol not in (STAGE1_PROTOCOL_V2, STAGE1_PROTOCOL_V3):
            return "invalid"
        protocols.add(protocol)
    if len(protocols) > 1:
        return "invalid"
    if protocols and None not in protocols:
        return protocols.pop()
    if _has_semantic_calls(session, task.task_id):
        return STAGE1_PROTOCOL_V2
    if any(b.generated_json or b.verified_json for b in task.batches) or session.scalar(
        select(ZoneAMigrationCall.call_id).filter_by(task_id=task.task_id, role="").limit(1)
    ):
        return "legacy"
    if task.batch_plan_sha256:
        return "unmarked"
    return (
        STAGE1_PROTOCOL_V3
        if settings and settings.stage1_verification_protocol == "semantic_v2"
        else "legacy"
    )


def _call_reconciled_exists(project_id: str, task_id: str):
    return (
        select(AuthAuditLog)
        .where(
            AuthAuditLog.action == "zone_a_call_reconciled",
            or_(
                and_(
                    AuthAuditLog.project_id == project_id,
                    AuthAuditLog.target_id == task_id,
                    AuthAuditLog.reason_code == ZoneAMigrationCall.call_id,
                ),
                AuthAuditLog.reason_code == f"{project_id}:{task_id}:" + ZoneAMigrationCall.call_id,
            ),
        )
        .exists()
    )


def _has_unreconciled_unknown_calls(
    session: Session, project_id: str, task_id: str, *, exclude_call_id: str | None = None
) -> bool:
    unknown = (
        select(ZoneAMigrationCall.call_id)
        .filter_by(task_id=task_id, state="unknown")
        .where(~_call_reconciled_exists(project_id, task_id))
    )
    if exclude_call_id is not None:
        unknown = unknown.where(ZoneAMigrationCall.call_id != exclude_call_id)
    return bool(session.scalar(select(unknown.exists())))


def _overrun_calls_query(task_id: str):
    return (
        select(ZoneAMigrationCall.call_id)
        .filter_by(task_id=task_id, error_code="MODEL_USAGE_OVERRUN")
        .order_by(ZoneAMigrationCall.created_at.desc(), ZoneAMigrationCall.call_id.desc())
    )


def _overrun_call_ids(session: Session, task_id: str) -> list[str]:
    return list(session.scalars(_overrun_calls_query(task_id)))


def _unreconciled_overrun_call_ids(session: Session, project_id: str, task_id: str) -> list[str]:
    return list(
        session.scalars(
            _overrun_calls_query(task_id).where(~_call_reconciled_exists(project_id, task_id))
        )
    )


def _reconcile_call(
    session: Session,
    task: ZoneAMigrationTask,
    call_id: str,
    *,
    project_id: str,
    actor: SessionData,
    request_id: str,
    now: datetime,
) -> None:
    _record_audit(
        session,
        action="zone_a_call_reconciled",
        outcome="retry",
        request_id=request_id,
        now=now,
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=actor.session_id,
        project_id=project_id,
        target_id=task.task_id,
        reason_code=call_id,
    )
    call = session.get(ZoneAMigrationCall, call_id)
    if call and call.task_id == task.task_id and call.state == "sent":
        call.state = "unknown"
        call.error_code = "MODEL_RESULT_UNKNOWN"
        call.updated_at = now
    if task.outstanding_call_id == call_id:
        task.outstanding_call_id = None


def retry_zone_a_migration_task(
    engine: Engine,
    project_id: str,
    task_id: str,
    *,
    actor: SessionData,
    reconciled_call_id: str | None = None,
    request_id: str,
    now: datetime | None = None,
    settings: Settings | None = None,
) -> ZoneAMigrationTaskItem:
    """Retry a failed/verify_warning migration task while preserving history."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    timeout_seconds = settings.zone_a_migration_timeout_seconds if settings is not None else 180
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)
    with session_factory() as session:
        project = _require_zone_a_project(session, project_id, require_writable=True)
        task = session.get(ZoneAMigrationTask, task_id, with_for_update=True)
        if task is None or task.project_id != project_id:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Migration task '{task_id}' not found in project '{project_id}'",
            )
        version = session.get(ZoneADocumentVersion, task.version_id)
        if version is None:
            raise AppError(
                status_code=404,
                code="DOC_VERSION_NOT_FOUND",
                message="Document version for migration task is missing",
            )
        if _call_is_active(task, ts, timeout_seconds=timeout_seconds):
            raise AppError(status_code=409, code="MODEL_CALL_ACTIVE", message="模型调用尚在进行")
        overrun_ids = (
            _overrun_call_ids(session, task_id) if task.error_code == "MODEL_USAGE_OVERRUN" else []
        )
        unreconciled_overruns = (
            _unreconciled_overrun_call_ids(session, project_id, task_id)
            if task.error_code == "MODEL_USAGE_OVERRUN"
            else []
        )
        reconciling_overrun = (
            task.outstanding_call_id is None
            and task.status == "failed"
            and task.error_code == "MODEL_USAGE_OVERRUN"
            and reconciled_call_id is not None
            and reconciled_call_id in unreconciled_overruns
        )
        if (
            reconciled_call_id is not None
            and reconciled_call_id != task.outstanding_call_id
            and not reconciling_overrun
        ):
            raise AppError(
                status_code=409, code="STALE_RECONCILIATION", message="任务已更新，请重新核对"
            )
        if task.status == "pending" and _ensure_migration_job(
            session, task, version, user_id=actor.user.user_id, now=ts, repair=True
        ):
            session.commit()
            return _serialize_task(task, timeout_seconds=timeout_seconds)
        uncertain = task.outstanding_call_id is not None
        if uncertain and reconciled_call_id != task.outstanding_call_id:
            raise AppError(
                status_code=409,
                code="MODEL_RESULT_UNKNOWN",
                message="请先核对本次网关调用结果，再确认是否重试",
            )
        if task.status not in {"failed", "verify_warning"} and not uncertain:
            raise AppError(
                status_code=409,
                code="TASK_NOT_RETRYABLE",
                message=f"Migration task status '{task.status}' cannot be retried",
            )
        if task.stale_ignored:
            raise AppError(status_code=409, code="TASK_NOT_RETRYABLE", message="请使用最新任务")
        budget_error = task.error_code in {"MODEL_USAGE_OVERRUN", "MIGRATION_BUDGET_EXHAUSTED"}
        window_error = task.status == "failed" and task.error_code == "MODEL_WINDOW_EXCEEDED"
        semantic_replan_error = task.status == "failed" and task.error_code in {
            "MODEL_WINDOW_EXCEEDED",
            "MIGRATION_MODEL_OUTPUT_LIMIT",
            "BATCH_PLAN_CHANGED",
        }
        reconciling_outstanding = uncertain and reconciled_call_id == task.outstanding_call_id
        other_unreconciled = _has_unreconciled_unknown_calls(
            session,
            project_id,
            task_id,
            exclude_call_id=reconciled_call_id if reconciling_outstanding else None,
        )
        remaining_unreconciled_overruns = [
            cid
            for cid in unreconciled_overruns
            if not (reconciling_overrun or reconciling_outstanding) or cid != reconciled_call_id
        ]
        overrun_reconciled = (
            task.error_code == "MODEL_USAGE_OVERRUN"
            and not other_unreconciled
            and not remaining_unreconciled_overruns
            and (reconciling_outstanding or reconciling_overrun or bool(overrun_ids))
        )
        if (
            (budget_error or semantic_replan_error)
            and not overrun_reconciled
            and (uncertain or _has_unreconciled_unknown_calls(session, project_id, task_id))
        ) or (
            task.status == "verify_warning"
            and not uncertain
            and _has_unreconciled_unknown_calls(session, project_id, task_id)
        ):
            raise AppError(
                status_code=409, code="MODEL_RESULT_UNKNOWN", message="未确认的调用禁止重新规划"
            )
        if budget_error:
            budget_replan = False
            if (
                task.error_code in {"MODEL_USAGE_OVERRUN", "MIGRATION_BUDGET_EXHAUSTED"}
                and settings is not None
                and settings.stage1_verification_protocol == "semantic_v2"
                and task.batch_plan_sha256
                and (task.error_code != "MODEL_USAGE_OVERRUN" or overrun_reconciled)
            ):
                try:
                    raw_lines = json.loads(version.lines_json)
                    raw_sections = json.loads(version.sections_json)
                    policy = resolve_model_policy(
                        engine, settings, stage2=False, protocol_version="semantic_v2"
                    )
                    _, current_digest = semantic_migration.prepare_plan(
                        settings,
                        policy,
                        raw_lines,
                        raw_sections,
                        version.parser_version,
                        version.content_sha256,
                        project.project_type,
                    )
                    budget_replan = current_digest != task.batch_plan_sha256
                except (AppError, DualModelCallError, TypeError, ValueError):
                    budget_replan = False
            if not budget_replan:
                raise AppError(
                    status_code=409,
                    code="TASK_NOT_RETRYABLE",
                    message="迁移用量超限，当前计划已终止",
                )
            semantic_replan_error = task.status == "failed"
        frozen_protocol = _frozen_protocol(session, task, settings)
        if (
            semantic_replan_error
            and frozen_protocol == STAGE1_PROTOCOL_V2
            and (not settings or settings.stage1_verification_protocol != "semantic_v2")
        ):
            raise AppError(
                status_code=409,
                code="TASK_NOT_RETRYABLE",
                message="历史语义任务须启用独立核验后重新规划",
            )
        semantic_window = semantic_replan_error and (
            frozen_protocol in (STAGE1_PROTOCOL_V2, STAGE1_PROTOCOL_V3, "invalid")
            or (
                frozen_protocol == "unmarked"
                and task.error_code == "BATCH_PLAN_CHANGED"
                and bool(settings and settings.stage1_verification_protocol == "semantic_v2")
            )
        )
        window_failure = semantic_window or (
            window_error and task.failure_stage == "verify" and len(task.batches) == 1
        )
        if window_failure or (task.status == "verify_warning" and not uncertain):
            doc = session.get(ZoneADocument, task.doc_id, with_for_update=True)
            if window_failure and (
                not doc
                or doc.latest_version_id != version.version_id
                or doc.project_id != project_id
                or version.doc_id != doc.doc_id
                or version.project_id != project_id
                or doc.published_version_id == version.version_id
            ):
                raise AppError(
                    status_code=409, code="TASK_NOT_RETRYABLE", message="版本已变更或已发布"
                )
            if doc and doc.latest_version_id == version.version_id:
                if (
                    doc.latest_task_id != task_id
                    or doc.is_frozen
                    or doc.is_deprecated
                    or version.snapshot_sha256
                    or task.candidate_manifest_sha256
                ):
                    raise AppError(
                        status_code=409,
                        code="TASK_NOT_RETRYABLE",
                        message="仅可重新提取当前可写的未发布警告版本",
                    )
                # A warning has two complete receipts. Keep them for audit, and
                # start a new pair under today's policy only on explicit retry.
                new_id = f"tsk_{uuid4().hex[:14]}"
                fresh = ZoneAMigrationTask(
                    task_id=new_id,
                    project_id=project_id,
                    doc_id=doc.doc_id,
                    version_id=version.version_id,
                    legacy_baseline=task.legacy_baseline,
                    dedupe_key=f"zone_a:review:{task_id}",
                    stage="queued",
                    status="pending",
                    attempt_count=task.attempt_count + 1,
                    created_by=actor.user.user_id,
                    created_at=ts,
                    updated_at=ts,
                )
                if (
                    window_failure
                    and not semantic_window
                    and not (
                        settings is not None
                        and settings.stage1_verification_protocol == "semantic_v2"
                    )
                ):
                    if (
                        settings is not None
                        and settings.stage1_verification_protocol == "legacy"
                        and "stage1_verification_protocol" in settings.model_fields_set
                    ):
                        raise AppError(
                            status_code=412,
                            code="MODEL_POLICY_INVALID",
                            message="新任务须启用独立语义核验",
                        )
                    replacement = _window_replacement(
                        session, settings, task, doc, version, project.project_type
                    )
                    if not replacement:
                        raise AppError(
                            status_code=409,
                            code="TASK_NOT_RETRYABLE",
                            message="缺少完整生成记录或无法安全缩小分片",
                        )
                    names, pieces, fresh.batch_plan_sha256 = replacement
                    fresh.generate_model, fresh.verify_model = names
                    fresh.batches = [
                        ZoneAMigrationBatch(
                            number=i, stage="pending", anchor_json=json.dumps(piece.anchor())
                        )
                        for i, piece in enumerate(pieces, 1)
                    ]
                if reconciling_outstanding or reconciling_overrun:
                    _reconcile_call(
                        session,
                        task,
                        reconciled_call_id,
                        project_id=project_id,
                        actor=actor,
                        request_id=request_id,
                        now=ts,
                    )
                task.stale_ignored = True
                task.stage = "stale_ignored"
                doc.latest_task_id = new_id
                doc.migration_status = version.migration_status = "pending"
                doc.updated_at = ts
                session.add(fresh)
                session.flush()
                _ensure_migration_job(session, fresh, version, user_id=actor.user.user_id, now=ts)
                _record_audit(
                    session,
                    action="zone_a_replan",
                    outcome="retry",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    project_id=project_id,
                    target_id=new_id,
                    reason_code=task_id,
                )
                session.commit()
                return _serialize_task(fresh, timeout_seconds=timeout_seconds)
        completed = _safe_json_obj(task.completed_stages_json, [])
        has_generated = isinstance(completed, list) and "generated" in completed
        if (
            not uncertain
            and task.error_code in {"MIGRATION_MODEL_OUTPUT_LIMIT", "INVALID_MENTION"}
            and task.failure_stage == "generate"
            and task.batch_plan_sha256
            and completed == []
            and task.generated_payload_json is None
            and task.verification_payload_json is None
            and len(task.batches) == 1
            and task.batches[0].stage == "generate_failed"
            and task.batches[0].generated_json is None
            and task.batches[0].verified_json is None
        ):
            if _has_unreconciled_unknown_calls(session, project_id, task_id):
                raise AppError(
                    status_code=409,
                    code="MODEL_RESULT_UNKNOWN",
                    message="未确认的调用禁止重新规划",
                )
            # Only an explicit retry with no reusable work may adopt the new plan.
            _record_audit(
                session,
                action="zone_a_replan",
                outcome="retry",
                request_id=request_id,
                now=ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                project_id=project_id,
                target_id=task_id,
                reason_code=task.batch_plan_sha256,
            )
            session.delete(task.batches[0])
            session.flush()
            session.expire(task, ["batches"])
            task.batch_plan_sha256 = None
        for batch in task.batches:
            if batch.stage.endswith("_failed") or batch.stage in {
                "generating",
                "verifying",
                "verify_warning",
            }:
                batch.stage = "generated" if batch.generated_json else "pending"
                if frozen_protocol == "legacy":
                    batch.verified_json = None
        if uncertain:
            _reconcile_call(
                session,
                task,
                reconciled_call_id,
                project_id=project_id,
                actor=actor,
                request_id=request_id,
                now=ts,
            )
        task.completed_stages_json = json.dumps(["generated"] if has_generated else [])
        task.attempt_count = int(task.attempt_count) + 1
        task.status = "pending"
        task.stage = "generated" if has_generated else "queued"
        task.failure_stage = None
        task.error_code = None
        task.error_detail = None
        task.updated_at = ts
        doc = session.get(ZoneADocument, task.doc_id)
        if doc is not None and doc.latest_version_id == version.version_id:
            doc.migration_status = "pending"
            doc.updated_at = ts
        _ensure_migration_job(session, task, version, user_id=actor.user.user_id, now=ts)
        session.commit()
        return _serialize_task(task, timeout_seconds=timeout_seconds)


def update_zone_a_document_flags(
    engine: Engine,
    project_id: str,
    doc_id: str,
    payload: UpdateDocumentFlagsInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ZoneADocumentListItem:
    """Toggle `is_deprecated` / `is_frozen` independently without altering migration_status."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        _require_zone_a_project(session, project_id, require_writable=True)
        session.get(Project, project_id, with_for_update=True)
        doc = session.get(ZoneADocument, doc_id, with_for_update=True)
        if doc is None or doc.project_id != project_id:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Document '{doc_id}' not found in project '{project_id}'",
            )
        if payload.is_deprecated is not None and doc.is_deprecated != payload.is_deprecated:
            if doc.published_version_id:
                version = session.get(ZoneADocumentVersion, doc.published_version_id)
                if version:
                    if not payload.is_deprecated:
                        snapshots.verified_payload(
                            session, project_id, doc_id, version.version_id, version.snapshot_sha256
                        )
                    snapshots.record_change(
                        session,
                        doc,
                        version,
                        "withdrawn" if payload.is_deprecated else "restored",
                        ts,
                    )
            doc.is_deprecated = bool(payload.is_deprecated)
        if payload.is_frozen is not None:
            doc.is_frozen = bool(payload.is_frozen)
        doc.updated_at = ts
        _record_audit(
            session,
            action="zone_a_document_flags_updated",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{project_id}:{doc_id}:dep={doc.is_deprecated}:frz={doc.is_frozen}",
        )
        session.commit()
        session.refresh(doc)
        effective = _effective_versions(session, project_id)
        task = session.get(ZoneAMigrationTask, doc.latest_task_id) if doc.latest_task_id else None
        verification = _safe_json_obj(task.verification_payload_json if task else None, {})
        return ZoneADocumentListItem(
            doc_id=doc.doc_id,
            project_id=doc.project_id,
            folder_path=doc.folder_path,
            filename=doc.filename,
            title=doc.title,
            file_format=doc.file_format,
            latest_version_id=doc.latest_version_id or "",
            latest_version_number=int(doc.latest_version_number),
            published_version_id=doc.published_version_id,
            effective_version_id=effective.get(doc.doc_id),
            migration_status=doc.migration_status,  # type: ignore[arg-type]
            is_deprecated=bool(doc.is_deprecated),
            is_frozen=bool(doc.is_frozen),
            latest_task_id=doc.latest_task_id,
            **_quarantine_fields(verification),
            updated_at_utc=_format_utc(doc.updated_at),
        )


def _completed(task: ZoneAMigrationTask | None) -> bool:
    """A delayed worker cannot reopen the candidate after another worker finished."""
    return bool(task and task.stage in {"import_confirmed", "staged_candidate", "stale_ignored"})


def execute_zone_a_migration_task(
    engine: Engine,
    settings: Settings,
    migration_client: DualModelMigrationClient,
    project_id: str,
    task_id: str,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ZoneAMigrationTaskItem:
    """Execute staged dual-model migration with checkpoint resume and stale-task protection."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    timeout_seconds = settings.zone_a_migration_timeout_seconds
    ts = _utc_now(now)
    session_factory = create_session_factory(engine)

    with session_factory() as session:
        proj = _require_zone_a_project(session, project_id, require_writable=True)
        task = session.get(ZoneAMigrationTask, task_id)
        if task is None or task.project_id != project_id:
            raise AppError(
                status_code=404,
                code="NOT_FOUND",
                message=f"Migration task '{task_id}' not found in project '{project_id}'",
            )
        if (
            _completed(task)
            or task.status in {"failed", "verify_warning"}
            or task.stage in {"generating", "verifying"}
        ):
            return _serialize_task(task, timeout_seconds=timeout_seconds)
        # Old checkpoints do not prove that the verifier returned its own
        # mention list. Reuse generation only and verify the original again.
        version = session.get(ZoneADocumentVersion, task.version_id)
        doc = session.get(ZoneADocument, task.doc_id)
        if (
            version is None
            or doc is None
            or version.doc_id != doc.doc_id
            or (version.project_id != project_id or doc.project_id != project_id)
        ):
            raise AppError(
                status_code=404,
                code="DOC_VERSION_NOT_FOUND",
                message="Document or version for migration task is missing",
            )

        project_type = proj.project_type
        doc_id = doc.doc_id
        version_id = version.version_id
        version_number = int(version.version_number)
        frozen_digest = task.batch_plan_sha256
        renew_verifier = (
            task.stage == "generated"
            and task.status == "pending"
            and not task.outstanding_call_id
            and len(task.batches) == 1
            and task.batches[0].stage == "generated"
        )
        attempt = task.attempt_count
        content_sha256 = version.content_sha256
        parser_version = version.parser_version
        normalized_text = version.normalized_text
        raw_lines = _safe_json_obj(version.lines_json, [])
        raw_sections = _safe_json_obj(version.sections_json, None)
        protocol = _frozen_protocol(session, task, settings)
        initial_call = latest_migration_call(session, task_id)
        initial_call_id = initial_call.call_id if initial_call else None
        semantic = protocol not in ("legacy", "unmarked")
        explicit_legacy = (
            protocol == "legacy"
            and not frozen_digest
            and not task.batches
            and settings.stage1_verification_protocol == "legacy"
            and "stage1_verification_protocol" in settings.model_fields_set
            and initial_call is None
            and not task.generated_payload_json
        )
        source = (
            {}
            if semantic or explicit_legacy
            else _migration_source(session, settings, doc, version, project_type, raw_lines)
        )
        parser_warnings = _safe_json_obj(version.parser_warnings_json, None)
        model_cfg = session.get(PlatformModelConfig, "default")
        base_url = (model_cfg.base_url if model_cfg else "").strip()
        gen_model = ((model_cfg.default_distill_model if model_cfg else "") or "qwen-plus").strip()
        ver_model = ((model_cfg.default_verify_model if model_cfg else "") or gen_model).strip()

    # Resolve Platform SK exclusively (zero fallback to caller personal LiteLLM SK).
    try:
        if explicit_legacy:
            raise AppError(
                status_code=412, code="MODEL_POLICY_INVALID", message="新任务须启用独立语义核验"
            )
        if protocol == STAGE1_PROTOCOL_V3:
            policy = resolve_model_policy(
                engine, settings, stage2=False, protocol_version="semantic_v2"
            )
            base_url = policy.base_url
            platform_sk = policy.key
        elif not semantic:
            platform_sk = resolve_credential_secret(
                engine,
                settings,
                owner_type="platform",
                owner_id="platform",
                purpose=PURPOSE_PLATFORM_LLM_SK,
            ).secret
    except AppError as exc:
        with session_factory() as session:
            _require_zone_a_project(session, project_id, require_writable=True)
            t_fail = session.get(ZoneAMigrationTask, task_id, with_for_update=True)
            latest_call = latest_migration_call(session, task_id)
            if (
                _completed(t_fail)
                or t_fail.attempt_count != attempt
                or t_fail.outstanding_call_id
                or t_fail.status in {"failed", "verify_warning"}
                or t_fail.stage in {"generating", "verifying"}
                or (latest_call.call_id if latest_call else None) != initial_call_id
            ):
                return _serialize_task(t_fail, timeout_seconds=timeout_seconds)
            v_fail = session.get(ZoneADocumentVersion, version_id)
            d_fail = session.get(ZoneADocument, doc_id)
            if t_fail is not None:
                t_fail.status = "failed"
                t_fail.stage = "failed"
                t_fail.failure_stage = (
                    "plan"
                    if (semantic or explicit_legacy)
                    and exc.code in {"MODEL_POLICY_INVALID", "MODEL_WINDOW_UNKNOWN"}
                    else "platform_sk"
                )
                t_fail.error_code = exc.code
                t_fail.error_detail = exc.message
                t_fail.updated_at = ts
            if v_fail is not None:
                v_fail.migration_status = "failed"
            if d_fail is not None and int(d_fail.latest_version_number) == version_number:
                d_fail.migration_status = "failed"
                d_fail.updated_at = ts
            session.commit()
        raise

    if not base_url and protocol not in (STAGE1_PROTOCOL_V2, "invalid"):
        with session_factory() as session:
            _require_zone_a_project(session, project_id, require_writable=True)
            t_fail = session.get(ZoneAMigrationTask, task_id, with_for_update=True)
            latest_call = latest_migration_call(session, task_id)
            if (
                _completed(t_fail)
                or t_fail.attempt_count != attempt
                or t_fail.outstanding_call_id
                or t_fail.status in {"failed", "verify_warning"}
                or t_fail.stage in {"generating", "verifying"}
                or (latest_call.call_id if latest_call else None) != initial_call_id
            ):
                return _serialize_task(t_fail, timeout_seconds=timeout_seconds)
            if t_fail is not None:
                t_fail.status = "failed"
                t_fail.stage = "failed"
                t_fail.failure_stage = "platform_sk"
                t_fail.error_code = "PLATFORM_MODEL_NOT_CONFIGURED"
                t_fail.error_detail = "Platform model gateway base_url is not configured"
                t_fail.updated_at = ts
            session.commit()
        raise AppError(
            status_code=412,
            code="PLATFORM_MODEL_NOT_CONFIGURED",
            message="Platform model gateway base_url must be configured by admin before migration",
        )

    checkpoints = None

    def legacy_generate(source):
        nonlocal number
        models, plan, recover = batches.migration_plan(
            settings,
            (gen_model, ver_model),
            source,
            raw_lines,
            raw_sections,
            parser_version,
            content_sha256,
            base_url,
            frozen_digest,
            renew_verifier,
        )
        generate, verify = models
        source, pieces, digest = plan
        checkpoints = Checkpoints(session_factory, task_id, attempt, digest)
        if renew_verifier and frozen_digest and digest != frozen_digest:
            # Reuse a receipt only for a known transition with byte-identical generation.
            original = source.copy()
            if original.get("disable_thinking_models") == [verify.name]:
                original.pop("disable_thinking_models")
            else:
                original["anchor_rule"] = batches.COMPACT_RULE

            def generation_bytes(config):
                return batches.serialize_request(
                    "generate", generate.name, generate.budget, **pieces[0].payload(config)
                )

            if (
                len(pieces) == 1
                and original.get("anchor_rule") in (batches.COMPACT_RULE, batches.VERIFY_RULE)
                and source.get("anchor_rule") == batches.VERIFY_RULE
                and frozen_digest
                == batches.plan_digest(
                    original,
                    parser_version,
                    content_sha256,
                    base_url,
                    models,
                    pieces,
                    frozen_digest=frozen_digest,
                )
                and generation_bytes(original) == generation_bytes(source)
            ):
                prior = Checkpoints(session_factory, task_id, attempt, frozen_digest)
                with session_factory.begin() as session:
                    row = prior.lock(session)
                    if (
                        row.stage != "generated"
                        or row.outstanding_call_id
                        or row.batches[0].verified_json is not None
                    ):
                        raise Superseded
                    row.batch_plan_sha256 = digest
        checkpoints.freeze(pieces, generate, verify)
        results = []
        while len(results) < len(pieces):
            number = len(results) + 1
            piece = pieces[number - 1]
            payload = piece.payload(source)
            try:
                gen = checkpoints.invoke(
                    number,
                    number == len(pieces),
                    "generate",
                    generate,
                    payload,
                    lambda call_id, payload=payload: (
                        migration_client.generate_structured_candidates(
                            base_url=base_url,
                            api_key=platform_sk,
                            call_id=call_id,
                            model=gen_model,
                            budget=generate.budget,
                            **payload,
                        )
                    ),
                )
            except DualModelCallError as error:
                if not recover or len(pieces) != 1 or error.code != "MIGRATION_MODEL_OUTPUT_LIMIT":
                    raise
                smaller = batches.smaller_plan(
                    source,
                    raw_lines,
                    raw_sections,
                    parser_version,
                    content_sha256,
                    base_url,
                    models,
                )
                if not smaller:
                    raise
                checkpoints.recover_limit(number, "generate", smaller)
                source, pieces, digest = smaller
                recover = False
                continue
            verify_payload = dict(
                **payload, generated_payload={key: gen.get(key) for key in batches.EMPTY}
            )
            for retry in (False, True):
                try:
                    verified = checkpoints.invoke(
                        number,
                        number == len(pieces),
                        "verify",
                        verify,
                        verify_payload,
                        lambda call_id, data=verify_payload: (
                            migration_client.verify_structured_candidates(
                                base_url=base_url,
                                api_key=platform_sk,
                                call_id=call_id,
                                model=ver_model,
                                budget=verify.budget,
                                **data,
                            )
                        ),
                    )
                    break
                except DualModelCallError as error:
                    if (
                        retry
                        or not recover
                        or error.code != "MIGRATION_MODEL_OUTPUT_LIMIT"
                        or ver_model not in settings.zone_a_retry_low_effort_models
                    ):
                        raise
                    checkpoints.recover_limit(number, "verify")
                    verify_payload["retry_low_effort"] = True
                    recover = False
            results.append((piece, gen, verified))
        generated_payload, raw_verify, warning_batches = batches.combine(
            results,
            source.get("reference_checks", []),
            review_notices=source.get("review_notices", []),
            policy=generate.policy,
        )
        return source, pieces, generate, results, generated_payload, raw_verify, warning_batches

    number = None

    def _persist_failure(exc, *, allow_redact=True):
        if (
            allow_redact
            and checkpoints
            and isinstance(exc, DualModelCallError)
            and exc.code in {"MODEL_USAGE_OVERRUN", "MIGRATION_BUDGET_EXHAUSTED"}
        ):
            try:
                checkpoints.prepare_final_redaction()
            except DualModelCallError as redact_exc:
                if not getattr(redact_exc, "call_id", None):
                    redact_exc.call_id = getattr(checkpoints, "last_observed_id", None) or getattr(
                        checkpoints, "last_success_id", None
                    )
                return _persist_failure(redact_exc, allow_redact=False)
        redact_failure = None
        with session_factory() as session:
            _require_zone_a_project(session, project_id, require_writable=True)
            row = session.get(ZoneAMigrationTask, task_id, with_for_update=True)
            exc_call_id = getattr(exc, "call_id", None)
            latest_call = latest_migration_call(session, task_id)
            if (
                isinstance(exc, DualModelCallError)
                and exc.code == "BATCH_PLAN_CHANGED"
                and not exc_call_id
            ):
                exc_call_id = initial_call_id
            historical_unknown = (
                protocol == STAGE1_PROTOCOL_V2
                and getattr(exc, "code", None) == "MODEL_RESULT_UNKNOWN"
            )
            if (
                isinstance(exc, Superseded)
                or (
                    exc_call_id is not None
                    and not historical_unknown
                    and (latest_call is None or latest_call.call_id != exc_call_id)
                )
                or (
                    exc_call_id is None
                    and latest_call is not None
                    and latest_call.state in {"sent", "succeeded", "unknown"}
                )
                or _completed(row)
                or row.attempt_count != attempt
                or (row.outstanding_call_id is not None and row.outstanding_call_id != exc_call_id)
                or (
                    not historical_unknown
                    and session.scalar(
                        select(ZoneAMigrationCall.call_id)
                        .filter_by(task_id=task_id, state="sent")
                        .limit(1)
                    )
                    is not None
                )
            ):
                return _serialize_task(row, timeout_seconds=timeout_seconds)
            if (
                allow_redact
                and checkpoints
                and exc.code in {"MODEL_USAGE_OVERRUN", "MIGRATION_BUDGET_EXHAUSTED"}
            ):
                try:
                    checkpoints.apply_final_redaction(session)
                except DualModelCallError as redact_exc:
                    session.rollback()
                    redact_failure = redact_exc
            if redact_failure is None:
                row.status = row.stage = "failed"
                row.failure_stage = exc.stage[:32]
                row.error_code = exc.code
                if historical_unknown:
                    row.outstanding_call_id = exc_call_id
                elif exc.code != "MODEL_RESULT_UNKNOWN":
                    row.outstanding_call_id = None
                row.error_detail = exc.message
                row.updated_at = _utc_now(now)
                batch_no = getattr(exc, "batch_number", number)
                if batch_no and 1 <= batch_no <= len(row.batches):
                    row.batches[batch_no - 1].stage = f"{exc.stage[:25]}_failed"
                version = session.get(ZoneADocumentVersion, version_id)
                doc = session.get(ZoneADocument, doc_id, with_for_update=True)
                version.migration_status = "failed"
                if doc.latest_version_id == version_id:
                    doc.migration_status = "failed"
                session.commit()
                return _serialize_task(row, timeout_seconds=timeout_seconds)
        if not getattr(redact_failure, "call_id", None) and checkpoints:
            redact_failure.call_id = getattr(checkpoints, "last_observed_id", None) or getattr(
                checkpoints, "last_success_id", None
            )
        return _persist_failure(redact_failure, allow_redact=False)

    try:
        if protocol == STAGE1_PROTOCOL_V2:
            semantic_v2_compat.replay_v2(
                Checkpoints(session_factory, task_id, attempt, frozen_digest)
            )
        if not isinstance(parser_warnings, list) or not all(
            isinstance(w, dict) for w in parser_warnings
        ):
            raise DualModelCallError(
                stage="plan", code="SOURCE_INCOMPLETE", message="解析器状态不完整"
            )
        if "\n".join(line["text"] for line in raw_lines) != normalized_text:
            raise DualModelCallError(
                stage="plan", code="SOURCE_INCOMPLETE", message="原文和行索引不符"
            )
        if semantic:
            if protocol == STAGE1_PROTOCOL_V3:
                legacy_replacement = is_frozen_replacement(session_factory, task_id)
                pieces, digest = semantic_migration.prepare_plan(
                    settings,
                    policy,
                    raw_lines,
                    raw_sections,
                    parser_version,
                    content_sha256,
                    project_type,
                    legacy_replacement=legacy_replacement,
                )
                checkpoints = Checkpoints(
                    session_factory,
                    task_id,
                    attempt,
                    digest,
                    limits=stage1_limits(settings),
                    partial_quarantine_enabled=settings.zone_a_partial_quarantine_enabled,
                )
                outcome = semantic_migration.run_stage1_semantic_v3(
                    checkpoints,
                    migration_client,
                    policy,
                    pieces,
                    project_type,
                    raw_lines,
                    parser_warnings,
                    version_id=version_id,
                    defer_final_scrub=True,
                )
            else:
                raise DualModelCallError(
                    stage="plan", code="BATCH_PLAN_CHANGED", message="冻结协议无效，请重新规划"
                )
            generated_payload, audited, warning_batches, pieces, policy = outcome
            ver_model = ",".join(v.model for v in policy.verifiers)[:128]
        else:
            source, pieces, generate, results, generated_payload, raw_verify, warning_batches = (
                legacy_generate(source)
            )
    except (DualModelCallError, Superseded) as exc:
        return _persist_failure(exc)

    if not semantic:
        notices.guard(
            raw_verify,
            source.get("review_notices", []),
            lines=raw_lines,
            legacy=bool(source.get("legacy_classify")),
        )
        audited = audit_dual_model_outputs(
            project_id=project_id,
            project_type=project_type,
            doc_id=doc_id,
            version_id=version_id,
            content_sha256=content_sha256,
            parser_version=parser_version,
            normalized_text=normalized_text,
            lines=raw_lines if isinstance(raw_lines, list) else [],
            sections=raw_sections if isinstance(raw_sections, list) else [],
            parser_warnings=parser_warnings if isinstance(parser_warnings, list) else [],
            generated_payload=generated_payload,
            verification_payload=raw_verify,
            policy=generate.policy,
            review_notices=source.get("review_notices", []),
        )
    if source.get("decision_protocol") == "evidence-v1":
        # This flag routes A-zone questions only. Snapshot delivery and C-zone
        # approval have their own version, permission and manifest checks.
        audited["business_questions"] = review.business_questions(results)
        audited["requires_human_review"] = bool(audited["business_questions"])
    if source.get("linked_excerpts"):
        audited["linked_ranges"] = [
            {k: v for k, v in i.items() if k != "text"} for i in source["linked_excerpts"]
        ]
    if source.get("review_notices"):
        audited["review_notices"] = source["review_notices"]
    if source.get("reference_checks"):
        # Retain version and batch identifiers for the numbered answers in raw receipts.
        audited["reference_checks"] = source["reference_checks"]
    completed_stages = ["generated", "verified"]

    end_ts = _utc_now(now)
    final_status = str(audited["final_status"])
    if checkpoints:
        try:
            checkpoints.prepare_final_redaction()
        except DualModelCallError as exc:
            if not getattr(exc, "call_id", None):
                exc.call_id = getattr(checkpoints, "last_observed_id", None) or getattr(
                    checkpoints, "last_success_id", None
                )
            return _persist_failure(exc, allow_redact=False)

    redact_failure = None
    with session_factory() as session:
        _require_zone_a_project(session, project_id, require_writable=True)
        t_row = session.get(ZoneAMigrationTask, task_id, with_for_update=True)
        if _completed(t_row):
            return _serialize_task(t_row, timeout_seconds=timeout_seconds)
        v_row = session.get(ZoneADocumentVersion, version_id)
        d_row = session.get(ZoneADocument, doc_id, with_for_update=True)
        assert t_row is not None and v_row is not None and d_row is not None

        if v_row.snapshot_sha256 or t_row.attempt_count != attempt or t_row.status != "migrating":
            return _serialize_task(t_row, timeout_seconds=timeout_seconds)
        # Replace mentions strictly for this version
        session.execute(
            delete(ZoneAConceptMention).where(
                ZoneAConceptMention.project_id == project_id,
                ZoneAConceptMention.version_id == version_id,
            )
        )
        for m in audited["verified_mentions"]:
            session.add(
                ZoneAConceptMention(
                    mention_id=f"men_{uuid4().hex[:14]}",
                    project_id=project_id,
                    doc_id=doc_id,
                    version_id=version_id,
                    parser_version=parser_version,
                    section_id=m["section_id"],
                    start_line=int(m["start_line"]),
                    end_line=int(m["end_line"]),
                    normalized_term=m["normalized_term"],
                    start_offset=m.get("start_offset"),
                    end_offset=m.get("end_offset"),
                    triage_category=m["triage_category"],
                    mention_role=m["mention_role"],
                    summary_claim=m["summary_claim"],
                    unresolved_terms_json=json.dumps(m["unresolved_terms"], ensure_ascii=False),
                    business_domain=m["business_domain"],
                    applicable_scope=m["applicable_scope"],
                    effective_from=m["effective_from"],
                    effective_to=m["effective_to"],
                    statement_type=m["statement_type"],
                    source_authority=m["source_authority"],
                    matched_entity_ref=m["matched_entity_ref"],
                    claim_sha256=m["claim_sha256"],
                    created_at=end_ts,
                )
            )

        if final_status == "verify_warning":
            if not warning_batches:
                warning_batches.update(range(1, len(pieces) + 1))
            for batch in t_row.batches:
                if batch.number in warning_batches:
                    batch.stage = "verify_warning"
        t_row.generated_payload_json = json.dumps(generated_payload, ensure_ascii=False)
        if semantic:
            t_row.generate_model = policy.primary.model
        t_row.verify_model = ver_model
        t_row.completed_stages_json = json.dumps(completed_stages)
        t_row.verification_payload_json = json.dumps(audited, ensure_ascii=False)
        t_row.candidate_manifest_sha256 = None
        t_row.requires_human_review = audited["requires_human_review"]
        t_row.status = final_status
        t_row.updated_at = end_ts
        v_row.migration_status = final_status

        latest = version_id == d_row.latest_version_id
        is_stale = not latest and not (t_row.legacy_baseline and not d_row.published_version_id)
        if is_stale:
            # Guard against late completion of an obsolete version overwriting newer state.
            t_row.stale_ignored = True
            t_row.stage = "stale_ignored"
            t_row.failure_stage = "verify_warning" if final_status == "verify_warning" else None
        elif final_status == "verify_warning":
            t_row.stale_ignored = False
            t_row.stage = "verify_warning"
            t_row.failure_stage = "verify"
            if latest:
                d_row.migration_status = "verify_warning"
            d_row.updated_at = end_ts
            # Intentionally preserve `d_row.published_version_id` untouched on warning!
        else:
            t_row.stale_ignored = False
            t_row.stage = "staged_candidate"
            t_row.failure_stage = None
            t_row.error_code = None
            t_row.error_detail = None
            if latest:
                d_row.migration_status = "migrating"
            session.flush()
            t_row.candidate_manifest_sha256 = hashlib.sha256(
                snapshots.candidate_bytes(session, project_id, task_id)
            ).hexdigest()
            d_row.updated_at = end_ts

        if checkpoints:
            try:
                checkpoints.apply_final_redaction(session)
            except DualModelCallError as exc:
                session.rollback()
                redact_failure = exc
        if redact_failure is None:
            _record_audit(
                session,
                action="zone_a_migration_completed",
                outcome=final_status,
                request_id=request_id,
                now=end_ts,
                actor_user_id=actor.user.user_id,
                actor_username=actor.user.username,
                session_id=actor.session_id,
                reason_code=f"{project_id}:{doc_id}:v{version_number}:stale={is_stale}",
            )
            session.commit()
            return _serialize_task(t_row, timeout_seconds=timeout_seconds)
    if not getattr(redact_failure, "call_id", None) and checkpoints:
        redact_failure.call_id = getattr(checkpoints, "last_observed_id", None) or getattr(
            checkpoints, "last_success_id", None
        )
    return _persist_failure(redact_failure, allow_redact=False)


def confirm_zone_a_snapshot(
    engine: Engine,
    project_id: str,
    task_id: str,
    digest: str,
    *,
    actor: SessionData,
    request_id: str,
) -> ZoneAMigrationTaskItem:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    factory = create_session_factory(engine)
    with factory() as session:
        _require_zone_a_project(session, project_id, require_writable=False)
        snapshots.verify_delivery(session, project_id, task_id, digest)
    with factory.begin() as session:
        if engine.dialect.name == "sqlite":
            # SQLite ignores FOR UPDATE. Serialize confirmation before reading the pointer.
            session.connection().exec_driver_sql("BEGIN IMMEDIATE")
        session.get(Project, project_id, with_for_update=True)
        _require_zone_a_project(session, project_id, require_writable=True)
        now = _utc_now(None)
        task = snapshots.confirm_import(session, project_id, task_id, digest, now)
        _record_audit(
            session,
            action="zone_a_import_confirmed",
            outcome="success",
            request_id=request_id,
            now=now,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{project_id}:{task_id}:{task.version_id}",
        )
        return _serialize_task(task)


def zone_a_snapshots(
    engine: Engine, project_id: str, *, actor: SessionData
) -> snapshots.SnapshotHistory:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with create_session_factory(engine)() as session:
        _require_zone_a_project(session, project_id, require_writable=False)
        return snapshots.history(session, project_id)
