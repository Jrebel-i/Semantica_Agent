"""Use cases and Pydantic contracts for Zone C semantic catalog, validation, and drafts."""

from __future__ import annotations

import difflib
import hashlib
import json
from collections.abc import Callable
from datetime import datetime
from math import ceil
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field, field_validator
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.documents.snapshots import (
    current_snapshot_ref,
    require_current_evidence,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _record_audit,
    _utc_now,
)
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.batch_validator import (
    MANIFEST_ALGORITHM_VERSION,
    BaselineFileRecord,
    BatchFileChangeInput,
    compute_manifest_sha256_v1,
    parse_doc_safely,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.git_repo import (
    ZoneCGitAdapter,
    resolve_project_git_repo,
)
from semantica_agent.modules.semantics.legacy_importer import build_legacy_import_plan
from semantica_agent.modules.semantics.lifecycle import definition_digest, effective_tree, entries
from semantica_agent.modules.semantics.models import (
    ZoneCCommit,
    ZoneCCommitRun,
    ZoneCDraft,
    ZoneCEntity,
    ZoneCFile,
)
from semantica_agent.modules.semantics.validator import (
    render_canonical_yaml,
    require_writable_zone_c_path,
    validate_zone_c_document,
    validate_zone_c_path,
)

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

    a_snapshot_ref: str | None = None

    @field_validator("file_path", mode="before")
    @classmethod
    def _strip_path(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class ValidateZoneCData(BaseModel):
    """Response payload for strict Zone C validation (and YAML<->Form conversion)."""

    valid: bool
    a_snapshot_ref: str | None = None
    document_versions: dict[str, str] = Field(default_factory=dict)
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


class ZoneCReviewItemModel(BaseModel):
    """Item flagged for human review during legacy migration or ambiguity inspection."""

    target_ref: str
    category: str
    reason: str


class ZoneCDraftSummary(BaseModel):
    """Saved manual or legacy-migration draft awaiting human approval."""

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
    batch_manifest_sha256: str | None = None
    review_items: list[ZoneCReviewItemModel] = Field(default_factory=list)
    stripped_legacy_states: list[str] = Field(default_factory=list)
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
    override_source: str | None = None
    override_diff: str | None = None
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

    @field_validator("file_path", mode="before")
    @classmethod
    def _strip_path(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class PutZoneCFileInput(BaseModel):
    """Payload for PUT /api/v1/knowledge/{project_id}/zone-c/files."""

    file_path: str = Field(min_length=1, max_length=240)
    yaml_content: str = Field(min_length=1)
    commit_message: str = Field(min_length=1, max_length=240)
    proposal_id: str | None = Field(default=None, max_length=64)
    revision: int | None = Field(default=None, ge=1)

    @field_validator("file_path", "commit_message", mode="before")
    @classmethod
    def _strip_strings(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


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
    revision: int = Field(ge=1)
    expected_manifest_sha256: str | None = Field(default=None, max_length=64)
    commit_message: str | None = Field(default=None, max_length=240)

    @field_validator("proposal_id", "commit_message", mode="before")
    @classmethod
    def _strip_optional_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class ReconcileZoneCCommitInput(BaseModel):
    """Payload for POST /api/v1/knowledge/{project_id}/zone-c/commits/reconcile."""

    proposal_id: str = Field(min_length=1, max_length=64)
    revision: int = Field(ge=1)

    @field_validator("proposal_id", mode="before")
    @classmethod
    def _strip_proposal_id(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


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


class ImportLegacyInput(BaseModel):
    """Payload for POST /api/v1/knowledge/{project_id}/zone-c/import-legacy."""

    domain: str = Field(default="air", min_length=1, max_length=48)
    legacy_concepts_yaml: str | None = None
    legacy_metrics_yaml: str | None = None


class ImportLegacyData(BaseModel):
    """Diff-only legacy import result with human-review checklist & stripped states."""

    project_id: str
    project_type: str
    created_drafts: list[ZoneCDraftSummary]
    skipped_unchanged_paths: list[str]
    skipped_duplicate_paths: list[str]
    review_items: list[ZoneCReviewItemModel]
    stripped_legacy_states: list[str]
    batch_manifest_sha256: str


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
    a_snapshot_ref: str | None = None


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


class ValidateZoneCBatchData(BaseModel):
    """Full-tree overlay validation response with v1 4-field manifest & impact analysis."""

    valid: bool
    a_snapshot_ref: str | None = None
    document_versions: dict[str, str] = Field(default_factory=dict)
    manifest_version: str = MANIFEST_ALGORITHM_VERSION
    manifest_sha256: str = ""
    base_c_commit: str | None = None
    base_commits: dict[str, str | None] = Field(default_factory=dict)
    issues: list[BatchIssueModel] = Field(default_factory=list)
    impact_summary: dict[str, Any] = Field(default_factory=dict)
    files_summary: list[BatchFileSummaryModel] = Field(default_factory=list)


def _require_zone_c_project(session, project_id: str, *, require_writable: bool) -> Project:  # type: ignore[no-untyped-def]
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


def _load_peer_docs(session, project_id: str) -> dict[str, dict[str, Any]]:  # type: ignore[no-untyped-def]
    rows = session.scalars(select(ZoneCFile).where(ZoneCFile.project_id == project_id)).all()
    out: dict[str, dict[str, Any]] = {}
    for row in rows:
        res = validate_zone_c_document(
            file_path=row.file_path,
            yaml_content=row.yaml_content,
            project_type="warehouse",  # only parsing YAML structure here
            peer_docs={},
        )
        if res.structured_doc is not None:
            out[row.file_path] = res.structured_doc
    return out


def _build_folder_tree(files: list[ZoneCFile]) -> list[ZoneCFolderNode]:
    folder_counts: dict[str, int] = {}
    for row in files:
        parts = row.file_path.split("/")
        for depth in range(1, len(parts)):
            f_path = "/".join(parts[:depth])
            folder_counts[f_path] = folder_counts.get(f_path, 0) + 1

    nodes: dict[str, ZoneCFolderNode] = {}
    for path in sorted(folder_counts.keys()):
        nodes[path] = ZoneCFolderNode(
            path=path,
            name=path.rsplit("/", 1)[-1],
            file_count=folder_counts[path],
            children=[],
        )

    roots: list[ZoneCFolderNode] = []
    for path in sorted(nodes.keys()):
        if "/" in path:
            parent_path = path.rsplit("/", 1)[0]
            if parent_path in nodes:
                nodes[parent_path].children.append(nodes[path])
                continue
        roots.append(nodes[path])
    return roots


def _draft_to_summary(row: ZoneCDraft) -> ZoneCDraftSummary:
    return ZoneCDraftSummary(
        draft_id=row.draft_id,
        proposal_id=row.proposal_id,
        revision=int(row.revision),
        project_id=row.project_id,
        file_path=row.file_path,
        operation=row.operation,
        layer=row.layer,
        template_version=int(row.template_version),
        base_commit=row.base_commit,
        yaml_content=row.yaml_content,
        content_sha256=row.content_sha256,
        diff_text=row.diff_text,
        status=row.status,
        source=row.source,
        batch_manifest_sha256=row.batch_manifest_sha256,
        review_items=[
            ZoneCReviewItemModel(**item) for item in json.loads(row.review_items_json or "[]")
        ],
        stripped_legacy_states=list(json.loads(row.stripped_states_json or "[]")),
        commit_message=row.commit_message,
        created_at_utc=_format_utc(row.created_at),
        updated_at_utc=_format_utc(row.updated_at),
    )


def _extract_mapping_artifacts(
    files: list[ZoneCFile],
) -> tuple[list[ZoneCDatasetView], list[ZoneCBindingView], list[ZoneCJoinView], set[str]]:
    datasets: list[ZoneCDatasetView] = []
    ds_table_map: dict[str, str] = {}
    ds_fields_map: dict[str, dict[str, Any]] = {}
    raw_bindings: list[tuple[str, dict[str, Any]]] = []
    joins: list[ZoneCJoinView] = []

    mapping_docs = effective_tree(
        {
            row.file_path: parse_doc_safely(row.yaml_content)
            for row in files
            if row.layer == "mapping"
        }
    )
    for row in files:
        if row.layer != "mapping":
            continue
        doc = mapping_docs[row.file_path]
        for ds in doc.get("datasets") or []:
            if isinstance(ds, dict) and isinstance(ds.get("name"), str):
                name = ds["name"]
                tbl = str(ds.get("table_ref") or "")
                fields = dict(ds.get("fields") or {})
                ds_table_map[name] = tbl
                ds_fields_map[name] = fields
                datasets.append(
                    ZoneCDatasetView(
                        name=name,
                        table_ref=tbl,
                        grain=[str(g) for g in (ds.get("grain") or [])],
                        fields=fields,
                        file_path=row.file_path,
                    )
                )
        for b in doc.get("concept_mappings") or []:
            if isinstance(b, dict):
                raw_bindings.append((row.file_path, b))
        for j in doc.get("joins") or []:
            if isinstance(j, dict) and isinstance(j.get("ref"), str):
                joins.append(
                    ZoneCJoinView(
                        ref=j["ref"],
                        from_dataset=str(j.get("from") or ""),
                        to_dataset=str(j.get("to") or ""),
                        join_keys=[
                            {"from": str(k.get("from")), "to": str(k.get("to"))}
                            for k in (j.get("join_keys") or [])
                            if isinstance(k, dict)
                        ],
                        partition_alignment=j.get("partition_alignment"),
                        cardinality=str(j.get("cardinality") or "ManyToOne"),
                        is_default_join=bool(j.get("is_default_join", False)),
                        verification_status="unverified",
                        file_path=row.file_path,
                    )
                )

    bindings: list[ZoneCBindingView] = []
    bound_concept_refs: set[str] = set()
    for fpath, b in raw_bindings:
        c_ref = str(b.get("concept_ref") or "")
        ds_name = str(b.get("dataset") or "")
        fld_name = str(b.get("field") or "")
        col_meta = ds_fields_map.get(ds_name, {}).get(fld_name)
        col_name = str(col_meta.get("column")) if isinstance(col_meta, dict) else fld_name
        bound_concept_refs.add(c_ref)
        bindings.append(
            ZoneCBindingView(
                binding_ref=str(b.get("ref") or ""),
                role_alias=b.get("role_alias"),
                concept_ref=c_ref,
                dataset=ds_name,
                table_ref=ds_table_map.get(ds_name, ""),
                field=fld_name,
                column=col_name,
                filter_predicate=b.get("filter_predicate"),
                composite_keys=[str(k) for k in (b.get("composite_keys") or [])],
                file_path=fpath,
            )
        )
    return datasets, bindings, joins, bound_concept_refs


def _reindex_project_entities(
    session,  # type: ignore[no-untyped-def]
    *,
    project_id: str,
    project_type: str,
    ts: datetime,
) -> None:
    """Re-index all `zone_c_entities` for a project so cross-file binding status stays exact."""
    files = session.scalars(
        select(ZoneCFile)
        .where(ZoneCFile.project_id == project_id)
        .order_by(ZoneCFile.file_path.asc())
    ).all()

    datasets, _bindings, _joins, bound_concept_refs = (
        _extract_mapping_artifacts(list(files))
        if project_type == "warehouse"
        else ([], [], [], set())
    )
    dataset_names = {d.name for d in datasets}

    # Build metric dataset map for derived binding resolution
    metric_dataset_map: dict[str, str] = {}
    parsed_files: list[tuple[ZoneCFile, dict[str, Any]]] = []
    for row in files:
        res = validate_zone_c_document(
            file_path=row.file_path,
            yaml_content=row.yaml_content,
            project_type="warehouse",
            peer_docs={},
        )
        doc = res.structured_doc
        if isinstance(doc, dict):
            parsed_files.append((row, doc))
            if doc.get("layer") == "semantic":
                for m in doc.get("metrics") or []:
                    if isinstance(m, dict) and isinstance(m.get("ref"), str):
                        if m.get("scope") == "dataset" and isinstance(m.get("dataset"), str):
                            metric_dataset_map[m["ref"]] = m["dataset"]

    effective = effective_tree({row.file_path: doc for row, doc in parsed_files})
    # Delete existing entities and insert cleanly
    old_entities = session.scalars(
        select(ZoneCEntity).where(ZoneCEntity.project_id == project_id)
    ).all()
    for ent in old_entities:
        session.delete(ent)
    session.flush()

    for row, _ in parsed_files:
        doc = effective[row.file_path]
        layer = row.layer
        for key, kind in (("rules", "rule"), ("segments", "segment")):
            for item in doc.get(key, []):
                session.add(
                    ZoneCEntity(
                        entity_id=f"ent_{uuid4().hex[:14]}",
                        project_id=project_id,
                        entity_ref=item["ref"],
                        entity_kind=kind,
                        sub_type="业务规则" if kind == "rule" else "筛选切片",
                        display_name=item["display_name"],
                        description=item.get("description", ""),
                        file_path=row.file_path,
                        layer=layer,
                        origin="override" if item.get("overrides") else "manual",
                        binding_status="not_applicable" if kind == "rule" else "unverified",
                        payload_json=json.dumps(item, ensure_ascii=False),
                        commit_sha=row.commit_sha,
                        updated_at=ts,
                    )
                )
        if layer == "ontology":
            for c in doc.get("concepts") or []:
                if not isinstance(c, dict) or not isinstance(c.get("ref"), str):
                    continue
                c_ref = c["ref"]
                if project_type == "knowledge_only":
                    b_status = "not_applicable"
                elif c_ref in bound_concept_refs:
                    b_status = "bound"
                else:
                    b_status = "unbound"
                session.add(
                    ZoneCEntity(
                        entity_id=f"ent_{uuid4().hex[:14]}",
                        project_id=project_id,
                        entity_ref=c_ref,
                        entity_kind="concept",
                        sub_type=str(c.get("concept_type") or ""),
                        display_name=str(c.get("display_name") or c_ref),
                        description=str(c.get("description") or ""),
                        file_path=row.file_path,
                        layer=layer,
                        origin=str(c.get("origin") or "manual"),
                        binding_status=b_status,
                        payload_json=json.dumps(c, ensure_ascii=False),
                        commit_sha=row.commit_sha,
                        updated_at=ts,
                    )
                )
        elif layer == "semantic":
            for m in doc.get("metrics") or []:
                if not isinstance(m, dict) or not isinstance(m.get("ref"), str):
                    continue
                m_ref = m["ref"]
                scope = str(m.get("scope") or "dataset")
                if project_type == "knowledge_only":
                    b_status = "not_applicable"
                elif scope == "dataset":
                    b_status = "bound" if m.get("dataset") in dataset_names else "unbound"
                else:
                    deps = m.get("depends_on_metrics") or []
                    all_deps_bound = bool(deps) and all(
                        metric_dataset_map.get(d) in dataset_names for d in deps
                    )
                    b_status = "bound" if all_deps_bound else "unbound"
                session.add(
                    ZoneCEntity(
                        entity_id=f"ent_{uuid4().hex[:14]}",
                        project_id=project_id,
                        entity_ref=m_ref,
                        entity_kind="metric",
                        sub_type=scope,
                        display_name=str(m.get("display_name") or m_ref),
                        description=str(m.get("description") or ""),
                        file_path=row.file_path,
                        layer=layer,
                        origin=str(m.get("origin") or "manual"),
                        binding_status=b_status,
                        payload_json=json.dumps(m, ensure_ascii=False),
                        commit_sha=row.commit_sha,
                        updated_at=ts,
                    )
                )
        elif layer == "mapping" and project_type == "warehouse":
            m_ref = str(doc.get("ref") or f"mapping:{row.file_path}")
            session.add(
                ZoneCEntity(
                    entity_id=f"ent_{uuid4().hex[:14]}",
                    project_id=project_id,
                    entity_ref=m_ref,
                    entity_kind="mapping",
                    sub_type="mapping",
                    display_name=m_ref,
                    description=(
                        "Mapping document for "
                        + ", ".join(d.get("name", "") for d in doc.get("datasets") or [])
                    ),
                    file_path=row.file_path,
                    layer=layer,
                    origin="manual",
                    binding_status="unverified",
                    payload_json=json.dumps(doc, ensure_ascii=False),
                    commit_sha=row.commit_sha,
                    updated_at=ts,
                )
            )
            for ds in doc.get("datasets") or []:
                if isinstance(ds, dict) and isinstance(ds.get("name"), str):
                    ds_name = ds["name"]
                    session.add(
                        ZoneCEntity(
                            entity_id=f"ent_{uuid4().hex[:14]}",
                            project_id=project_id,
                            entity_ref=f"dataset:{ds_name}",
                            entity_kind="dataset",
                            sub_type="dataset",
                            display_name=ds_name,
                            description=str(ds.get("table_ref") or ""),
                            file_path=row.file_path,
                            layer=layer,
                            origin="manual",
                            binding_status="bound",
                            payload_json=json.dumps(ds, ensure_ascii=False),
                            commit_sha=row.commit_sha,
                            updated_at=ts,
                        )
                    )
            for b in doc.get("concept_mappings") or []:
                if isinstance(b, dict) and isinstance(b.get("ref"), str):
                    session.add(
                        ZoneCEntity(
                            entity_id=f"ent_{uuid4().hex[:14]}",
                            project_id=project_id,
                            entity_ref=b["ref"],
                            entity_kind="binding",
                            sub_type="binding",
                            display_name=(
                                f"{b.get('concept_ref')} -> {b.get('dataset')}.{b.get('field')}"
                            ),
                            description=str(b.get("filter_predicate") or ""),
                            file_path=row.file_path,
                            layer=layer,
                            origin="manual",
                            binding_status="bound",
                            payload_json=json.dumps(b, ensure_ascii=False),
                            commit_sha=row.commit_sha,
                            updated_at=ts,
                        )
                    )
            for j in doc.get("joins") or []:
                if isinstance(j, dict) and isinstance(j.get("ref"), str):
                    session.add(
                        ZoneCEntity(
                            entity_id=f"ent_{uuid4().hex[:14]}",
                            project_id=project_id,
                            entity_ref=j["ref"],
                            entity_kind="join",
                            sub_type=str(j.get("cardinality") or ""),
                            display_name=f"{j.get('from')} -> {j.get('to')}",
                            description=f"join {j.get('from')} -> {j.get('to')}",
                            file_path=row.file_path,
                            layer=layer,
                            origin="manual",
                            binding_status="unverified",
                            payload_json=json.dumps(j, ensure_ascii=False),
                            commit_sha=row.commit_sha,
                            updated_at=ts,
                        )
                    )


class _ScenarioDocuments:
    """Resolve only cited documents, pinning one S04 snapshot for the validation request."""

    def __init__(self, session: Session, project_id: str, expected: str | None):
        self.session = session
        self.project_id = project_id
        self.expected = expected
        self.snapshot: str | None = None
        self.versions: dict[str, str] = {}

    def __call__(self, ids: set[str]) -> dict[str, str]:
        self.snapshot = current_snapshot_ref(self.session, self.project_id)
        if self.expected is not None and self.expected != self.snapshot:
            return {}
        try:
            self.versions = require_current_evidence(
                self.session, self.project_id, self.snapshot, ids
            )
        except AppError as error:
            if error.code != "A_EVIDENCE_STALE":
                raise
            return {}
        return self.versions


def validate_zone_c_payload(
    engine: Engine,
    project_id: str,
    payload: ValidateZoneCInput,
    *,
    actor: SessionData,
) -> ValidateZoneCData:
    """Validate YAML or form payload strictly without side effects."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        peer_docs = _load_peer_docs(session, project_id)
        documents = _ScenarioDocuments(session, project_id, payload.a_snapshot_ref)
        res = validate_zone_c_document(
            file_path=payload.file_path,
            yaml_content=payload.yaml_content,
            structured_doc=payload.structured_doc,
            project_type=project.project_type,
            peer_docs=peer_docs,
            resolve_documents=documents,
        )
    return ValidateZoneCData(
        valid=res.valid,
        a_snapshot_ref=documents.snapshot if res.valid else None,
        document_versions=documents.versions if res.valid else {},
        layer=res.layer,
        template_version=res.template_version,
        issues=[
            ValidationIssueModel(path=i.path, code=i.code, message=i.message) for i in res.issues
        ],
        normalized_yaml=res.normalized_yaml,
        structured_doc=res.structured_doc,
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
    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        project_type = project.project_type

        if payload.baseline_files is not None:
            baseline_map = {
                validate_zone_c_path(entry.file_path): BaselineFileRecord(
                    file_path=validate_zone_c_path(entry.file_path),
                    yaml_content=entry.yaml_content,
                    commit_sha=entry.commit_sha,
                    structured_doc=parse_doc_safely(entry.yaml_content),
                )
                for entry in payload.baseline_files
            }
            # A caller-supplied historical tree is not proof of project membership.
            if any(
                item.file_path.strip().startswith("scenarios/")
                for item in [*payload.files, *payload.baseline_files]
            ):
                actual = {
                    row.file_path: (row.commit_sha, row.yaml_content)
                    for row in session.scalars(
                        select(ZoneCFile).where(ZoneCFile.project_id == project_id)
                    )
                }
                supplied = {p: (f.commit_sha, f.yaml_content) for p, f in baseline_map.items()}
                if supplied != actual or len(supplied) != len(payload.baseline_files):
                    return ValidateZoneCBatchData(
                        valid=False,
                        issues=[
                            BatchIssueModel(
                                file_path="",
                                path="baseline_files",
                                code="SEMANTIC_BASE_COMMIT_CONFLICT",
                                message="无法核对本项目的场景校验基准",
                            )
                        ],
                    )
            base_c_commit: str | None = (
                hashlib.sha256(
                    json.dumps(
                        sorted((k, v.commit_sha or "") for k, v in baseline_map.items()),
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()[:16]
                if baseline_map
                else "empty_tree"
            )
        else:
            file_rows = session.scalars(
                select(ZoneCFile).where(ZoneCFile.project_id == project_id)
            ).all()
            baseline_map = {
                row.file_path: BaselineFileRecord(
                    file_path=row.file_path,
                    yaml_content=row.yaml_content,
                    commit_sha=row.commit_sha,
                    structured_doc=parse_doc_safely(row.yaml_content),
                )
                for row in file_rows
            }
            latest_commit = session.scalar(
                select(ZoneCCommit)
                .where(ZoneCCommit.project_id == project_id)
                .order_by(ZoneCCommit.created_at.desc(), ZoneCCommit.commit_id.desc())
            )
            if project.git_head:
                base_c_commit = project.git_head
            elif latest_commit is not None:
                base_c_commit = latest_commit.commit_sha
            elif baseline_map:
                base_c_commit = hashlib.sha256(
                    json.dumps(
                        sorted((k, v.commit_sha or "") for k, v in baseline_map.items()),
                        separators=(",", ":"),
                    ).encode("utf-8")
                ).hexdigest()[:16]
            else:
                base_c_commit = "empty_tree"

        documents = _ScenarioDocuments(session, project_id, payload.a_snapshot_ref)
        res = validate_zone_c_batch_overlay(
            resolve_documents=documents,
            baseline_files=baseline_map,
            project_type=project_type,
            changes=[
                BatchFileChangeInput(
                    file_path=item.file_path,
                    operation=item.operation,
                    yaml_content=item.yaml_content,
                    structured_doc=item.structured_doc,
                )
                for item in payload.files
            ],
        )
    return ValidateZoneCBatchData(
        valid=res.valid,
        a_snapshot_ref=documents.snapshot if res.valid else None,
        document_versions=documents.versions if res.valid else {},
        manifest_version=res.manifest_version,
        manifest_sha256=res.manifest_sha256,
        base_c_commit=base_c_commit,
        base_commits=res.base_commits,
        issues=[BatchIssueModel(**i.to_dict()) for i in res.issues],
        impact_summary=res.impact_summary,
        files_summary=[
            BatchFileSummaryModel(
                file_path=f.file_path,
                operation=f.operation,
                layer=f.layer,
                template_version=f.template_version,
                base_commit=f.base_commit,
                content_sha256=f.content_sha256,
                diff_text=f.diff_text,
            )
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

    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        all_files = session.scalars(
            select(ZoneCFile)
            .where(ZoneCFile.project_id == project_id)
            .order_by(ZoneCFile.file_path.asc())
        ).all()
        latest_commit = session.scalar(
            select(ZoneCCommit)
            .where(ZoneCCommit.project_id == project_id)
            .order_by(ZoneCCommit.created_at.desc())
        )
        draft_rows = session.scalars(
            select(ZoneCDraft)
            .where(ZoneCDraft.project_id == project_id)
            .order_by(ZoneCDraft.updated_at.desc())
        ).all()
        peer_docs = _load_peer_docs(session, project_id)

        filtered = list(all_files)
        if folder:
            prefix = folder.strip().strip("/") + "/"
            filtered = [f for f in filtered if f.file_path.startswith(prefix)]
        if commit_sha:
            filtered = [f for f in filtered if f.commit_sha == commit_sha]

        total = len(filtered)
        total_pages = max(1, ceil(total / page_size)) if total > 0 else 1
        start = (page - 1) * page_size
        page_rows = filtered[start : start + page_size]

        selected_detail: ZoneCFileDetail | None = None
        if path:
            target = next((f for f in all_files if f.file_path == path), None)
            if target is None:
                raise AppError(
                    status_code=404,
                    code="SEMANTIC_FILE_NOT_FOUND",
                    message=f"Zone C file '{path}' not found",
                )
            val = validate_zone_c_document(
                file_path=target.file_path,
                yaml_content=target.yaml_content,
                project_type=project.project_type,
                peer_docs=peer_docs,
            )
            selected_detail = ZoneCFileDetail(
                file_id=target.file_id,
                project_id=target.project_id,
                file_path=target.file_path,
                layer=target.layer,
                template_version=int(target.template_version),
                yaml_content=target.yaml_content,
                structured_doc=val.structured_doc or {},
                content_sha256=target.content_sha256,
                commit_sha=target.commit_sha,
                validation=ValidateZoneCData(
                    valid=val.valid,
                    layer=val.layer,
                    template_version=val.template_version,
                    issues=[
                        ValidationIssueModel(path=i.path, code=i.code, message=i.message)
                        for i in val.issues
                    ],
                    normalized_yaml=val.normalized_yaml,
                    structured_doc=val.structured_doc,
                ),
                updated_at_utc=_format_utc(target.updated_at),
            )

        return ZoneCFilesData(
            project_id=project_id,
            project_type=project.project_type,
            current_head=project.git_head or (latest_commit.commit_sha if latest_commit else None),
            folders=_build_folder_tree(list(all_files)),
            items=PaginatedData(
                items=[
                    ZoneCFileSummary(
                        file_id=r.file_id,
                        project_id=r.project_id,
                        file_path=r.file_path,
                        layer=r.layer,
                        template_version=int(r.template_version),
                        content_sha256=r.content_sha256,
                        commit_sha=r.commit_sha,
                        updated_at_utc=_format_utc(r.updated_at),
                    )
                    for r in page_rows
                ],
                total=total,
                page=page,
                page_size=page_size,
                total_pages=total_pages,
            ),
            selected_file=selected_detail,
            drafts=[_draft_to_summary(d) for d in draft_rows],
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
    entity_ref: str | None = None,
    page: int = 1,
    page_size: int = 10,
) -> ZoneCEntitiesData:
    """List Zone C entities and optionally inspect a single entity by stable `entity_ref`."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    from semantica_agent.modules.warehouse.usecases import _resolve_target_succeeded_batch

    from .dependencies import impact_refs
    from .ledger import analyze
    from .validator import load_strict_yaml

    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        all_entities = session.scalars(
            select(ZoneCEntity)
            .where(ZoneCEntity.project_id == project_id)
            .order_by(ZoneCEntity.entity_ref.asc())
        ).all()
        all_files = session.scalars(
            select(ZoneCFile).where(ZoneCFile.project_id == project_id)
        ).all()
        file_by_path = {f.file_path: f for f in all_files}
        ent_by_ref = {e.entity_ref: e for e in all_entities}

        if project.project_type == "warehouse":
            ds_views, binding_views, join_views, _ = _extract_mapping_artifacts(list(all_files))
            mapping_summary: ZoneCMappingSummary | None = ZoneCMappingSummary(
                datasets=ds_views,
                bindings=binding_views,
                joins=join_views,
            )
        else:
            binding_views = []
            mapping_summary = None

        batch = (
            _resolve_target_succeeded_batch(session, project_id, None)
            if project.project_type == "warehouse"
            else None
        )
        batch_id = batch.batch_id if batch else None
        graph = analyze(
            session,
            project,
            {
                p: load_strict_yaml(f.yaml_content)
                for p, f in file_by_path.items()
                if f.layer != "mapping" or project.project_type == "warehouse"
            },
            batch_id,
            include_yaml=False,
        )

        def status(row: ZoneCEntity) -> str:
            asset = graph.get(row.entity_ref)
            if asset and "deprecated" in asset.payload:
                return "deprecated"
            if project.project_type == "warehouse" and asset and asset.status != "valid":
                return asset.status
            return row.binding_status

        filtered = list(all_entities)
        if project.project_type == "knowledge_only":
            filtered = [e for e in filtered if e.layer in {"ontology", "semantic"}]
        if entity_kind:
            filtered = [e for e in filtered if e.entity_kind == entity_kind]
        if origin:
            filtered = [e for e in filtered if e.origin == origin]
        if binding_status:
            filtered = [e for e in filtered if status(e) == binding_status]
        if search:
            q = search.strip().lower()
            filtered = [
                e
                for e in filtered
                if q in e.entity_ref.lower()
                or q in e.display_name.lower()
                or q in e.description.lower()
                or q in e.file_path.lower()
            ]

        total = len(filtered)
        total_pages = max(1, ceil(total / page_size)) if total > 0 else 1
        start = (page - 1) * page_size
        page_rows = filtered[start : start + page_size]

        selected_detail: ZoneCEntityDetail | None = None
        if entity_ref:
            ent = ent_by_ref.get(entity_ref)
            if ent is None or (project.project_type == "knowledge_only" and ent.layer == "mapping"):
                raise AppError(
                    status_code=404,
                    code="SEMANTIC_ENTITY_NOT_FOUND",
                    message=f"Entity '{entity_ref}' not found in project '{project_id}'",
                )
            payload = json.loads(ent.payload_json)
            src_file = file_by_path.get(ent.file_path)
            ent_yaml = render_canonical_yaml(payload)
            override_source = override_diff = None
            if "overrides" in payload:
                docs = {p: load_strict_yaml(f.yaml_content) for p, f in file_by_path.items()}
                for path, _, _, base in entries(docs):
                    if base["ref"] == entity_ref and "overrides" not in base:
                        override_source = path
                        override_diff = "".join(
                            difflib.unified_diff(
                                render_canonical_yaml(base).splitlines(keepends=True),
                                ent_yaml.splitlines(keepends=True),
                                fromfile=path,
                                tofile=ent.file_path,
                            )
                        )
                        break

            ent_bindings: list[ZoneCBindingView] = []
            if project.project_type == "warehouse" and ent.entity_kind == "concept":
                ent_bindings = [b for b in binding_views if b.concept_ref == ent.entity_ref]

            def links(refs: list[str]) -> list[ZoneCDependencyLink]:
                result = []
                for ref in refs:
                    row = ent_by_ref.get(ref)
                    if row and ref in graph:
                        body = graph[ref].payload
                        result.append(
                            ZoneCDependencyLink(
                                entity_ref=ref,
                                entity_kind=row.entity_kind,
                                display_name=row.display_name,
                                scope=body.get("scope"),
                                dataset=body.get("dataset"),
                                file_path=row.file_path,
                                binding_status=status(row),
                            )
                        )
                return result

            asset = graph.get(ent.entity_ref)
            dep_links = links(payload.get("depends_on_metrics", []))
            reverse_refs = links(asset.reverse_refs) if asset else []
            selected_detail = ZoneCEntityDetail(
                entity_ref=ent.entity_ref,
                entity_kind=ent.entity_kind,
                sub_type=ent.sub_type,
                display_name=ent.display_name,
                description=ent.description,
                file_path=ent.file_path,
                layer=ent.layer,
                origin=ent.origin,
                binding_status=status(ent),
                tree_commit_sha=project.git_head or "empty_tree",
                batch_id=batch_id,
                sources=asset.sources if asset else [],
                impact_refs=impact_refs(graph, ent.entity_ref),
                sql_eligible=bool(
                    asset and asset.sql_eligible and batch and project.status == "active"
                ),
                physical_issues=asset.issues
                if asset and project.project_type == "warehouse"
                else [],
                structured_payload=payload,
                yaml_content=ent_yaml,
                source_file_yaml=src_file.yaml_content if src_file else ent_yaml,
                definition_sha256=definition_digest(payload),
                override_source=override_source,
                override_diff=override_diff,
                bindings=ent_bindings,
                dependency_links=dep_links,
                reverse_references=reverse_refs,
                commit_sha=ent.commit_sha,
            )

        return ZoneCEntitiesData(
            project_id=project_id,
            project_type=project.project_type,
            items=PaginatedData(
                items=[
                    ZoneCEntitySummary(
                        entity_id=e.entity_id,
                        project_id=e.project_id,
                        entity_ref=e.entity_ref,
                        entity_kind=e.entity_kind,
                        sub_type=e.sub_type,
                        display_name=e.display_name,
                        description=e.description,
                        file_path=e.file_path,
                        layer=e.layer,
                        origin=e.origin,
                        binding_status=status(e),
                        commit_sha=e.commit_sha,
                        updated_at_utc=_format_utc(e.updated_at),
                    )
                    for e in page_rows
                ],
                total=total,
                page=page,
                page_size=page_size,
                total_pages=total_pages,
            ),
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
    if validate_zone_c_path(payload.file_path).startswith("scenarios/") or payload.scenario_ref:
        from .scenario_drafts import save_scenario

        return save_scenario(engine, project_id, payload, actor, request_id, _utc_now(now))
    norm_path = require_writable_zone_c_path(payload.file_path)
    ts = _utc_now(now)

    with create_session_factory(engine)() as session:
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
            raise AppError(
                status_code=409,
                code="SEMANTIC_BASE_COMMIT_CONFLICT",
                message=(
                    f"Base commit '{payload.base_commit}' is stale; "
                    f"current commit is '{existing_file.commit_sha}'"
                ),
                data={
                    "current_commit": existing_file.commit_sha,
                    "current_yaml": existing_file.yaml_content,
                },
            )

        peer_docs = _load_peer_docs(session, project_id)
        val = validate_zone_c_document(
            file_path=norm_path,
            yaml_content=payload.yaml_content,
            structured_doc=payload.structured_doc,
            project_type=project.project_type,
            peer_docs=peer_docs,
        )
        if (
            not val.valid
            or val.normalized_yaml is None
            or val.layer is None
            or val.template_version is None
        ):
            first_issue = val.issues[0] if val.issues else None
            raise AppError(
                status_code=422,
                code=first_issue.code if first_issue else "SEMANTIC_SCHEMA_VIOLATION",
                message=first_issue.message if first_issue else "Validation failed",
                data={"issues": [i.to_dict() for i in val.issues]},
            )

        canonical_yaml = val.normalized_yaml
        if payload.mapping_batch_id:
            from .ledger import validate_ledger_draft
            from .validator import load_strict_yaml

            validate_ledger_draft(
                session,
                project,
                payload.mapping_batch_id,
                norm_path,
                load_strict_yaml(canonical_yaml),
            )
        content_sha = hashlib.sha256(canonical_yaml.encode("utf-8")).hexdigest()
        old_yaml = existing_file.yaml_content if existing_file else ""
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
            batch_manifest_sha256=None,
            review_items_json="[]",
            stripped_states_json="[]",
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
        _record_audit(
            session,
            action="zone_c_draft_created",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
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
    return ZoneCCommitRunDetail(
        commit_run_id=run.commit_run_id,
        project_id=run.project_id,
        proposal_id=run.proposal_id,
        revision=int(run.revision),
        status=run.status,
        commit_sha=run.commit_sha,
        parent_commit_sha=run.parent_commit_sha,
        base_c_commit=run.base_c_commit,
        manifest_version=run.manifest_version or MANIFEST_ALGORITHM_VERSION,
        manifest_sha256=run.manifest_sha256,
        evidence_sha256=run.evidence_sha256 or "",
        file_paths=[str(p) for p in raw_paths] if isinstance(raw_paths, list) else [],
        commit_message=run.commit_message,
        commit_job_id=run.commit_job_id,
        build_job_id=run.build_job_id,
        recovered_from_git=bool(run.recovered_from_git),
        idempotent_replay=idempotent_replay,
        error_code=run.error_code,
        error_message=run.error_message,
        conflict_details=conflict_raw if isinstance(conflict_raw, dict) else None,
        committed_by_user_id=run.committed_by_user_id,
        committed_by_username=run.committed_by_username,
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


def _persist_committed_file(
    session,  # type: ignore[no-untyped-def]
    *,
    project: Project | None = None,
    project_id: str,
    project_type: str,
    file_path: str,
    layer: str,
    template_version: int,
    canonical_yaml: str,
    content_sha256: str,
    proposal_id: str,
    revision: int,
    commit_message: str,
    actor_user_id: str,
    ts: datetime,
    commit_sha: str | None = None,
    parent_commit_sha: str | None = None,
    manifest_sha256: str | None = None,
    reindex: bool = True,
    remove: bool = False,
) -> ZoneCCommit:
    resolved_sha = (
        commit_sha
        or hashlib.sha256(
            f"{project_id}:{file_path}:{content_sha256}:{proposal_id}:{revision}:{ts.isoformat()}".encode()
        ).hexdigest()[:16]
    )

    existing = session.scalar(
        select(ZoneCFile).where(
            ZoneCFile.project_id == project_id,
            ZoneCFile.file_path == file_path,
        )
    )
    if remove:
        if existing is None:
            raise AppError(status_code=409, code="BASE_COMMIT_STALE", message="待删除的文件已变化")
        session.delete(existing)
    elif existing is None:
        session.add(
            ZoneCFile(
                file_id=f"zcf_{uuid4().hex[:14]}",
                project_id=project_id,
                file_path=file_path,
                layer=layer,
                template_version=template_version,
                yaml_content=canonical_yaml,
                content_sha256=content_sha256,
                commit_sha=resolved_sha,
                updated_by=actor_user_id,
                created_at=ts,
                updated_at=ts,
            )
        )
    else:
        existing.layer = layer
        existing.template_version = template_version
        existing.yaml_content = canonical_yaml
        existing.content_sha256 = content_sha256
        existing.commit_sha = resolved_sha
        existing.updated_by = actor_user_id
        existing.updated_at = ts
    session.flush()

    commit_row = ZoneCCommit(
        commit_id=f"zcc_{uuid4().hex[:14]}",
        project_id=project_id,
        commit_sha=resolved_sha,
        parent_commit_sha=parent_commit_sha,
        manifest_sha256=manifest_sha256,
        proposal_id=proposal_id,
        revision=revision,
        file_path=file_path,
        content_sha256=content_sha256,
        commit_message=commit_message,
        committed_by=actor_user_id,
        created_at=ts,
    )
    session.add(commit_row)
    if project is not None:
        project.git_head = resolved_sha
        project.updated_at = ts
    if reindex:
        _reindex_project_entities(session, project_id=project_id, project_type=project_type, ts=ts)
    return commit_row


def _ensure_s07_build_job(
    session,  # type: ignore[no-untyped-def]
    *,
    project_id: str,
    commit_sha: str,
    proposal_id: str,
    revision: int,
    manifest_sha256: str,
    evidence_sha256: str,
    actor_user_id: str,
    ts: datetime,
) -> BackgroundJob:
    dedupe_key = f"s07_build:{project_id}:{commit_sha}"
    existing = session.scalar(
        select(BackgroundJob).where(
            BackgroundJob.project_id == project_id,
            BackgroundJob.kind == "s07_build",
            BackgroundJob.dedupe_key == dedupe_key,
        )
    )
    if existing is not None:
        return existing

    job = BackgroundJob(
        job_id=f"job_{uuid4().hex[:12]}",
        project_id=project_id,
        kind="s07_build",
        dedupe_key=dedupe_key,
        state="pending_dispatch",
        attempt=0,
        max_attempts=3,
        idempotent=True,
        lease_token=None,
        lease_until=None,
        user_id=actor_user_id,
        input_version=MANIFEST_ALGORITHM_VERSION,
        payload_json=json.dumps(
            {
                "project_id": project_id,
                "commit_sha": commit_sha,
                "proposal_id": proposal_id,
                "revision": revision,
                "manifest_sha256": manifest_sha256,
                "evidence_sha256": evidence_sha256,
            },
            sort_keys=True,
            separators=(",", ":"),
        ),
        result_json=None,
        error_code=None,
        error_message=None,
        dispatched_at=None,
        created_at=ts,
        updated_at=ts,
    )
    session.add(job)
    return job


def _complete_commit_jobs(
    session,  # type: ignore[no-untyped-def]
    *,
    project_id: str,
    proposal_id: str,
    revision: int,
    commit_sha: str,
    build_job_id: str,
    ts: datetime,
) -> None:
    dedupe_key = f"zone_c_commit:{proposal_id}:rev{revision}"
    jobs = list(
        session.scalars(
            select(BackgroundJob).where(
                BackgroundJob.project_id == project_id,
                BackgroundJob.kind == "zone_c_commit",
                BackgroundJob.dedupe_key == dedupe_key,
                BackgroundJob.state.in_(
                    ("pending_dispatch", "queued", "running", "needs_reconcile")
                ),
            )
        ).all()
    )
    for job in jobs:
        job.state = "succeeded"
        job.lease_token = None
        job.lease_until = None
        job.result_json = json.dumps(
            {"commit_sha": commit_sha, "build_job_id": build_job_id},
            separators=(",", ":"),
        )
        job.error_code = None
        job.error_message = None
        job.updated_at = ts


def _fail_commit_jobs(
    session,  # type: ignore[no-untyped-def]
    *,
    project_id: str,
    proposal_id: str,
    revision: int,
    error_code: str,
    error_message: str,
    ts: datetime,
) -> None:
    dedupe_key = f"zone_c_commit:{proposal_id}:rev{revision}"
    jobs = list(
        session.scalars(
            select(BackgroundJob).where(
                BackgroundJob.project_id == project_id,
                BackgroundJob.kind == "zone_c_commit",
                BackgroundJob.dedupe_key == dedupe_key,
                BackgroundJob.state.in_(
                    ("pending_dispatch", "queued", "running", "needs_reconcile")
                ),
            )
        ).all()
    )
    for job in jobs:
        job.state = "failed"
        job.lease_token = None
        job.lease_until = None
        job.error_code = error_code
        job.error_message = error_message
        job.updated_at = ts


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


def _apply_committed_revision_to_db(
    session,  # type: ignore[no-untyped-def]
    *,
    project: Project,
    proposal: Any,
    rev: Any,
    files: list[dict[str, Any]],
    commit_sha: str,
    parent_commit_sha: str | None,
    commit_message: str,
    actor: SessionData,
    request_id: str,
    ts: datetime,
    recovered_from_git: bool,
) -> ZoneCCommitRun:
    for item in files:
        _persist_committed_file(
            session,
            project=project,
            project_id=project.project_id,
            project_type=project.project_type,
            file_path=str(item["file_path"]),
            layer=str(item["layer"]),
            template_version=int(item["template_version"]),
            canonical_yaml=str(item["yaml_content"]),
            content_sha256=str(item["content_sha256"]),
            proposal_id=proposal.proposal_id,
            revision=int(rev.revision),
            commit_message=commit_message,
            actor_user_id=actor.user.user_id,
            ts=ts,
            commit_sha=commit_sha,
            parent_commit_sha=parent_commit_sha,
            manifest_sha256=rev.manifest_sha256,
            reindex=False,
            remove=item.get("operation") == "delete",
        )
    _reindex_project_entities(
        session, project_id=project.project_id, project_type=project.project_type, ts=ts
    )

    build_job = _ensure_s07_build_job(
        session,
        project_id=project.project_id,
        commit_sha=commit_sha,
        proposal_id=proposal.proposal_id,
        revision=int(rev.revision),
        manifest_sha256=rev.manifest_sha256,
        evidence_sha256=rev.evidence_sha256 or "",
        actor_user_id=actor.user.user_id,
        ts=ts,
    )
    _complete_commit_jobs(
        session,
        project_id=project.project_id,
        proposal_id=proposal.proposal_id,
        revision=int(rev.revision),
        commit_sha=commit_sha,
        build_job_id=build_job.job_id,
        ts=ts,
    )

    commit_run = session.scalar(
        select(ZoneCCommitRun).where(
            ZoneCCommitRun.project_id == project.project_id,
            ZoneCCommitRun.proposal_id == proposal.proposal_id,
            ZoneCCommitRun.revision == int(rev.revision),
        )
    )
    file_paths_json = json.dumps([str(item["file_path"]) for item in files], ensure_ascii=False)
    if commit_run is None:
        commit_run = ZoneCCommitRun(
            commit_run_id=f"zcr_{uuid4().hex[:12]}",
            project_id=project.project_id,
            proposal_id=proposal.proposal_id,
            revision=int(rev.revision),
            status="committed",
            commit_sha=commit_sha,
            parent_commit_sha=parent_commit_sha,
            base_c_commit=rev.base_c_commit,
            manifest_version=rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
            manifest_sha256=rev.manifest_sha256,
            evidence_sha256=rev.evidence_sha256 or "",
            file_paths_json=file_paths_json,
            commit_message=commit_message,
            commit_job_id=proposal.commit_job_id,
            build_job_id=build_job.job_id,
            recovered_from_git=recovered_from_git,
            error_code=None,
            error_message=None,
            conflict_details_json=None,
            committed_by_user_id=actor.user.user_id,
            committed_by_username=actor.user.username,
            created_at=ts,
            updated_at=ts,
            committed_at=ts,
        )
        session.add(commit_run)
    else:
        commit_run.status = "committed"
        commit_run.commit_sha = commit_sha
        commit_run.parent_commit_sha = parent_commit_sha
        commit_run.file_paths_json = file_paths_json
        commit_run.commit_message = commit_message
        commit_run.build_job_id = build_job.job_id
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
    proposal.build_job_id = build_job.job_id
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

    _record_audit(
        session,
        action="zone_c_revision_reconciled" if recovered_from_git else "zone_c_revision_committed",
        outcome="success",
        request_id=request_id,
        now=ts,
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=actor.session_id,
        reason_code=commit_run.commit_run_id,
    )
    return commit_run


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

    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        peer_docs = _load_peer_docs(session, project_id)
        val = validate_zone_c_document(
            file_path=norm_path,
            yaml_content=payload.yaml_content,
            project_type=project.project_type,
            peer_docs=peer_docs,
        )
        if (
            not val.valid
            or val.normalized_yaml is None
            or val.layer is None
            or val.template_version is None
        ):
            first_issue = val.issues[0] if val.issues else None
            raise AppError(
                status_code=422,
                code=first_issue.code if first_issue else "SEMANTIC_SCHEMA_VIOLATION",
                message=first_issue.message if first_issue else "Validation failed",
                data={"issues": [i.to_dict() for i in val.issues]},
            )

        canonical_yaml = val.normalized_yaml
        content_sha = hashlib.sha256(canonical_yaml.encode("utf-8")).hexdigest()

        # Server-side S11 approval gate (never trusts client-supplied approval claims)
        if not payload.proposal_id or payload.revision is None:
            raise AppError(
                status_code=409,
                code="SEMANTIC_APPROVAL_REQUIRED",
                message=(
                    "Unapproved edits cannot be committed; "
                    "save a draft and obtain human review first"
                ),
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
    with create_session_factory(engine)() as session:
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
        return ZoneCCommitData(
            commit_id=commit_row.commit_id,
            project_id=commit_row.project_id,
            commit_sha=commit_row.commit_sha,
            proposal_id=commit_row.proposal_id,
            revision=int(commit_row.revision),
            file_path=commit_row.file_path,
            content_sha256=commit_row.content_sha256,
            commit_message=commit_row.commit_message,
            created_at_utc=_format_utc(commit_row.created_at),
        )


def lock_revision_actor(session, project_id, actor, permission):
    """Serialize review, resubmission and Git commit before reading proposal state."""
    from semantica_agent.modules.iam.usecases import resolve_job_actor
    from semantica_agent.modules.warehouse.publication import lock_project

    lock_project(session, project_id)
    fresh = resolve_job_actor(session, user_id=actor.user.user_id, job_id=actor.session_id)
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
    single_file: tuple[str, str] | None = None,
    zone_c_git_root: Path | None = None,
    after_git_commit_hook: Callable[[str], None] | None = None,
    now: datetime | None = None,
) -> ZoneCCommitRunDetail:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    ts = _utc_now(now)

    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        git_adapter = _resolve_git_adapter(engine, project, zone_c_git_root=zone_c_git_root)

    with git_adapter.project_lock():
        with create_session_factory(engine)() as session:
            actor = lock_revision_actor(session, project_id, actor, "knowledge:assets")
            project = _require_zone_c_project(session, project_id, require_writable=True)
            from semantica_agent.modules.distillation.models import (
                DistillationDecision,
                DistillationProposal,
                DistillationRevision,
            )
            from semantica_agent.modules.distillation.usecases import (
                _compute_blocking_counts,
                _load_baseline_file_records,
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
                raise AppError(
                    status_code=409,
                    code="SEMANTIC_APPROVAL_REQUIRED",
                    message="Approved proposal revision not found for this project",
                )
            rev = session.scalar(
                select(DistillationRevision).where(
                    DistillationRevision.proposal_id == proposal_id,
                    DistillationRevision.revision == revision,
                )
            )
            if rev is None:
                raise AppError(
                    status_code=409,
                    code="SEMANTIC_APPROVAL_REQUIRED",
                    message=f"Revision {revision} not found on proposal '{proposal_id}'",
                )

            raw_files, recorded_base_commits = reviewed_files(rev)
            if single_file is not None:
                if len(raw_files) > 1:
                    raise AppError(
                        status_code=409,
                        code="MULTIFILE_REVISION_REQUIRES_ATOMIC_COMMIT",
                        message="Single-file PUT cannot commit a multi-file revision",
                    )
                if (
                    len(raw_files) != 1
                    or (raw_files[0]["file_path"], raw_files[0]["content_sha256"]) != single_file
                ):
                    raise AppError(
                        status_code=409,
                        code="SEMANTIC_APPROVAL_REQUIRED",
                        message="Path or content does not match the reviewed file",
                    )

            existing_run = session.scalar(
                select(ZoneCCommitRun).where(
                    ZoneCCommitRun.project_id == project_id,
                    ZoneCCommitRun.proposal_id == proposal_id,
                    ZoneCCommitRun.revision == revision,
                )
            )
            if existing_run is not None and existing_run.status == "committed":
                if (
                    expected_manifest_sha256
                    and existing_run.manifest_sha256 != expected_manifest_sha256
                ):
                    raise AppError(
                        status_code=409,
                        code="MANIFEST_HASH_MISMATCH",
                        message=(
                            f"Expected manifest '{expected_manifest_sha256}', "
                            f"committed manifest is '{existing_run.manifest_sha256}'"
                        ),
                    )
                return _commit_run_to_detail(existing_run, idempotent_replay=True)

            if proposal.current_revision != revision:
                raise AppError(
                    status_code=409,
                    code="SEMANTIC_APPROVAL_REQUIRED",
                    message=(
                        f"Proposal '{proposal_id}' is at revision {proposal.current_revision}, "
                        f"cannot commit superseded revision {revision}"
                    ),
                )
            if proposal.status != "approved" or proposal.approved_revision != revision:
                raise AppError(
                    status_code=409,
                    code="SEMANTIC_APPROVAL_REQUIRED",
                    message=(
                        f"Proposal '{proposal_id}' rev {revision} has status '{proposal.status}', "
                        "not 'approved'"
                    ),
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
                raise AppError(
                    status_code=409,
                    code="SEMANTIC_APPROVAL_REQUIRED",
                    message="Missing server-side approval decision record for this revision",
                )

            if (
                approve_decision.manifest_version != rev.manifest_version
                or not rev.base_c_commit
                or not rev.evidence_sha256
            ):
                raise AppError(
                    status_code=409,
                    code="BASELINE_REAPPROVAL_REQUIRED",
                    message=(
                        "Approved revision lacks verifiable baseline or frozen evidence; "
                        "create a new revision and re-review"
                    ),
                )

            if not raw_files:
                raise AppError(
                    status_code=422,
                    code="DISTILL_EMPTY_FILES",
                    message="Approved revision contains zero files",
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
                raise AppError(
                    status_code=409,
                    code="MANIFEST_HASH_MISMATCH",
                    message="Approved manifest digest mismatch; re-approval is required",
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
                raise AppError(
                    status_code=409,
                    code="SEMANTIC_APPROVAL_REQUIRED",
                    message="Unresolved S11 blockers prohibit committing this revision",
                )

            expected_files_map = {str(f["file_path"]): str(f["content_sha256"]) for f in raw_files}
            resolved_msg = (
                commit_message
                or (existing_run.commit_message if existing_run else "")
                or f"Apply approved {proposal_id} rev {revision}"
            )[:240]

            from .batch_validator import matches_review, needs_b_snapshot

            frozen = verify_review_evidence(rev)
            baseline_map = _load_baseline_file_records(session, project_id)
            head_info = git_adapter.inspect_head_commit()
            recovering = head_info is not None and (
                head_info.trailers.get("Semantica-Proposal") == proposal_id
                and head_info.trailers.get("Semantica-Revision") == str(revision)
            )
            # A completed write reconciles against the versions reviewed before withdrawal.
            versions = frozen.get("scenario_document_versions", {})
            if not recovering:
                from semantica_agent.modules.distillation.usecases import check_origin

                check_origin(session, project, proposal, actor)
                versions = _require_fresh_zone_a_evidence(
                    session, project_id, rev, ev_refs, ev_items, conflicts, versions
                )

            def frozen_versions(ids):
                return {key: versions[key] for key in ids if key in versions}

            overlay_res = validate_zone_c_batch_overlay(
                resolve_documents=frozen_versions,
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
                    if not set(head_info.changed_files.keys()).issubset(expected_files_map.keys()):
                        return False
                    for fp, exp_sha in expected_files_map.items():
                        if fp in head_info.changed_files:
                            if head_info.changed_files[fp] != exp_sha:
                                return False
                        else:
                            head_text = git_adapter.get_file_content_at_head(fp)
                            if (
                                head_text is None
                                or hashlib.sha256(head_text.encode("utf-8")).hexdigest() != exp_sha
                            ):
                                return False
                    return True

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
                    if existing_run is None:
                        existing_run = ZoneCCommitRun(
                            commit_run_id=f"zcr_{uuid4().hex[:12]}",
                            project_id=project_id,
                            proposal_id=proposal_id,
                            revision=revision,
                            status="needs_reconcile",
                            commit_sha=head_info.commit_sha,
                            parent_commit_sha=head_info.parent_sha,
                            base_c_commit=rev.base_c_commit,
                            manifest_version=rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
                            manifest_sha256=rev.manifest_sha256,
                            evidence_sha256=rev.evidence_sha256 or "",
                            file_paths_json=json.dumps(sorted(expected_files_map.keys())),
                            commit_message=resolved_msg,
                            error_code="COMMIT_RECONCILE_MISMATCH",
                            error_message=mismatch_msg,
                            created_at=ts,
                            updated_at=ts,
                        )
                        session.add(existing_run)
                    else:
                        existing_run.status = "needs_reconcile"
                        existing_run.commit_sha = head_info.commit_sha
                        existing_run.parent_commit_sha = head_info.parent_sha
                        existing_run.error_code = "COMMIT_RECONCILE_MISMATCH"
                        existing_run.error_message = mismatch_msg
                        existing_run.updated_at = ts
                    proposal.commit_status = "needs_reconcile"
                    proposal.commit_error_code = "COMMIT_RECONCILE_MISMATCH"
                    proposal.commit_error_message = mismatch_msg
                    proposal.updated_at = ts
                    session.commit()
                    raise AppError(
                        status_code=409,
                        code="COMMIT_RECONCILE_MISMATCH",
                        message=mismatch_msg,
                    )

                reconciled_run = _apply_committed_revision_to_db(
                    session,
                    project=project,
                    proposal=proposal,
                    rev=rev,
                    files=raw_files,
                    commit_sha=head_info.commit_sha,
                    parent_commit_sha=head_info.parent_sha,
                    commit_message=head_info.subject or resolved_msg,
                    actor=actor,
                    request_id=request_id,
                    ts=ts,
                    recovered_from_git=True,
                )
                session.commit()
                return _commit_run_to_detail(reconciled_run)

            if reconcile_only:
                raise AppError(
                    status_code=409,
                    code="COMMIT_RECONCILE_NOT_FOUND",
                    message=(
                        f"No matching Git commit found at HEAD for "
                        f"'{proposal_id}' revision {revision}"
                    ),
                )

            # A completed Git write must still reconcile even if A or B1 changed afterwards.
            if needs_b_snapshot(frozen) or any(f.get("layer") == "mapping" for f in raw_files):
                from semantica_agent.modules.warehouse.usecases import (
                    _resolve_target_succeeded_batch,
                )

                batch = _resolve_target_succeeded_batch(session, project_id, None)
                if (batch.batch_id if batch else "b_snap_empty") != rev.b_snapshot_ref:
                    raise AppError(
                        status_code=409,
                        code="MAPPING_VERSION_STALE",
                        message="审批后 B1 快照已变化，请重新核对映射",
                    )

            # 2. Check separate whole-tree HEAD and per-path baselines
            live_git_head = (head_info.commit_sha if head_info else None) or "empty_tree"
            live_db_head = project.git_head or "empty_tree"
            live_file_shas = {
                row.file_path: row.commit_sha
                for row in session.scalars(
                    select(ZoneCFile).where(
                        ZoneCFile.project_id == project_id,
                        ZoneCFile.file_path.in_(list(recorded_base_commits.keys())),
                    )
                ).all()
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

            if live_git_head != live_db_head or drifted_paths or not safe_overlay:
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
                if existing_run is None:
                    existing_run = ZoneCCommitRun(
                        commit_run_id=f"zcr_{uuid4().hex[:12]}",
                        project_id=project_id,
                        proposal_id=proposal_id,
                        revision=revision,
                        status="conflict",
                        base_c_commit=rev.base_c_commit,
                        manifest_version=rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
                        manifest_sha256=rev.manifest_sha256,
                        evidence_sha256=rev.evidence_sha256 or "",
                        file_paths_json=json.dumps(sorted(expected_files_map.keys())),
                        commit_message=resolved_msg,
                        error_code="BASE_COMMIT_STALE",
                        error_message=conflict_msg,
                        conflict_details_json=conflict_json,
                        created_at=ts,
                        updated_at=ts,
                    )
                    session.add(existing_run)
                else:
                    existing_run.status = "conflict"
                    existing_run.error_code = "BASE_COMMIT_STALE"
                    existing_run.error_message = conflict_msg
                    existing_run.conflict_details_json = conflict_json
                    existing_run.updated_at = ts

                proposal.status = "pending_review"
                proposal.approved_revision = None
                proposal.approved_by_user_id = None
                proposal.approved_by_username = None
                proposal.approved_at = None
                proposal.commit_status = "conflict"
                proposal.commit_error_code = "BASE_COMMIT_STALE"
                proposal.commit_error_message = conflict_msg
                proposal.commit_conflict_json = conflict_json
                proposal.updated_at = ts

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

                _fail_commit_jobs(
                    session,
                    project_id=project_id,
                    proposal_id=proposal_id,
                    revision=revision,
                    error_code="BASE_COMMIT_STALE",
                    error_message=conflict_msg,
                    ts=ts,
                )
                _record_audit(
                    session,
                    action="zone_c_commit_conflict",
                    outcome="conflict",
                    request_id=request_id,
                    now=ts,
                    actor_user_id=actor.user.user_id,
                    actor_username=actor.user.username,
                    session_id=actor.session_id,
                    reason_code=f"{project_id}:{proposal_id}:rev{revision}",
                )
                session.commit()
                raise AppError(
                    status_code=409,
                    code="BASE_COMMIT_STALE",
                    message=conflict_msg,
                    data={
                        "commit_run_id": existing_run.commit_run_id,
                        "conflict": conflict_details,
                    },
                )

            from semantica_agent.modules.semantics.join_proofs import require_join_reports

            require_join_reports(session, project, raw_files, rev.b_snapshot_ref)

            new_sha, parent_sha = git_adapter.commit_files_atomically(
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
            commit_run = _apply_committed_revision_to_db(
                session,
                project=project,
                proposal=proposal,
                rev=rev,
                files=prepared_dicts,
                commit_sha=new_sha,
                parent_commit_sha=parent_sha,
                commit_message=resolved_msg,
                actor=actor,
                request_id=request_id,
                ts=ts,
                recovered_from_git=False,
            )
            session.commit()
            return _commit_run_to_detail(commit_run)


def commit_approved_revision(
    engine: Engine,
    project_id: str,
    payload: CommitApprovedRevisionInput,
    *,
    actor: SessionData,
    request_id: str,
    zone_c_git_root: Path | None = None,
    after_git_commit_hook: Callable[[str], None] | None = None,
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
) -> ZoneCCommitRunsData:
    """List Zone C commit runs and current Git HEAD for a project."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        stmt = (
            select(ZoneCCommitRun)
            .where(ZoneCCommitRun.project_id == project_id)
            .order_by(ZoneCCommitRun.created_at.desc(), ZoneCCommitRun.commit_run_id.desc())
        )
        if proposal_id:
            stmt = stmt.where(ZoneCCommitRun.proposal_id == proposal_id.strip())
        runs = list(session.scalars(stmt).all())
        return ZoneCCommitRunsData(
            project_id=project_id,
            current_head=project.git_head,
            items=[_commit_run_to_detail(r) for r in runs],
        )


def import_zone_c_legacy(
    engine: Engine,
    project_id: str,
    payload: ImportLegacyInput,
    *,
    actor: SessionData,
    request_id: str,
    now: datetime | None = None,
) -> ImportLegacyData:
    """Import legacy dual templates into idempotent diff-only pending-review drafts."""
    require_permission(actor, "knowledge:assets", project_id=project_id)
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        existing_rows = session.scalars(
            select(ZoneCFile).where(ZoneCFile.project_id == project_id)
        ).all()
        existing_map = {r.file_path: r.yaml_content for r in existing_rows}

        plan = build_legacy_import_plan(
            domain=payload.domain,
            project_type=project.project_type,
            legacy_concepts_yaml=payload.legacy_concepts_yaml,
            legacy_metrics_yaml=payload.legacy_metrics_yaml,
            existing_files=existing_map,
        )

        created: list[ZoneCDraftSummary] = []
        skipped_dup: list[str] = []
        review_json = json.dumps(
            [
                {"target_ref": r.target_ref, "category": r.category, "reason": r.reason}
                for r in plan.review_items
            ],
            ensure_ascii=False,
        )
        stripped_json = json.dumps(plan.stripped_legacy_states, ensure_ascii=False)
        batch_prop_id = f"prop_mig_{uuid4().hex[:8]}"

        for cand in plan.drafts:
            existing_draft = session.scalar(
                select(ZoneCDraft).where(
                    ZoneCDraft.project_id == project_id,
                    ZoneCDraft.file_path == cand.file_path,
                    ZoneCDraft.content_sha256 == cand.content_sha256,
                    ZoneCDraft.status == "pending_review",
                )
            )
            if existing_draft is not None:
                skipped_dup.append(cand.file_path)
                continue

            base_file = next((r for r in existing_rows if r.file_path == cand.file_path), None)
            draft = ZoneCDraft(
                draft_id=f"drf_{uuid4().hex[:14]}",
                proposal_id=f"{batch_prop_id}_{len(created) + 1}",
                revision=1,
                project_id=project_id,
                file_path=cand.file_path,
                operation=cand.operation,
                layer=cand.layer,
                template_version=cand.template_version,
                base_commit=base_file.commit_sha if base_file else None,
                yaml_content=cand.yaml_content,
                content_sha256=cand.content_sha256,
                diff_text=cand.diff_text,
                status="pending_review",
                source="legacy_migration",
                batch_manifest_sha256=plan.batch_manifest_sha256,
                review_items_json=review_json,
                stripped_states_json=stripped_json,
                commit_message=None,
                created_by=actor.user.user_id,
                created_at=ts,
                updated_at=ts,
            )
            session.add(draft)
            session.flush()
            created.append(_draft_to_summary(draft))

        _record_audit(
            session,
            action="zone_c_legacy_imported",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{project_id}:{len(created)}_drafts",
        )
        session.commit()

        return ImportLegacyData(
            project_id=project_id,
            project_type=project.project_type,
            created_drafts=created,
            skipped_unchanged_paths=plan.unchanged_paths,
            skipped_duplicate_paths=skipped_dup,
            review_items=[
                ZoneCReviewItemModel(target_ref=r.target_ref, category=r.category, reason=r.reason)
                for r in plan.review_items
            ],
            stripped_legacy_states=plan.stripped_legacy_states,
            batch_manifest_sha256=plan.batch_manifest_sha256,
        )


def commit_zone_c_file_baseline(
    engine: Engine,
    project_id: str,
    *,
    file_path: str,
    yaml_content: str,
    actor_user_id: str,
    commit_message: str = "seed validated baseline",
    zone_c_git_root: Path | None = None,
    now: datetime | None = None,
) -> ZoneCCommitData:
    """Internal helper for seeding validated Zone C baselines in tests & real local Git repos."""
    norm_path = validate_zone_c_path(file_path)
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        peer_docs = _load_peer_docs(session, project_id)
        val = validate_zone_c_document(
            file_path=norm_path,
            yaml_content=yaml_content,
            project_type=project.project_type,
            peer_docs=peer_docs,
            resolve_documents=_ScenarioDocuments(session, project_id, None),
        )
        if (
            not val.valid
            or val.normalized_yaml is None
            or val.layer is None
            or val.template_version is None
        ):
            first_issue = val.issues[0] if val.issues else None
            raise AppError(
                status_code=422,
                code=first_issue.code if first_issue else "SEMANTIC_SCHEMA_VIOLATION",
                message=first_issue.message if first_issue else "Baseline validation failed",
                data={"issues": [i.to_dict() for i in val.issues]},
            )
        content_sha = hashlib.sha256(val.normalized_yaml.encode("utf-8")).hexdigest()
        prop_id = f"seed_{uuid4().hex[:10]}"
        git_adapter = _resolve_git_adapter(engine, project, zone_c_git_root=zone_c_git_root)
        with git_adapter.project_lock():
            new_sha, parent_sha = git_adapter.commit_files_atomically(
                files=[(norm_path, val.normalized_yaml)],
                commit_message=commit_message,
                trailers=_build_git_trailers(
                    project_id=project_id,
                    proposal_id=prop_id,
                    revision=1,
                    manifest_sha256=compute_manifest_sha256_v1(
                        [
                            {
                                "file_path": norm_path,
                                "operation": "create",
                                "content_sha256": content_sha,
                                "base_commit": None,
                            }
                        ]
                    ),
                    evidence_sha256="",
                ),
            )
            commit_row = _persist_committed_file(
                session,
                project=project,
                project_id=project_id,
                project_type=project.project_type,
                file_path=norm_path,
                layer=val.layer,
                template_version=val.template_version,
                canonical_yaml=val.normalized_yaml,
                content_sha256=content_sha,
                proposal_id=prop_id,
                revision=1,
                commit_message=commit_message,
                actor_user_id=actor_user_id,
                ts=ts,
                commit_sha=new_sha,
                parent_commit_sha=parent_sha,
            )
            session.commit()
        return ZoneCCommitData(
            commit_id=commit_row.commit_id,
            project_id=commit_row.project_id,
            commit_sha=commit_row.commit_sha,
            proposal_id=commit_row.proposal_id,
            revision=int(commit_row.revision),
            file_path=commit_row.file_path,
            content_sha256=commit_row.content_sha256,
            commit_message=commit_row.commit_message,
            created_at_utc=_format_utc(commit_row.created_at),
        )
