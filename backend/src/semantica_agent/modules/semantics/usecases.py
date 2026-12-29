"""Use cases and Pydantic contracts for Zone C semantic catalog, validation, and drafts."""

from __future__ import annotations

import difflib
import hashlib
import json
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, delete, func, or_, select, update
from sqlalchemy.orm import Session

from semantica_agent.core.envelope import PaginatedData, page_count, project_row, strip_text
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import database_session, read_snapshot
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _utc_now,
    record_actor_audit,
)
from semantica_agent.modules.jobs.dispatch import register
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import live_attempt, lock_job, require_commit_deadline
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.usecases import (
    require_knowledge_project as _require_zone_c_project,
)
from semantica_agent.modules.semantics.batch_validator import (
    MANIFEST_ALGORITHM_VERSION,
    BatchFileChangeInput,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.git_repo import (
    ZoneCGitAdapter,
    resolve_project_git_repo,
)
from semantica_agent.modules.semantics.lifecycle import definition_digest
from semantica_agent.modules.semantics.models import (
    ZoneCCommit,
    ZoneCCommitRun,
    ZoneCDraft,
    ZoneCEntity,
    ZoneCFile,
)
from semantica_agent.modules.semantics.validator import (
    ValidationOutcome,
    render_canonical_yaml,
    require_writable_zone_c_path,
    validate_zone_c_document,
    validate_zone_c_path,
)

from .baselines import (
    base_c_commit,
    current_files,
    load_baseline_file_records,
    load_documents,
    parse_file,
)
from .mapping_types import MappingAsset, build_assets
from .promotions import pending_history
from .validator import load_zone_c

EntityKind = Literal["concept", "metric", "mapping", "dataset", "binding", "join"]
DraftOperation = Literal["create", "update", "delete"]


class ValidationIssueModel(BaseModel):
    """Structured field-level validation diagnostic."""

    path: str
    code: str
    message: str


class ValidateZoneCInput(BaseModel):
    """Payload for POST /api/v1/knowledge/{project_id}/zone-c/validate."""

    file_path: str = Field(min_length=1, max_length=240)
    yaml_content: str | None = None
    structured_doc: dict[str, Any] | None = None

    _strip_path = field_validator("file_path", mode="before")(strip_text)


class ValidateZoneCData(BaseModel):
    """Response payload for strict Zone C validation (and YAML<->Form conversion)."""

    valid: bool
    layer: str | None = None
    template_version: int | None = None
    issues: list[ValidationIssueModel]
    normalized_yaml: str | None = None
    structured_doc: dict[str, Any] | None = None


class ZoneCFolderNode(BaseModel):
    """Directory node inside a project's Zone C repository."""

    path: str
    name: str
    file_count: int
    children: list[ZoneCFolderNode] = Field(default_factory=list)


class ZoneCFileSummary(BaseModel):
    """Summary entry for a committed Zone C file."""

    file_id: str
    project_id: str
    file_path: str
    layer: str
    template_version: int
    content_sha256: str
    commit_sha: str
    updated_at_utc: str


class ZoneCFileDetail(BaseModel):
    """Full Zone C file content plus parsed structured representation and diagnostics."""

    file_id: str
    project_id: str
    file_path: str
    layer: str
    template_version: int
    yaml_content: str
    structured_doc: dict[str, Any]
    content_sha256: str
    commit_sha: str
    validation: ValidateZoneCData
    updated_at_utc: str


class ZoneCDraftSummary(BaseModel):
    """Saved manual draft awaiting human approval."""

    draft_id: str
    proposal_id: str
    revision: int
    project_id: str
    file_path: str
    operation: str
    layer: str
    template_version: int
    base_commit: str | None = None
    yaml_content: str
    content_sha256: str
    diff_text: str
    status: str
    source: str
    commit_message: str | None = None
    created_at_utc: str
    updated_at_utc: str


class ZoneCFilesData(BaseModel):
    """Response payload for GET /api/v1/knowledge/{project_id}/zone-c/files."""

    project_id: str
    project_type: str
    current_head: str | None = None
    folders: list[ZoneCFolderNode]
    items: PaginatedData[ZoneCFileSummary]
    selected_file: ZoneCFileDetail | None = None
    drafts: list[ZoneCDraftSummary]


class ZoneCEntitySummary(BaseModel):
    """Indexed entity summary inside Zone C semantic catalog."""

    entity_id: str
    project_id: str
    entity_ref: str
    entity_kind: str
    sub_type: str | None = None
    display_name: str
    description: str
    file_path: str
    layer: str
    origin: str
    binding_status: str
    commit_sha: str
    updated_at_utc: str


class ZoneCBindingView(BaseModel):
    """Concept-to-dataset binding summary visible only on warehouse projects."""

    binding_ref: str
    role_alias: str | None = None
    concept_ref: str
    dataset: str
    table_ref: str
    field: str
    column: str
    filter_predicate: str | None = None
    composite_keys: list[str] = Field(default_factory=list)
    file_path: str


class ZoneCDependencyLink(BaseModel):
    """Navigable metric/concept dependency or reverse reference."""

    entity_ref: str
    entity_kind: str
    display_name: str
    scope: str | None = None
    dataset: str | None = None
    file_path: str
    binding_status: str


class ZoneCDatasetView(BaseModel):
    """Logical dataset declared in Mapping v1."""

    name: str
    table_ref: str
    grain: list[str]
    fields: dict[str, Any]
    file_path: str


class ZoneCJoinView(BaseModel):
    """Directed join declaration in Mapping v1."""

    ref: str
    from_dataset: str
    to_dataset: str
    join_keys: list[dict[str, str]]
    partition_alignment: dict[str, str] | None = None
    cardinality: str
    is_default_join: bool
    verification_status: str = "unverified"
    file_path: str


class ZoneCMappingSummary(BaseModel):
    """Warehouse-only Mapping v1 overview across datasets, bindings, and joins."""

    datasets: list[ZoneCDatasetView]
    bindings: list[ZoneCBindingView]
    joins: list[ZoneCJoinView]


class ZoneCEntityDetail(BaseModel):
    """Full entity detail view with YAML, structured fields, bindings, and dependencies."""

    entity_ref: str
    entity_kind: str
    sub_type: str | None = None
    display_name: str
    description: str
    file_path: str
    layer: str
    origin: str
    binding_status: str
    structured_payload: dict[str, Any]
    yaml_content: str
    tree_commit_sha: str | None = None
    sources: list[str] = Field(default_factory=list)
    impact_refs: list[str] = Field(default_factory=list)
    sql_eligible: bool = False
    physical_issues: list[str] = Field(default_factory=list)
    batch_id: str | None = None
    source_file_yaml: str
    definition_sha256: str | None = None
    bindings: list[ZoneCBindingView] = Field(default_factory=list)
    dependency_links: list[ZoneCDependencyLink] = Field(default_factory=list)
    reverse_references: list[ZoneCDependencyLink] = Field(default_factory=list)
    commit_sha: str


class ZoneCEntitiesData(BaseModel):
    """Response payload for GET /api/v1/knowledge/{project_id}/zone-c/entities."""

    project_id: str
    project_type: str
    items: PaginatedData[ZoneCEntitySummary]
    selected_entity: ZoneCEntityDetail | None = None
    mapping_summary: ZoneCMappingSummary | None = None


class CreateZoneCDraftInput(BaseModel):
    """Payload for POST /api/v1/knowledge/{project_id}/zone-c/drafts."""

    file_path: str = Field(min_length=1, max_length=240)
    operation: DraftOperation = "update"
    scenario_ref: str | None = Field(default=None, max_length=192)
    a_snapshot_ref: str | None = Field(default=None, max_length=128)
    expected_revision: int | None = Field(default=None, ge=0, strict=True)
    proposal_id: str | None = Field(default=None, max_length=40)
    mapping_batch_id: str | None = Field(default=None, min_length=1, max_length=64)
    mapping_commit_sha: str | None = Field(default=None, min_length=1, max_length=64)
    base_commit: str | None = Field(default=None, max_length=64)
    yaml_content: str | None = None
    structured_doc: dict[str, Any] | None = None
    commit_message: str | None = Field(default=None, max_length=240)

    _strip_path = field_validator("file_path", mode="before")(strip_text)


class PutZoneCFileInput(BaseModel):
    """Payload for PUT /api/v1/knowledge/{project_id}/zone-c/files."""

    file_path: str = Field(min_length=1, max_length=240)
    yaml_content: str = Field(min_length=1)
    commit_message: str = Field(min_length=1, max_length=240)
    proposal_id: str | None = Field(default=None, max_length=64)
    revision: int | None = Field(default=None, ge=1, strict=True)

    _strip_strings = field_validator("file_path", "commit_message", mode="before")(strip_text)


class ZoneCCommitData(BaseModel):
    """Response payload when an approved Zone C file revision commits to repository."""

    commit_id: str
    project_id: str
    commit_sha: str
    proposal_id: str
    revision: int
    file_path: str
    content_sha256: str
    commit_message: str
    created_at_utc: str


class CommitApprovedRevisionInput(BaseModel):
    """Payload for POST /api/v1/knowledge/{project_id}/zone-c/commits."""

    proposal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1, strict=True)
    expected_manifest_sha256: str | None = Field(default=None, max_length=64)
    commit_message: str | None = Field(default=None, max_length=240)

    _strip_optional_text = field_validator("proposal_id", "commit_message", mode="before")(
        strip_text
    )


class ReconcileZoneCCommitInput(BaseModel):
    """Payload for POST /api/v1/knowledge/{project_id}/zone-c/commits/reconcile."""

    proposal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1, strict=True)

    _strip_proposal_id = field_validator("proposal_id", mode="before")(strip_text)


class ZoneCCommitRunDetail(BaseModel):
    """Atomic multi-file Git commit run status, recovery metadata, and S07 build handoff."""

    commit_run_id: str
    project_id: str
    proposal_id: str
    revision: int
    status: str
    commit_sha: str | None = None
    parent_commit_sha: str | None = None
    base_c_commit: str | None = None
    manifest_version: str = MANIFEST_ALGORITHM_VERSION
    manifest_sha256: str
    evidence_sha256: str = ""
    file_paths: list[str]
    commit_message: str
    commit_job_id: str | None = None
    build_job_id: str | None = None
    recovered_from_git: bool = False
    idempotent_replay: bool = False
    error_code: str | None = None
    error_message: str | None = None
    conflict_details: dict[str, Any] | None = None
    committed_by_user_id: str | None = None
    committed_by_username: str | None = None
    created_at_utc: str
    updated_at_utc: str
    committed_at_utc: str | None = None


class ZoneCCommitRunsData(BaseModel):
    """Response payload for GET /api/v1/knowledge/{project_id}/zone-c/commits."""

    project_id: str
    current_head: str | None = None
    items: list[ZoneCCommitRunDetail]
    page: int = 1
    page_size: int = 50
    total: int = 0
    total_pages: int = 0


class _SnapshotCache[K, V]:
    """Thread-safe bounded LRU+TTL cache keyed strictly by immutable snapshot identity."""

    def __init__(self, *, maxsize: int = 128, ttl_seconds: float = 300.0) -> None:
        self._maxsize = maxsize
        self._ttl_seconds = ttl_seconds
        self._lock = Lock()
        self._entries: OrderedDict[K, tuple[float, V]] = OrderedDict()

    def get(self, key: K) -> V | None:
        now = monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            expires_at, value = entry
            if now >= expires_at:
                del self._entries[key]
                return None
            self._entries.move_to_end(key)
            return value

    def set(self, key: K, value: V) -> None:
        expires_at = monotonic() + self._ttl_seconds
        with self._lock:
            self._entries[key] = (expires_at, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._maxsize:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


def _engine_cache_key(engine: Engine) -> tuple[str, int]:
    """Bind cache entries to both database URL and Engine instance identity."""
    return (str(engine.url), id(engine))


def _manifest_digest(manifest: dict[str, Any]) -> str:
    """Compute a deterministic digest of an effective (possibly runtime-restricted) manifest."""
    return hashlib.sha256(
        json.dumps(manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    ).hexdigest()


class ZoneCBatchFileInput(BaseModel):
    """Single file candidate inside POST /zone-c/validate-batch."""

    file_path: str = Field(min_length=1, max_length=255)
    operation: DraftOperation = "update"
    yaml_content: str | None = None
    structured_doc: dict[str, Any] | None = None


class ZoneCFixedBaselineFileInput(BaseModel):
    """Optional fixed baseline entry for deterministic full-tree batch verification."""

    file_path: str = Field(min_length=1, max_length=255)
    yaml_content: str
    commit_sha: str | None = None


class ValidateZoneCBatchInput(BaseModel):
    """Payload for POST /api/v1/knowledge/{project_id}/zone-c/validate-batch."""

    files: list[ZoneCBatchFileInput] = Field(min_length=1)
    baseline_files: list[ZoneCFixedBaselineFileInput] | None = None


class BatchIssueModel(BaseModel):
    """Cross-file validation diagnostic including unedited downstream file location."""

    file_path: str
    path: str
    code: str
    message: str
    unedited_downstream: bool = False
    target_ref: str | None = None


class BatchFileSummaryModel(BaseModel):
    """Summary of one canonicalized batch entry with per-file baseline."""

    file_path: str
    operation: str
    layer: str
    template_version: int
    base_commit: str | None
    content_sha256: str
    diff_text: str
    structured_doc: dict[str, Any]
    normalized_yaml: str


class ValidateZoneCBatchData(BaseModel):
    """Full-tree overlay validation response with v1 4-field manifest & impact analysis."""

    valid: bool
    manifest_version: str = MANIFEST_ALGORITHM_VERSION
    manifest_sha256: str = ""
    base_c_commit: str | None = None
    base_commits: dict[str, str | None] = Field(default_factory=dict)
    issues: list[BatchIssueModel] = Field(default_factory=list)
    impact_summary: dict[str, Any] = Field(default_factory=dict)
    files_summary: list[BatchFileSummaryModel] = Field(default_factory=list)


def _validate_file(
    session: Session,
    project: Project,
    path: str,
    yaml_content: str | None,
    structured_doc: dict | None = None,
    *,
    require_valid: bool = False,
) -> ValidationOutcome:
    rows = session.scalars(select(ZoneCFile).where(ZoneCFile.project_id == project.project_id))
    result = validate_zone_c_document(
        pending_history=lambda refs: pending_history(session, project.project_id, refs),
        file_path=path,
        yaml_content=yaml_content,
        structured_doc=structured_doc,
        project_type=project.project_type,
        peer_docs=load_documents(rows),
    )
    if require_valid and (
        not result.valid
        or result.normalized_yaml is None
        or result.layer is None
        or result.template_version is None
    ):
        issue = result.issues[0] if result.issues else None
        raise AppError.invalid(
            issue.code if issue else "SEMANTIC_SCHEMA_VIOLATION",
            issue.message if issue else "Validation failed",
            data={"issues": [i.to_dict() for i in result.issues]},
        )
    return result


def _validation_data(result: ValidationOutcome) -> ValidateZoneCData:
    return project_row(ValidateZoneCData, result, issues=[i.to_dict() for i in result.issues])


def _build_folder_tree(files) -> list[ZoneCFolderNode]:
    counts: dict[str, int] = {}
    for row in files:
        path = row.file_path
        while "/" in path:
            path = path.rsplit("/", 1)[0]
            counts[path] = counts.get(path, 0) + 1

    roots = []
    nodes = {}
    # Each parent is a proper prefix, so it always precedes the child in lexical order.
    for path, count in sorted(counts.items()):
        parent, slash, name = path.rpartition("/")
        node = ZoneCFolderNode(path=path, name=name, file_count=count)
        nodes[path] = node
        siblings = nodes[parent].children if slash else roots
        siblings.append(node)
    return roots


def _catalog_rows(session, project_id, table, model, order, *extra):
    """Fetch exactly the summary fields plus requested detail, without tracking every row."""
    fields = [getattr(table, name) for name in model.model_fields if name != "updated_at_utc"]
    query = (
        select(*fields, table.updated_at, *extra)
        .where(table.project_id == project_id)
        .order_by(order)
    )
    return session.connection().execute(query).all()


def _summary_page(rows, page, page_size, model, *, status=None):
    start = (page - 1) * page_size
    items = []
    for row in rows[start : start + page_size]:
        fields = dict(updated_at_utc=_format_utc(row.updated_at))
        if status:
            fields["binding_status"] = status(row)
        items.append(project_row(model, row, **fields))
    return PaginatedData.page_of(items, len(rows), page, page_size)


def _draft_to_summary(row: ZoneCDraft) -> ZoneCDraftSummary:
    return project_row(
        ZoneCDraftSummary,
        row,
        created_at_utc=_format_utc(row.created_at),
        updated_at_utc=_format_utc(row.updated_at),
    )


def _mapping_summary(assets: dict[str, MappingAsset]) -> ZoneCMappingSummary:
    datasets = []
    bindings = []
    for item in assets.values():
        if item.kind == "dataset":
            datasets.append(
                ZoneCDatasetView(
                    name=item.dataset,
                    table_ref=item.table_ref,
                    grain=item.payload["grain"],
                    fields=item.payload["fields"],
                    file_path=item.file_path,
                )
            )
        elif item.kind == "binding":
            field = assets[f"field:{item.dataset}.{item.field}"]
            bindings.append(
                ZoneCBindingView(
                    binding_ref=item.ref,
                    concept_ref=item.payload["concept_ref"],
                    dataset=item.dataset,
                    table_ref=field.table_ref,
                    field=item.field,
                    column=field.column,
                    file_path=item.file_path,
                )
            )
    return ZoneCMappingSummary(datasets=datasets, bindings=bindings, joins=[])


def _entity_sub_type(kind: str, payload: dict[str, Any]) -> str | None:
    if kind == "pending_metric":
        return "pending_binding"
    if kind == "concept":
        return payload.get("type")
    if kind == "metric":
        return payload.get("scope")
    return None


def _reindex_project_entities(
    session: Session, project: Project, by_path: dict[str, ZoneCFile], ts: datetime
) -> None:
    """Rebuild cross-file bindings from the exact committed tree."""
    assets = build_assets(load_documents(by_path.values()), include_yaml=False)
    bound = {item.payload["concept_ref"] for item in assets.values() if item.kind == "binding"}
    session.execute(delete(ZoneCEntity).where(ZoneCEntity.project_id == project.project_id))
    for item in assets.values():
        if item.kind == "field":
            continue
        row = by_path[item.file_path]
        payload = item.payload
        status = "bound" if item.kind != "concept" or item.ref in bound else "unbound"
        if item.kind == "pending_metric":
            status = "pending_binding"
        session.add(
            ZoneCEntity(
                entity_id=f"ent_{uuid4().hex[:14]}",
                project_id=project.project_id,
                entity_ref=item.ref,
                entity_kind=item.kind,
                sub_type=_entity_sub_type(item.kind, payload),
                display_name=item.name[:256],
                description=payload.get("description") or payload.get("business_formula", ""),
                file_path=row.file_path,
                layer=row.layer,
                origin="manual",
                binding_status=status if project.project_type == "warehouse" else "not_applicable",
                payload_json=json.dumps(payload, ensure_ascii=False),
                commit_sha=row.commit_sha,
                updated_at=ts,
            )
        )


def validate_zone_c_payload(
    engine: Engine,
    project_id: str,
    payload: ValidateZoneCInput,
    *,
    actor: SessionData,
) -> ValidateZoneCData:
    """Validate YAML or form payload strictly without side effects."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        return _validation_data(
            _validate_file(
                session, project, payload.file_path, payload.yaml_content, payload.structured_doc
            )
        )


def validate_zone_c_batch(
    engine: Engine,
    project_id: str,
    payload: ValidateZoneCBatchInput,
    *,
    actor: SessionData,
) -> ValidateZoneCBatchData:
    """Validate a multi-file Zone C change batch against committed or fixed tree baselines."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        project_type = project.project_type

        baseline_map = load_baseline_file_records(session, project_id)
        if payload.baseline_files is not None:
            actual = {p: (row.commit_sha, row.yaml_content) for p, row in baseline_map.items()}
            supplied = {f.file_path: (f.commit_sha, f.yaml_content) for f in payload.baseline_files}
            if supplied != actual or len(supplied) != len(payload.baseline_files):
                return ValidateZoneCBatchData(
                    valid=False,
                    issues=[
                        BatchIssueModel(
                            file_path="",
                            path="baseline_files",
                            code="SEMANTIC_BASE_COMMIT_CONFLICT",
                            message="文件基准与当前项目的完整目录不一致，请刷新后重试",
                        )
                    ],
                )
        head = base_c_commit(session, project, baseline_map)

        res = validate_zone_c_batch_overlay(
            pending_history=lambda refs: pending_history(session, project_id, refs),
            allow_pending_expansions=True,
            baseline_files=baseline_map,
            project_type=project_type,
            changes=[BatchFileChangeInput(**item.model_dump()) for item in payload.files],
        )
    return project_row(
        ValidateZoneCBatchData,
        res,
        base_c_commit=head,
        issues=[i.to_dict() for i in res.issues],
        files_summary=[
            project_row(BatchFileSummaryModel, f, normalized_yaml=f.yaml_content)
            for f in res.prepared_files
        ],
    )


def get_zone_c_files(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    folder: str | None = None,
    path: str | None = None,
    commit_sha: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> ZoneCFilesData:
    """Return nested folder tree, paginated committed Zone C files, selected detail, and drafts."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    if path:
        validate_zone_c_path(path)

    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        bodies = [ZoneCFile.yaml_content] if path else []
        all_files = _catalog_rows(
            session, project_id, ZoneCFile, ZoneCFileSummary, ZoneCFile.file_path, *bodies
        )
        current_head = project.git_head or session.scalar(
            select(ZoneCCommit.commit_sha)
            .where(ZoneCCommit.project_id == project_id)
            .order_by(ZoneCCommit.created_at.desc())
            .limit(1)
        )
        draft_rows = session.scalars(
            select(ZoneCDraft)
            .where(ZoneCDraft.project_id == project_id)
            .order_by(ZoneCDraft.updated_at.desc())
        ).all()
        filtered = all_files
        if folder:
            prefix = folder.strip().strip("/") + "/"
            filtered = [f for f in filtered if f.file_path.startswith(prefix)]
        if commit_sha:
            filtered = [f for f in filtered if f.commit_sha == commit_sha]

        selected_detail: ZoneCFileDetail | None = None
        if path:
            target = next((f for f in all_files if f.file_path == path), None)
            if target is None:
                raise AppError.not_found(
                    "SEMANTIC_FILE_NOT_FOUND", f"Zone C file '{path}' not found"
                )
            val = validate_zone_c_document(
                file_path=target.file_path,
                yaml_content=target.yaml_content,
                project_type=project.project_type,
                peer_docs=load_documents(all_files),
            )
            selected_detail = project_row(
                ZoneCFileDetail,
                target,
                structured_doc=val.structured_doc or {},
                validation=_validation_data(val),
                updated_at_utc=_format_utc(target.updated_at),
            )

        return ZoneCFilesData(
            project_id=project_id,
            project_type=project.project_type,
            current_head=current_head,
            folders=_build_folder_tree(all_files),
            items=_summary_page(filtered, page, page_size, ZoneCFileSummary),
            selected_file=selected_detail,
            drafts=[_draft_to_summary(d) for d in draft_rows],
        )


def _escape_like(term: str) -> str:
    return term.replace("/", "//").replace("%", "/%").replace("_", "/_")


def _is_payload_deprecated(payload_json: str) -> bool:
    if '"deprecated"' not in payload_json:
        return False
    try:
        return "deprecated" in json.loads(payload_json)
    except (TypeError, ValueError):
        return False


def _has_non_ascii_cased(text: str) -> bool:
    return any(ord(ch) > 127 and ch.lower() != ch.upper() for ch in text)


def _matches_entity_search(row: Any, q_lower: str) -> bool:
    return (
        q_lower in row.entity_ref.lower()
        or q_lower in row.display_name.lower()
        or q_lower in row.description.lower()
        or q_lower in row.file_path.lower()
    )


def get_zone_c_entities(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    entity_kind: str | None = None,
    origin: str | None = None,
    binding_status: str | None = None,
    search: str | None = None,
    file_path: str | None = None,
    entity_ref: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> ZoneCEntitiesData:
    """List Zone C entities and optionally inspect a single entity by stable `entity_ref`."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    from semantica_agent.modules.warehouse.usecases import _resolve_target_succeeded_batch

    from .dependencies import impact_refs
    from .ledger import analyze

    entity_kind = (entity_kind or "").strip() or None
    origin = (origin or "").strip() or None
    binding_status = (binding_status or "").strip() or None
    file_path = (file_path or "").strip() or None
    raw_search = (search or "").strip()
    q_lower = raw_search.lower()

    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        entity = ZoneCEntity
        is_warehouse = project.project_type == "warehouse"
        summary_fields = [
            getattr(entity, name)
            for name in ZoneCEntitySummary.model_fields
            if name != "updated_at_utc"
        ]

        conditions = [entity.project_id == project_id]
        if not is_warehouse:
            conditions.append(entity.layer.in_(("ontology", "knowledge")))
        if entity_kind:
            if entity_kind == "metric":
                conditions.append(entity.entity_kind.in_(("metric", "pending_metric")))
            else:
                conditions.append(entity.entity_kind == entity_kind)
        if origin:
            conditions.append(entity.origin == origin)
        if file_path:
            conditions.append(entity.file_path == file_path)

        has_nul = "\x00" in raw_search
        has_non_ascii_case = bool(raw_search and _has_non_ascii_cased(raw_search))
        use_python_search = bool(
            raw_search
            and (
                has_nul
                or has_non_ascii_case
                or "k" in q_lower
                or "i" in q_lower
                or "\u0307" in q_lower
            )
        )
        if raw_search and not use_python_search:
            search_pat = f"%{_escape_like(raw_search)}%"
            conditions.append(
                or_(
                    *(
                        col.ilike(search_pat, escape="/")
                        for col in (
                            entity.entity_ref,
                            entity.display_name,
                            entity.description,
                            entity.file_path,
                        )
                    )
                )
            )

        selected_row = None
        if entity_ref:
            detail_conds = [entity.project_id == project_id, entity.entity_ref == entity_ref]
            if not is_warehouse:
                detail_conds.append(entity.layer.in_(("ontology", "knowledge")))
            selected_row = session.execute(
                select(*summary_fields, entity.updated_at, entity.payload_json).where(*detail_conds)
            ).first()
            if selected_row is None:
                raise AppError.not_found(
                    "SEMANTIC_ENTITY_NOT_FOUND",
                    f"Entity '{entity_ref}' not found in project '{project_id}'",
                )

        offset = (page - 1) * page_size
        candidate_rows = None
        if binding_status is None and not use_python_search:
            total = session.scalar(select(func.count()).select_from(entity).where(*conditions)) or 0
            if total == 0 or offset >= total:
                page_rows = []
            else:
                page_rows = session.execute(
                    select(*summary_fields, entity.updated_at, entity.payload_json)
                    .where(*conditions)
                    .order_by(entity.entity_ref)
                    .offset(offset)
                    .limit(page_size)
                ).all()
        elif binding_status is None and use_python_search:
            light_rows = session.execute(
                select(*summary_fields).where(*conditions).order_by(entity.entity_ref)
            ).all()
            matched_rows = [r for r in light_rows if _matches_entity_search(r, q_lower)]
            total = len(matched_rows)
            if total == 0 or offset >= total:
                page_rows = []
            else:
                page_refs = [r.entity_ref for r in matched_rows[offset : offset + page_size]]
                page_rows = session.execute(
                    select(*summary_fields, entity.updated_at, entity.payload_json)
                    .where(entity.project_id == project_id, entity.entity_ref.in_(page_refs))
                    .order_by(entity.entity_ref)
                ).all()
        else:
            candidate_rows = session.execute(
                select(*summary_fields, entity.updated_at, entity.payload_json)
                .where(*conditions)
                .order_by(entity.entity_ref)
            ).all()
            if use_python_search:
                candidate_rows = [r for r in candidate_rows if _matches_entity_search(r, q_lower)]
            total = len(candidate_rows)
            page_rows = candidate_rows

        need_full_graph = bool(
            selected_row is not None
            or (
                is_warehouse
                and (
                    binding_status is not None
                    or any(row.entity_kind not in {"rule", "knowledge"} for row in page_rows)
                )
            )
        )

        file_by_path: dict[str, Any] = {}
        batch = None
        batch_id: str | None = None
        graph: dict[str, MappingAsset] = {}
        mapping_summary: ZoneCMappingSummary | None = None

        if need_full_graph:
            file_stmt = select(
                ZoneCFile.file_path, ZoneCFile.layer, ZoneCFile.yaml_content
            ).filter_by(project_id=project_id)
            if not is_warehouse:
                file_stmt = file_stmt.where(ZoneCFile.layer == "ontology")
            else:
                file_stmt = file_stmt.where(ZoneCFile.layer != "knowledge")
            file_by_path = {f.file_path: f for f in session.execute(file_stmt)}
            if selected_row is not None and selected_row.layer == "knowledge":
                sel_file = session.execute(
                    select(ZoneCFile.file_path, ZoneCFile.layer, ZoneCFile.yaml_content).where(
                        ZoneCFile.project_id == project_id,
                        ZoneCFile.file_path == selected_row.file_path,
                    )
                ).first()
                if sel_file is not None:
                    file_by_path[sel_file.file_path] = sel_file

            docs: dict[str, dict[str, Any]] = {
                p: parse_file(project_id, p, f.yaml_content)
                for p, f in file_by_path.items()
                if is_warehouse or f.layer == "ontology"
            }
            topic_rows = session.execute(
                select(
                    ZoneCEntity.file_path, ZoneCEntity.entity_ref, ZoneCEntity.display_name
                ).where(
                    ZoneCEntity.project_id == project_id,
                    ZoneCEntity.layer == "knowledge",
                )
            ).all()
            for topic_row in topic_rows:
                if topic_row.file_path not in docs:
                    docs[topic_row.file_path] = {
                        "ref": topic_row.entity_ref,
                        "display_name": topic_row.display_name,
                        "markdown": "",
                    }
            if is_warehouse:
                batch = _resolve_target_succeeded_batch(session, project_id, None)
                batch_id = batch.batch_id if batch else None
            graph = analyze(
                session,
                project,
                docs,
                batch_id,
                include_yaml=False,
                actor_user_id=actor.user.user_id,
                grain_permission="knowledge:assets",
            )
            if is_warehouse:
                mapping_summary = _mapping_summary(graph)
        elif is_warehouse:
            sm_files = session.execute(
                select(ZoneCFile.file_path, ZoneCFile.layer, ZoneCFile.yaml_content).where(
                    ZoneCFile.project_id == project_id,
                    ZoneCFile.layer.in_(("semantic", "mapping")),
                )
            )
            sm_assets = build_assets(
                {
                    f.file_path: parse_file(project_id, f.file_path, f.yaml_content)
                    for f in sm_files
                },
                include_yaml=False,
            )
            mapping_summary = _mapping_summary(sm_assets)

        def status(row) -> str:
            if graph:
                asset = graph.get(row.entity_ref)
                if asset and "deprecated" in asset.payload:
                    return "deprecated"
                if is_warehouse and asset and asset.status != "valid":
                    return asset.status
            elif _is_payload_deprecated(row.payload_json):
                return "deprecated"
            return row.binding_status

        if binding_status is not None:
            filtered = [r for r in (candidate_rows or []) if status(r) == binding_status]
            total = len(filtered)
            page_rows = [] if offset >= total else filtered[offset : offset + page_size]

        summary_items = [
            project_row(
                ZoneCEntitySummary,
                row,
                updated_at_utc=_format_utc(row.updated_at),
                binding_status=status(row),
            )
            for row in page_rows
        ]

        selected_detail: ZoneCEntityDetail | None = None
        if selected_row is not None:
            ent = selected_row
            payload = json.loads(ent.payload_json)
            src_file = file_by_path.get(ent.file_path)
            ent_yaml = (
                payload["markdown"] if ent.layer == "knowledge" else render_canonical_yaml(payload)
            )
            ent_bindings: list[ZoneCBindingView] = []
            if mapping_summary and ent.entity_kind == "concept":
                ent_bindings = [
                    b for b in mapping_summary.bindings if b.concept_ref == ent.entity_ref
                ]

            asset = graph.get(ent.entity_ref)
            dep_refs = list(payload.get("depends_on_metrics", []))
            rev_refs = list(asset.reverse_refs) if asset else []
            needed_refs = {r for r in (*dep_refs, *rev_refs) if r in graph}
            ent_by_ref: dict[str, Any] = {}
            if needed_refs:
                ref_rows = session.execute(
                    select(*summary_fields, entity.updated_at, entity.payload_json).where(
                        entity.project_id == project_id,
                        entity.entity_ref.in_(needed_refs),
                    )
                ).all()
                ent_by_ref = {r.entity_ref: r for r in ref_rows}

            def links(refs: list[str]) -> list[ZoneCDependencyLink]:
                result = []
                for ref in refs:
                    row = ent_by_ref.get(ref)
                    if row and ref in graph:
                        body = graph[ref].payload
                        result.append(
                            project_row(
                                ZoneCDependencyLink,
                                row,
                                scope=body.get("scope"),
                                dataset=body.get("dataset"),
                                binding_status=status(row),
                            )
                        )
                return result

            dep_links = links(dep_refs)
            reverse_refs = links(rev_refs)
            selected_detail = project_row(
                ZoneCEntityDetail,
                ent,
                binding_status=status(ent),
                tree_commit_sha=project.git_head or "empty_tree",
                batch_id=batch_id,
                sources=asset.sources if asset else [],
                impact_refs=impact_refs(graph, ent.entity_ref),
                sql_eligible=bool(
                    asset and asset.sql_eligible and batch and project.status == "active"
                ),
                physical_issues=asset.issues if asset and is_warehouse else [],
                structured_payload=payload,
                yaml_content=ent_yaml,
                source_file_yaml=src_file.yaml_content if src_file else ent_yaml,
                definition_sha256=definition_digest(payload),
                bindings=ent_bindings,
                dependency_links=dep_links,
                reverse_references=reverse_refs,
            )

        return ZoneCEntitiesData(
            project_id=project_id,
            project_type=project.project_type,
            items=PaginatedData.page_of(summary_items, total, page, page_size),
            selected_entity=selected_detail,
            mapping_summary=mapping_summary,
        )


def create_zone_c_draft(
    engine: Engine,
    project_id: str,
    payload: CreateZoneCDraftInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ZoneCDraftSummary:
    """Validate and save a reviewable manual draft without modifying files or Git history."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    if payload.scenario_ref:
        from .scenario_drafts import save_scenario

        return save_scenario(engine, project_id, payload, actor, request_id, _utc_now(now))
    norm_path = require_writable_zone_c_path(payload.file_path)
    ts = _utc_now(now)

    with database_session(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        if payload.mapping_batch_id is not None or payload.mapping_commit_sha is not None:
            from .ledger import require_mapping_versions

            require_mapping_versions(
                session, project, payload.mapping_batch_id, payload.mapping_commit_sha
            )
        existing_file = session.scalar(
            select(ZoneCFile).where(
                ZoneCFile.project_id == project_id,
                ZoneCFile.file_path == norm_path,
            )
        )
        if (
            payload.base_commit
            and existing_file is not None
            and existing_file.commit_sha != payload.base_commit
        ):
            raise AppError.conflict(
                "SEMANTIC_BASE_COMMIT_CONFLICT",
                f"Base commit '{payload.base_commit}' is stale; "
                f"current commit is '{existing_file.commit_sha}'",
                data={
                    "current_commit": existing_file.commit_sha,
                    "current_yaml": existing_file.yaml_content,
                },
            )

        val = _validate_file(
            session,
            project,
            norm_path,
            payload.yaml_content,
            payload.structured_doc,
            require_valid=True,
        )
        canonical_yaml = val.normalized_yaml
        if payload.mapping_batch_id:
            from .ledger import validate_ledger_draft

            validate_ledger_draft(
                session,
                project,
                payload.mapping_batch_id,
                norm_path,
                load_zone_c(norm_path, canonical_yaml),
                actor_user_id=actor.user.user_id,
                grain_permission="knowledge:assets",
            )
        content_sha = hashlib.sha256(canonical_yaml.encode("utf-8")).hexdigest()
        old_yaml = existing_file.yaml_content if existing_file else ""
        if val.layer == "knowledge" and existing_file is not None and old_yaml == canonical_yaml:
            raise AppError.conflict("TOPIC_NO_CHANGE", "正文没有变化，无需提交")
        diff_text = (
            "".join(
                difflib.unified_diff(
                    old_yaml.splitlines(keepends=True),
                    canonical_yaml.splitlines(keepends=True),
                    fromfile=f"a/{norm_path}",
                    tofile=f"b/{norm_path}",
                )
            )
            or f"+ {norm_path} ({len(canonical_yaml)} bytes)\n"
        )

        proposal_id = f"prop_{uuid4().hex[:12]}"
        draft_id = f"drf_{uuid4().hex[:14]}"
        base_commit = existing_file.commit_sha if existing_file else payload.base_commit
        draft = ZoneCDraft(
            draft_id=draft_id,
            proposal_id=proposal_id,
            revision=1,
            project_id=project_id,
            file_path=norm_path,
            operation=payload.operation,
            layer=val.layer,
            template_version=val.template_version,
            base_commit=base_commit,
            yaml_content=canonical_yaml,
            content_sha256=content_sha,
            diff_text=diff_text,
            status="pending_review",
            source="manual",
            commit_message=payload.commit_message,
            created_by=actor.user.user_id,
            created_at=ts,
            updated_at=ts,
        )
        session.add(draft)
        session.flush()
        from semantica_agent.modules.distillation.usecases import (
            register_manual_zone_c_draft_proposal,
        )

        register_manual_zone_c_draft_proposal(
            session,
            project=project,
            actor=actor,
            request_id=request_id,
            now=ts,
            proposal_id=proposal_id,
            draft_id=draft_id,
            file_path=norm_path,
            operation=payload.operation,
            layer=val.layer,
            template_version=val.template_version,
            base_commit=base_commit,
            canonical_yaml=canonical_yaml,
            structured_doc=val.structured_doc or {},
            content_sha256=content_sha,
            diff_text=diff_text,
            commit_message=payload.commit_message,
            expected_mapping_batch=payload.mapping_batch_id,
            expected_mapping_head=payload.mapping_commit_sha,
        )
        record_actor_audit(
            session,
            actor,
            action="zone_c_draft_created",
            outcome="success",
            request_id=request_id,
            now=ts,
            reason_code=f"{project_id}:{proposal_id}:rev1",
        )
        session.commit()
        session.refresh(draft)
        return _draft_to_summary(draft)


def _commit_run_to_detail(
    run: ZoneCCommitRun, *, idempotent_replay: bool = False
) -> ZoneCCommitRunDetail:
    raw_paths = json.loads(run.file_paths_json or "[]")
    conflict_raw = json.loads(run.conflict_details_json) if run.conflict_details_json else None
    return project_row(
        ZoneCCommitRunDetail,
        run,
        manifest_version=run.manifest_version or MANIFEST_ALGORITHM_VERSION,
        evidence_sha256=run.evidence_sha256 or "",
        file_paths=[str(p) for p in raw_paths] if isinstance(raw_paths, list) else [],
        idempotent_replay=idempotent_replay,
        conflict_details=conflict_raw if isinstance(conflict_raw, dict) else None,
        created_at_utc=_format_utc(run.created_at) or "",
        updated_at_utc=_format_utc(run.updated_at) or "",
        committed_at_utc=_format_utc(run.committed_at) if run.committed_at else None,
    )


def _resolve_git_adapter(
    engine: Engine,
    project: Project,
    *,
    zone_c_git_root: Path | None = None,
) -> ZoneCGitAdapter:
    repo_dir = resolve_project_git_repo(
        project.project_id,
        git_repo_url=project.git_repo_url,
        zone_c_git_root=zone_c_git_root,
        database_url=str(engine.url),
    )
    return ZoneCGitAdapter(repo_dir)


def _apply_files(
    session: Session,
    project: Project,
    files: list[dict[str, Any]],
    commit_sha: str,
    user_id: str,
    ts: datetime,
) -> None:
    """Apply the approved paths to a single project snapshot before rebuilding its index."""
    by_path = current_files(session, project.project_id, ordered=False)
    for item in files:
        path = item["file_path"]
        row = by_path.get(path)
        if item.get("operation") == "delete":
            if row is None:
                raise AppError.conflict("BASE_COMMIT_STALE", "待删除的文件已变化")
            session.delete(by_path.pop(path))
            continue
        if row is None:
            row = ZoneCFile(
                file_id=f"zcf_{uuid4().hex[:14]}",
                project_id=project.project_id,
                file_path=path,
                created_at=ts,
            )
            by_path[path] = row
            session.add(row)
        row.layer = item["layer"]
        row.template_version = int(item["template_version"])
        row.yaml_content = item["yaml_content"]
        row.content_sha256 = item["content_sha256"]
        row.commit_sha = commit_sha
        row.updated_by = user_id
        row.updated_at = ts
    project.git_head = commit_sha
    project.updated_at = ts
    session.flush()
    _reindex_project_entities(session, project, by_path, ts)


def _ensure_s07_build_job(session: Session, payload, user_id, ts) -> BackgroundJob:
    project_id = payload["project_id"]
    dedupe_key = f"s07_build:{project_id}:{payload['commit_sha']}"
    key = dict(project_id=project_id, kind="s07_build", dedupe_key=dedupe_key)
    existing = session.scalar(select(BackgroundJob).filter_by(**key))
    if existing is not None:
        return existing

    job = BackgroundJob(
        **key,
        job_id=f"job_{uuid4().hex[:12]}",
        state="pending_dispatch",
        user_id=user_id,
        input_version=MANIFEST_ALGORITHM_VERSION,
        payload_json=json.dumps(payload, sort_keys=True, separators=(",", ":")),
        created_at=ts,
        updated_at=ts,
    )
    session.add(job)
    register(session, job.job_id, project_id, job.kind)
    from ..distillation.evolution.verification import refresh_project_alignment

    refresh_project_alignment(session, project_id)
    return job


def verified_empty_repository(repo: ZoneCGitAdapter) -> bool:
    """A failed rev-parse alone cannot distinguish an unborn branch from a broken ref."""
    git_dir = repo.repo_dir / ".git"
    try:
        try:
            git_dir.lstat()
        except FileNotFoundError:
            return True
        branch = repo._run_git(["symbolic-ref", "--quiet", "--no-recurse", "HEAD"])
        ref = branch.stdout.strip()
        if not ref.startswith("refs/heads/"):
            return False
        repo._run_git(["check-ref-format", ref])
        # An interrupted commit-tree may leave unreachable objects, but no ref or reflog.
        for path in (git_dir / ref, git_dir / "logs/HEAD", git_dir / "logs" / ref):
            try:
                path.lstat()
            except FileNotFoundError:
                continue
            return False
        refs = repo._run_git(["show-ref", "--head"], check=False)
        return refs.returncode == 1 and not refs.stdout and not refs.stderr
    except (AppError, OSError, UnicodeError):
        return False


@dataclass(frozen=True)
class CommitFence:
    job_id: str
    attempt: int
    lease_token: str
    project_id: str
    input_version: str
    group_id: str | None = None
    heartbeat_failed: Event | None = None

    def check_heartbeat(self):
        if self.heartbeat_failed is not None and self.heartbeat_failed.is_set():
            raise _lost_lease()


def _lost_lease():
    return AppError.conflict("COMMIT_LEASE_LOST", "提交任务租约已失效")


def _commit_key(proposal, rev):
    return (
        BackgroundJob.project_id == proposal.project_id,
        BackgroundJob.kind == "zone_c_commit",
        BackgroundJob.dedupe_key == f"zone_c_commit:{proposal.proposal_id}:rev{rev.revision}",
    )


def _fenced_attempt(fence, proposal, rev, now):
    if (
        proposal.project_id != fence.project_id
        or proposal.commit_job_id != fence.job_id
        or fence.input_version != (rev.manifest_version or MANIFEST_ALGORITHM_VERSION)
    ):
        raise _lost_lease()
    return (
        live_attempt(fence.job_id, fence.lease_token, fence.attempt, now),
        BackgroundJob.input_version == fence.input_version,
    )


def _check_fence(session, fence, proposal, rev):
    if fence is None:
        return
    fence.check_heartbeat()
    # A plain read leaves the heartbeat free to renew during review and tree creation.
    deadline = session.scalar(
        select(BackgroundJob.lease_until).where(
            *_commit_key(proposal, rev), *_fenced_attempt(fence, proposal, rev, _utc_now())
        )
    )
    require_commit_deadline(deadline, heartbeat_failed=fence.heartbeat_failed)


class _FencedGitAdapter(ZoneCGitAdapter):
    """Check the worker after commit-tree, immediately before switching the ref."""

    def __init__(self, repo_dir: Path, before_ref: Callable[[], None]):
        super().__init__(repo_dir)
        self.before_ref = before_ref
        self.ref_unchanged = True
        self.attempted_commit_sha: str | None = None

    def _run_git(self, args, **kwargs):
        if args[0] != "update-ref":
            return super()._run_git(args, **kwargs)
        self.attempted_commit_sha = args[2] if len(args) >= 3 else None
        self.before_ref()
        # Only Git's explicit compare-and-swap old-value mismatch proves HEAD was never
        # switched to attempted_commit_sha. Signals, lock contention, or generic non-zero
        # exits cannot prove the ref stayed unchanged before failure.
        self.ref_unchanged = False
        result = super()._run_git(args, **kwargs)
        if result.returncode > 0:
            raw_err = getattr(result, "stderr", "")
            err_text = (
                raw_err.decode("utf-8", errors="replace")
                if isinstance(raw_err, bytes)
                else str(raw_err or "")
            ).lower()
            self.ref_unchanged = (
                "but expected" in err_text or "reference already exists" in err_text
            )
        return result


def _finish_commit_job(session, fence, proposal, rev, ts, **values):
    stmt = update(BackgroundJob).where(*_commit_key(proposal, rev))
    if fence is None:
        stmt = stmt.where(
            BackgroundJob.state.in_(("pending_dispatch", "queued", "running", "needs_reconcile"))
        )
    else:
        # Include time spent flushing the ledger, audit and build event in the final check.
        fence.check_heartbeat()
        session.flush()
        deadline, checked = lock_job(session, fence.job_id)
        fence.check_heartbeat()
        stmt = stmt.where(*_fenced_attempt(fence, proposal, rev, checked))
    changed = session.execute(
        stmt.values(lease_token=None, lease_until=None, updated_at=ts, **values)
    )
    if fence is not None:
        if changed.rowcount != 1:
            raise _lost_lease()
        require_commit_deadline(deadline, heartbeat_failed=fence.heartbeat_failed)


def _build_git_trailers(
    *,
    project_id: str,
    proposal_id: str,
    revision: int,
    manifest_sha256: str,
    evidence_sha256: str,
) -> dict[str, str]:
    return {
        "Semantica-Project": project_id,
        "Semantica-Proposal": proposal_id,
        "Semantica-Revision": str(revision),
        "Semantica-Manifest-SHA256": manifest_sha256,
        "Semantica-Evidence-SHA256": evidence_sha256 or "",
    }


def _new_commit_run(session, proposal, rev, ts):
    """A run keeps its original proposal, manifest and evidence through reconciliation."""
    run = ZoneCCommitRun(
        commit_run_id=f"zcr_{uuid4().hex[:12]}",
        project_id=proposal.project_id,
        proposal_id=proposal.proposal_id,
        revision=int(rev.revision),
        base_c_commit=rev.base_c_commit,
        manifest_version=rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
        manifest_sha256=rev.manifest_sha256,
        evidence_sha256=rev.evidence_sha256 or "",
        created_at=ts,
    )
    session.add(run)
    return run


def _apply_committed_revision_to_db(
    session,  # type: ignore[no-untyped-def]
    *,
    project: Project,
    proposal: Any,
    rev: Any,
    commit_run: ZoneCCommitRun | None,
    files: list[dict[str, Any]],
    commit_sha: str,
    parent_commit_sha: str | None,
    commit_message: str,
    actor: SessionData,
    request_id: str,
    ts: datetime,
    recovered_from_git: bool,
    group_event=None,
    grouped=False,
) -> ZoneCCommitRun:
    if not grouped:
        _apply_files(session, project, files, commit_sha, actor.user.user_id, ts)
    event = dict(
        project_id=project.project_id,
        commit_sha=commit_sha,
        proposal_id=proposal.proposal_id,
        revision=int(rev.revision),
        manifest_sha256=rev.manifest_sha256,
    )
    for item in files:
        session.add(
            ZoneCCommit(
                **event,
                commit_id=f"zcc_{uuid4().hex[:14]}",
                parent_commit_sha=parent_commit_sha,
                file_path=item["file_path"],
                content_sha256=item["content_sha256"],
                commit_message=commit_message,
                committed_by=actor.user.user_id,
                created_at=ts,
            )
        )

    build_job = (
        group_event
        if grouped
        else _ensure_s07_build_job(
            session,
            dict(**event, evidence_sha256=rev.evidence_sha256 or ""),
            actor.user.user_id,
            ts,
        )
    )

    file_paths_json = json.dumps([str(item["file_path"]) for item in files], ensure_ascii=False)
    if commit_run is None:
        commit_run = _new_commit_run(session, proposal, rev, ts)
        commit_run.commit_job_id = proposal.commit_job_id
    commit_run.status = "group_committed" if grouped else "committed"
    commit_run.commit_sha = commit_sha
    commit_run.parent_commit_sha = parent_commit_sha
    commit_run.file_paths_json = file_paths_json
    commit_run.commit_message = commit_message
    commit_run.build_job_id = build_job.job_id if build_job else None
    commit_run.recovered_from_git = recovered_from_git
    commit_run.error_code = None
    commit_run.error_message = None
    commit_run.conflict_details_json = None
    commit_run.committed_by_user_id = actor.user.user_id
    commit_run.committed_by_username = actor.user.username
    commit_run.committed_at = ts
    commit_run.updated_at = ts

    proposal.commit_status = "committed"
    proposal.committed_sha = commit_sha
    proposal.committed_revision = int(rev.revision)
    proposal.committed_at = ts
    proposal.build_job_id = commit_run.build_job_id
    proposal.commit_error_code = None
    proposal.commit_error_message = None
    proposal.commit_conflict_json = None
    proposal.updated_at = ts

    if proposal.linked_draft_id:
        draft = session.get(ZoneCDraft, proposal.linked_draft_id)
        if draft is not None and draft.status != "superseded_by_multifile":
            draft.status = "committed"
            draft.commit_message = commit_message
            draft.updated_at = ts

    record_actor_audit(
        session,
        actor,
        action="zone_c_revision_reconciled" if recovered_from_git else "zone_c_revision_committed",
        outcome="success",
        request_id=request_id,
        now=ts,
        reason_code=commit_run.commit_run_id,
    )
    return commit_run


def _approval_required(message: str) -> AppError:
    return AppError.conflict("SEMANTIC_APPROVAL_REQUIRED", message)


def put_zone_c_file(
    engine: Engine,
    project_id: str,
    payload: PutZoneCFileInput,
    *,
    actor: SessionData,
    request_id: str,
    zone_c_git_root: Path | None = None,
    now: datetime | None = None,
) -> ZoneCCommitData:
    """Commit an approved 1-file Zone C revision via real Git (locks multi-file proposals)."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    norm_path = require_writable_zone_c_path(payload.file_path)
    ts = _utc_now(now)

    with database_session(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        if payload.proposal_id:
            from .commit_groups import reject_held

            reject_held(session, project_id, payload.proposal_id, actor)
        val = _validate_file(session, project, norm_path, payload.yaml_content, require_valid=True)
        canonical_yaml = val.normalized_yaml
        content_sha = hashlib.sha256(canonical_yaml.encode("utf-8")).hexdigest()

        # Server-side S11 approval gate (never trusts client-supplied approval claims)
        if not payload.proposal_id or payload.revision is None:
            raise _approval_required(
                "Unapproved edits cannot be committed; save a draft and obtain human review first"
            )

    run = _execute_reconcile_or_commit(
        engine,
        project_id,
        proposal_id=payload.proposal_id,
        revision=payload.revision,
        expected_manifest_sha256=None,
        commit_message=payload.commit_message,
        actor=actor,
        request_id=request_id,
        reconcile_only=False,
        zone_c_git_root=zone_c_git_root,
        single_file=(norm_path, content_sha),
        now=ts,
    )
    with database_session(engine) as session:
        commit_row = session.scalars(
            select(ZoneCCommit).where(
                ZoneCCommit.project_id == project_id,
                ZoneCCommit.proposal_id == payload.proposal_id,
                ZoneCCommit.revision == payload.revision,
                ZoneCCommit.commit_sha == run.commit_sha,
                ZoneCCommit.file_path == norm_path,
                ZoneCCommit.content_sha256 == content_sha,
            )
        ).one()
        return project_row(
            ZoneCCommitData,
            commit_row,
            created_at_utc=_format_utc(commit_row.created_at),
        )


def lock_revision_actor(session, project_id, actor, permission):
    """Serialize review, resubmission and Git commit before reading proposal state."""
    from semantica_agent.modules.iam.usecases import resolve_job_actor
    from semantica_agent.modules.warehouse.publication import lock_project

    lock_project(session, project_id)
    fresh = resolve_job_actor(
        session, user_id=actor.user.user_id, job_id=actor.session_id, project_id=project_id
    )
    require_permission(fresh, permission, project_id=project_id)
    return fresh


def _execute_reconcile_or_commit(
    engine: Engine,
    project_id: str,
    *,
    proposal_id: str,
    revision: int,
    expected_manifest_sha256: str | None,
    commit_message: str | None,
    actor: SessionData,
    request_id: str,
    reconcile_only: bool,
    fence: CommitFence | None = None,
    single_file: tuple[str, str] | None = None,
    zone_c_git_root: Path | None = None,
    after_git_commit_hook: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> ZoneCCommitRunDetail:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    ts = _utc_now(now)

    with database_session(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        git_adapter = _resolve_git_adapter(engine, project, zone_c_git_root=zone_c_git_root)

    with git_adapter.project_lock():
        with database_session(engine) as session:
            actor = lock_revision_actor(session, project_id, actor, "knowledge:assets")
            from .commit_groups import reject_held

            reject_held(session, project_id, proposal_id, actor)
            project = _require_zone_c_project(session, project_id, require_writable=True)
            from semantica_agent.modules.distillation.models import (
                DistillationDecision,
                DistillationProposal,
                DistillationRevision,
            )
            from semantica_agent.modules.distillation.usecases import (
                _compute_blocking_counts,
                _require_fresh_zone_a_evidence,
                _revision_ambiguities,
                _revision_clarifications,
                _revision_evidence_refs,
                reviewed_files,
                verify_review_evidence,
            )

            proposal = session.scalar(
                select(DistillationProposal).where(
                    DistillationProposal.project_id == project_id,
                    DistillationProposal.proposal_id == proposal_id,
                )
            )
            if proposal is None:
                raise _approval_required("Approved proposal revision not found for this project")
            rev = session.scalar(
                select(DistillationRevision).where(
                    DistillationRevision.proposal_id == proposal_id,
                    DistillationRevision.revision == revision,
                )
            )
            if rev is None:
                raise _approval_required(
                    f"Revision {revision} not found on proposal '{proposal_id}'"
                )

            _check_fence(session, fence, proposal, rev)
            from .commit_groups import check_sources

            check_sources(session, rev)
            if proposal.commit_error_code == "SOURCE_REVOKED":
                raise AppError.conflict("SOURCE_REVOKED", "贡献授权已撤回，请重审")
            if proposal.commit_status == "evidence_only":
                raise AppError.conflict("EVIDENCE_ONLY", "仅证据修订无需 Git 提交")
            raw_files, recorded_base_commits = reviewed_files(rev)
            if single_file is not None:
                if len(raw_files) > 1:
                    raise AppError.conflict(
                        "MULTIFILE_REVISION_REQUIRES_ATOMIC_COMMIT",
                        "Single-file PUT cannot commit a multi-file revision",
                    )
                if (
                    len(raw_files) != 1
                    or (raw_files[0]["file_path"], raw_files[0]["content_sha256"]) != single_file
                ):
                    raise _approval_required("Path or content does not match the reviewed file")

            existing_run = session.scalar(
                select(ZoneCCommitRun).where(
                    ZoneCCommitRun.project_id == project_id,
                    ZoneCCommitRun.proposal_id == proposal_id,
                    ZoneCCommitRun.revision == revision,
                )
            )
            if existing_run is not None and existing_run.status in ("committed", "group_committed"):
                if (
                    expected_manifest_sha256
                    and existing_run.manifest_sha256 != expected_manifest_sha256
                ):
                    raise AppError.conflict(
                        "MANIFEST_HASH_MISMATCH",
                        f"Expected manifest '{expected_manifest_sha256}', "
                        f"committed manifest is '{existing_run.manifest_sha256}'",
                    )
                return _commit_run_to_detail(existing_run, idempotent_replay=True)

            if proposal.current_revision != revision:
                raise _approval_required(
                    f"Proposal '{proposal_id}' is at revision {proposal.current_revision}, "
                    f"cannot commit superseded revision {revision}"
                )
            if proposal.status != "approved" or proposal.approved_revision != revision:
                raise _approval_required(
                    f"Proposal '{proposal_id}' rev {revision} has status '{proposal.status}', "
                    "not 'approved'"
                )

            approve_decision = session.scalar(
                select(DistillationDecision)
                .where(
                    DistillationDecision.proposal_id == proposal_id,
                    DistillationDecision.revision == revision,
                    DistillationDecision.action == "approve",
                )
                .order_by(DistillationDecision.created_at.desc())
            )
            if approve_decision is None:
                raise _approval_required(
                    "Missing server-side approval decision record for this revision"
                )

            if (
                approve_decision.manifest_version != rev.manifest_version
                or not rev.base_c_commit
                or not rev.evidence_sha256
            ):
                raise AppError.conflict(
                    "BASELINE_REAPPROVAL_REQUIRED",
                    "Approved revision lacks verifiable baseline or frozen evidence; "
                    "create a new revision and re-review",
                )

            if not raw_files:
                raise AppError.invalid(
                    "DISTILL_EMPTY_FILES", "Approved revision contains zero files"
                )
            if (
                approve_decision.manifest_sha256 != rev.manifest_sha256
                or approve_decision.base_c_commit != rev.base_c_commit
                or approve_decision.base_commits_json != rev.base_commits_json
                or approve_decision.evidence_sha256 != rev.evidence_sha256
                or approve_decision.project_id != project_id
                or (
                    expected_manifest_sha256 is not None
                    and expected_manifest_sha256 != rev.manifest_sha256
                )
            ):
                raise AppError.conflict(
                    "MANIFEST_HASH_MISMATCH",
                    "Approved manifest digest mismatch; re-approval is required",
                )

            ev_refs = _revision_evidence_refs(rev, proposal)
            ev_items = [
                x for x in json.loads(rev.evidence_items_json or "[]") if isinstance(x, dict)
            ]
            pending_items = [
                x for x in json.loads(rev.pending_items_json or "[]") if isinstance(x, dict)
            ]
            conflicts = [x for x in json.loads(rev.conflicts_json or "[]") if isinstance(x, dict)]
            ambiguities = _revision_ambiguities(rev, proposal)
            clarifications = _revision_clarifications(rev, proposal)
            _, open_conf, unresolved_pend, unresolved_ambs, missing_ev = _compute_blocking_counts(
                source=proposal.source,
                evidence_refs=ev_refs,
                evidence_items=ev_items,
                pending_items=pending_items,
                conflicts=conflicts,
                ambiguities=ambiguities,
                clarifications=clarifications,
            )
            if open_conf > 0 or unresolved_pend > 0 or unresolved_ambs > 0 or missing_ev > 0:
                raise _approval_required(
                    "Unresolved S11 blockers prohibit committing this revision"
                )

            expected_files_map = {str(f["file_path"]): str(f["content_sha256"]) for f in raw_files}
            resolved_msg = (
                commit_message
                or (existing_run.commit_message if existing_run else "")
                or f"Apply approved {proposal_id} rev {revision}"
            )[:240]

            def failed_run(status, code, message):
                run = existing_run
                if run is None:
                    run = _new_commit_run(session, proposal, rev, ts)
                    run.file_paths_json = json.dumps(sorted(expected_files_map))
                    run.commit_message = resolved_msg
                run.status = proposal.commit_status = status
                run.error_code = proposal.commit_error_code = code
                run.error_message = proposal.commit_error_message = message
                run.updated_at = proposal.updated_at = ts
                return run

            def persist(files, sha, parent, message, *, recovered):
                if fence is not None:
                    fence.check_heartbeat()
                run = _apply_committed_revision_to_db(
                    session,
                    project=project,
                    proposal=proposal,
                    rev=rev,
                    commit_run=existing_run,
                    files=files,
                    commit_sha=sha,
                    parent_commit_sha=parent,
                    commit_message=message,
                    actor=actor,
                    request_id=request_id,
                    ts=ts,
                    recovered_from_git=recovered,
                )
                _finish_commit_job(
                    session,
                    fence,
                    proposal,
                    rev,
                    ts,
                    state="succeeded",
                    error_code=None,
                    error_message=None,
                    result_json=json.dumps(
                        {"commit_sha": sha, "build_job_id": run.build_job_id}, separators=(",", ":")
                    ),
                )
                session.commit()
                return _commit_run_to_detail(run)

            from .batch_validator import matches_review, needs_b_snapshot

            frozen = verify_review_evidence(rev)
            baseline_map = load_baseline_file_records(session, project_id)
            try:
                head_info = git_adapter.inspect_head_commit()
            except (AppError, OSError, UnicodeError) as exc:
                raise AppError.conflict(
                    "COMMIT_HEAD_UNKNOWN", "无法确认 Git HEAD，需核对后恢复"
                ) from exc
            if head_info is None and (
                project.git_head or not verified_empty_repository(git_adapter)
            ):
                raise AppError.conflict("COMMIT_HEAD_UNKNOWN", "无法确认 Git HEAD，需核对后恢复")
            recovering = head_info is not None and (
                head_info.trailers.get("Semantica-Proposal") == proposal_id
                and head_info.trailers.get("Semantica-Revision") == str(revision)
            )
            if not recovering:
                from semantica_agent.modules.distillation.approved_evidence import check_parents
                from semantica_agent.modules.distillation.topic_evidence import verify_topics

                check_parents(session, project, raw_files, frozen)
                verify_topics(session, rev, raw_files, frozen, fresh=True)
                from semantica_agent.modules.distillation.usecases import check_origin

                check_origin(session, project, proposal, actor)
                _require_fresh_zone_a_evidence(
                    session, project_id, rev, ev_refs, ev_items, conflicts
                )

            overlay_res = validate_zone_c_batch_overlay(
                pending_history=lambda refs: pending_history(session, project_id, refs),
                baseline_files=baseline_map,
                project_type=project.project_type,
                changes=[
                    BatchFileChangeInput(
                        file_path=str(rf["file_path"]),
                        operation=str(rf.get("operation", "update")),
                        yaml_content=str(rf["yaml_content"]),
                    )
                    for rf in raw_files
                ],
            )
            expected_parent = project.git_head or None
            baseline_tree = {path: r.yaml_content for path, r in baseline_map.items()}
            parent_verified = git_adapter.has_verified_parent(
                expected_parent, rev.base_c_commit, baseline_tree
            )
            dependencies_current = overlay_res.valid and matches_review(
                frozen, overlay_res.impact_summary
            )
            safe_overlay = (
                parent_verified
                and dependencies_current
                and overlay_res.manifest_sha256 == rev.manifest_sha256
            )
            # 1. Pre-crash Git HEAD inspection & exact trailer/parent/path/digest verification
            if recovering and head_info is not None:
                expected_tree = baseline_tree.copy()
                for f in raw_files:
                    if f["operation"] == "delete":
                        expected_tree.pop(f["file_path"], None)
                    else:
                        expected_tree[f["file_path"]] = f["yaml_content"]

                def _head_matches_expected_blobs() -> bool:
                    # The pinned tree has already been compared in full. For unchanged
                    # approved paths, reuse it instead of reopening a moving HEAD per file.
                    changed = head_info.changed_files
                    if not changed.keys() <= expected_files_map.keys():
                        return False
                    for path, digest in expected_files_map.items():
                        actual = changed.get(path)
                        if actual is None and path in expected_tree:
                            actual = hashlib.sha256(expected_tree[path].encode()).hexdigest()
                        if actual != digest:
                            return False
                    return git_adapter.get_head_sha() == head_info.commit_sha

                # An interrupted pre-upgrade write cannot be rebased. Match its exact parent.
                legacy_recovery = (
                    "review_dependencies" not in frozen
                    and rev.base_c_commit == (expected_parent or "empty_tree")
                    and parent_verified
                    and overlay_res.valid
                    and overlay_res.manifest_sha256 == rev.manifest_sha256
                )
                matches_all = (
                    head_info.trailers.get("Semantica-Project") == project_id
                    and head_info.trailers.get("Semantica-Manifest-SHA256") == rev.manifest_sha256
                    and head_info.trailers.get("Semantica-Evidence-SHA256", "")
                    == (rev.evidence_sha256 or "")
                    and head_info.parent_sha == expected_parent
                    and (safe_overlay or legacy_recovery)
                    and git_adapter.read_tree(head_info.commit_sha) == expected_tree
                    and not head_info.has_non_zone_c_changes
                    and _head_matches_expected_blobs()
                )
                if not matches_all:
                    mismatch_msg = (
                        "Git HEAD trailers reference this proposal revision, but parent, paths, "
                        "or file digests do not match the frozen manifest"
                    )
                    mismatch = failed_run(
                        "needs_reconcile", "COMMIT_RECONCILE_MISMATCH", mismatch_msg
                    )
                    mismatch.commit_sha = head_info.commit_sha
                    mismatch.parent_commit_sha = head_info.parent_sha
                    _finish_commit_job(
                        session,
                        fence,
                        proposal,
                        rev,
                        ts,
                        state="needs_reconcile",
                        error_code="COMMIT_RECONCILE_MISMATCH",
                        error_message=mismatch_msg,
                    )
                    session.commit()
                    raise AppError.conflict("COMMIT_RECONCILE_MISMATCH", mismatch_msg)

                return persist(
                    raw_files,
                    head_info.commit_sha,
                    head_info.parent_sha,
                    head_info.subject or resolved_msg,
                    recovered=True,
                )

            if reconcile_only:
                raise AppError.conflict(
                    "COMMIT_RECONCILE_NOT_FOUND",
                    f"No matching Git commit found at HEAD for '{proposal_id}' revision {revision}",
                )

            # A completed Git write must still reconcile even if A or B1 changed afterwards.
            if needs_b_snapshot(frozen) or any(f.get("layer") == "mapping" for f in raw_files):
                from semantica_agent.modules.warehouse.usecases import (
                    _resolve_target_succeeded_batch,
                )

                batch = _resolve_target_succeeded_batch(session, project_id, None)
                if (batch.batch_id if batch else "b_snap_empty") != rev.b_snapshot_ref:
                    raise AppError.conflict(
                        "MAPPING_VERSION_STALE", "审批后 B1 快照已变化，请重新核对映射"
                    )

            # 2. Check separate whole-tree HEAD and per-path baselines
            live_git_head = (head_info.commit_sha if head_info else None) or "empty_tree"
            live_db_head = project.git_head or "empty_tree"
            live_file_shas = {
                path: sha
                for path, sha in session.execute(
                    select(ZoneCFile.file_path, ZoneCFile.commit_sha).where(
                        ZoneCFile.project_id == project_id,
                        ZoneCFile.file_path.in_(recorded_base_commits),
                    )
                )
            }
            drifted_paths: list[dict[str, str | None]] = []
            for path_key, expected_sha in recorded_base_commits.items():
                actual_sha = live_file_shas.get(path_key)
                if actual_sha != expected_sha:
                    drifted_paths.append(
                        {
                            "file_path": path_key,
                            "expected_commit": expected_sha,
                            "live_commit": actual_sha,
                        }
                    )

            def baseline_conflict(live_git_head):
                conflict_details: dict[str, Any] = {
                    "reason": "Baseline commit moved before atomic Git commit executed",
                    "expected_base_c_commit": rev.base_c_commit,
                    "live_git_head": live_git_head,
                    "live_db_head": live_db_head,
                    "drifted_paths": drifted_paths,
                    "parent_verified": parent_verified,
                    "dependencies_current": dependencies_current,
                    "reviewed_dependencies": frozen.get("review_dependencies"),
                    "live_dependencies": overlay_res.impact_summary.get("review_dependencies"),
                    "preserved_revision": revision,
                }
                conflict_json = json.dumps(conflict_details, ensure_ascii=False)
                conflict_msg = (
                    f"Base commit drifted from '{rev.base_c_commit}' "
                    f"(live Git HEAD '{live_git_head}', DB head '{live_db_head}'); "
                    "human content preserved, re-review on current HEAD required"
                )
                conflict = failed_run("conflict", "BASE_COMMIT_STALE", conflict_msg)
                conflict.conflict_details_json = proposal.commit_conflict_json = conflict_json
                proposal.status = "pending_review"
                proposal.approved_revision = None
                proposal.approved_by_user_id = None
                proposal.approved_by_username = None
                proposal.approved_at = None

                session.add(
                    DistillationDecision(
                        decision_id=f"ddec_{uuid4().hex[:12]}",
                        proposal_id=proposal_id,
                        project_id=project_id,
                        revision=revision,
                        action="commit_conflict",
                        reviewer_user_id=actor.user.user_id,
                        reviewer_username=actor.user.username,
                        comment=conflict_msg,
                        manifest_sha256=rev.manifest_sha256,
                        manifest_version=rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
                        evidence_sha256=rev.evidence_sha256 or "",
                        base_c_commit=rev.base_c_commit,
                        base_commits_json=rev.base_commits_json,
                        created_at=ts,
                    )
                )
                if proposal.linked_draft_id:
                    linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
                    if (
                        linked_draft is not None
                        and linked_draft.status != "superseded_by_multifile"
                    ):
                        linked_draft.status = "pending_review"
                        linked_draft.updated_at = ts

                record_actor_audit(
                    session,
                    actor,
                    action="zone_c_commit_conflict",
                    outcome="conflict",
                    request_id=request_id,
                    now=ts,
                    reason_code=f"{project_id}:{proposal_id}:rev{revision}",
                )
                _finish_commit_job(
                    session,
                    fence,
                    proposal,
                    rev,
                    ts,
                    state="failed",
                    error_code="BASE_COMMIT_STALE",
                    error_message=conflict_msg,
                )
                session.commit()
                raise AppError.conflict(
                    "BASE_COMMIT_STALE",
                    conflict_msg,
                    data={
                        "commit_run_id": conflict.commit_run_id,
                        "conflict": conflict_details,
                    },
                )

            if live_git_head != live_db_head or drifted_paths or not safe_overlay:
                baseline_conflict(live_git_head)

            from semantica_agent.modules.semantics.join_proofs import require_join_reports

            from .ledger import require_promotions

            require_promotions(
                session,
                project,
                raw_files,
                rev.b_snapshot_ref,
                frozen,
                revision=rev,
                actor_user_id=actor.user.user_id,
                grain_permission="knowledge:assets",
            )
            require_join_reports(
                session,
                project,
                raw_files,
                rev.b_snapshot_ref,
                actor_user_id=actor.user.user_id,
                grain_permission="knowledge:assets",
            )

            writer = _FencedGitAdapter(
                git_adapter.repo_dir, lambda: _check_fence(session, fence, proposal, rev)
            )
            try:
                new_sha, parent_sha = writer.commit_files_atomically(
                    expected_head=live_git_head,
                    files=[
                        (f.file_path, None if f.operation == "delete" else f.yaml_content)
                        for f in overlay_res.prepared_files
                    ],
                    commit_message=resolved_msg,
                    trailers=_build_git_trailers(
                        project_id=project_id,
                        proposal_id=proposal_id,
                        revision=revision,
                        manifest_sha256=rev.manifest_sha256,
                        evidence_sha256=rev.evidence_sha256 or "",
                    ),
                    author_name=actor.user.username,
                    author_email=f"{actor.user.username}@semantica.local.invalid",
                )
            except AppError as exc:
                if exc.code == "BASE_COMMIT_STALE":
                    if not writer.ref_unchanged:
                        raise AppError.conflict(
                            "COMMIT_OUTCOME_UNKNOWN", "无法确认 Git 引用切换状态"
                        ) from exc
                    try:
                        observed = writer.get_head_sha()
                        empty_ok = observed is not None or verified_empty_repository(writer)
                    except (AppError, OSError, UnicodeError) as read_exc:
                        raise AppError.conflict(
                            "COMMIT_HEAD_UNKNOWN", "无法确认 Git HEAD"
                        ) from read_exc
                    if not empty_ok:
                        raise AppError.conflict("COMMIT_HEAD_UNKNOWN", "无法确认 Git HEAD") from exc
                    expected_sha = None if live_git_head in (None, "empty_tree") else live_git_head
                    if observed == expected_sha or (
                        writer.attempted_commit_sha and observed == writer.attempted_commit_sha
                    ):
                        raise AppError.conflict(
                            "COMMIT_OUTCOME_UNKNOWN", "无法确认 Git 引用切换状态"
                        ) from exc
                    baseline_conflict(observed or "empty_tree")
                raise
            if after_git_commit_hook is not None:
                after_git_commit_hook(new_sha)

            # 5. Persist DB state, ZoneCCommit ledger, Project.git_head, and S07 build trigger
            prepared_dicts = [
                {
                    "file_path": f.file_path,
                    "operation": f.operation,
                    "layer": f.layer,
                    "template_version": f.template_version,
                    "yaml_content": f.yaml_content,
                    "content_sha256": f.content_sha256,
                }
                for f in overlay_res.prepared_files
            ]
            return persist(prepared_dicts, new_sha, parent_sha, resolved_msg, recovered=False)


def commit_approved_revision(
    engine: Engine,
    project_id: str,
    payload: CommitApprovedRevisionInput,
    *,
    actor: SessionData,
    request_id: str,
    zone_c_git_root: Path | None = None,
    after_git_commit_hook: Callable[[str], None] | None = None,
    fence: CommitFence | None = None,
    now: datetime | None = None,
) -> ZoneCCommitRunDetail:
    """Idempotently commit a frozen, S11-approved multi-file revision into Git & enqueue S07."""
    return _execute_reconcile_or_commit(
        engine,
        project_id,
        proposal_id=payload.proposal_id,
        revision=payload.revision,
        expected_manifest_sha256=payload.expected_manifest_sha256,
        commit_message=payload.commit_message,
        actor=actor,
        request_id=request_id,
        reconcile_only=False,
        fence=fence,
        zone_c_git_root=zone_c_git_root,
        after_git_commit_hook=after_git_commit_hook,
        now=now,
    )


def reconcile_zone_c_commit(
    engine: Engine,
    project_id: str,
    payload: ReconcileZoneCCommitInput,
    *,
    actor: SessionData,
    request_id: str,
    zone_c_git_root: Path | None = None,
    now: datetime | None = None,
) -> ZoneCCommitRunDetail:
    """Verify Git HEAD commit trailers/parent/digests after crash and backfill DB + S07."""
    return _execute_reconcile_or_commit(
        engine,
        project_id,
        proposal_id=payload.proposal_id,
        revision=payload.revision,
        expected_manifest_sha256=None,
        commit_message=None,
        actor=actor,
        request_id=request_id,
        reconcile_only=True,
        zone_c_git_root=zone_c_git_root,
        now=now,
    )


def list_zone_c_commits(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    proposal_id: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> ZoneCCommitRunsData:
    """List Zone C commit runs and current Git HEAD for a project."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        conditions = [ZoneCCommitRun.project_id == project_id]
        if proposal_id and proposal_id.strip():
            conditions.append(ZoneCCommitRun.proposal_id == proposal_id.strip())
        total = (
            session.scalar(select(func.count()).select_from(ZoneCCommitRun).where(*conditions)) or 0
        )
        offset = (page - 1) * page_size
        if total == 0 or offset >= total:
            runs = []
        else:
            stmt = (
                select(ZoneCCommitRun)
                .where(*conditions)
                .order_by(ZoneCCommitRun.created_at.desc(), ZoneCCommitRun.commit_run_id.desc())
                .offset(offset)
                .limit(page_size)
            )
            runs = list(session.scalars(stmt).all())
        return ZoneCCommitRunsData(
            project_id=project_id,
            current_head=project.git_head,
            items=[_commit_run_to_detail(r) for r in runs],
            page=page,
            page_size=page_size,
            total=total,
            total_pages=page_count(total, page_size),
        )
