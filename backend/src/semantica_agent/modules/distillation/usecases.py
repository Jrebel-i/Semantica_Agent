"""Use cases for S11 human review queue, frozen revision evidence, and cross-file validation."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.delivery import RevisionDelivery, revision_delivery
from semantica_agent.modules.distillation.models import (
    DistillationDecision,
    DistillationProposal,
    DistillationRevision,
)
from semantica_agent.modules.documents.snapshots import (
    current_snapshot_ref,
    require_current_evidence,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData, _format_utc, _record_audit, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.batch_validator import (
    MANIFEST_ALGORITHM_VERSION,
    BaselineFileRecord,
    BatchFileChangeInput,
    frozen_manifest_matches,
    manifest_digest,
    manifest_version,
    parse_doc_safely,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.models import (
    ZoneCCommit,
    ZoneCCommitRun,
    ZoneCDraft,
    ZoneCFile,
)
from semantica_agent.modules.semantics.native import (
    Invalid,
    PendingMetric,
    check_scalars,
    ontology_data,
)
from semantica_agent.modules.semantics.promotions import pending_history
from semantica_agent.modules.semantics.usecases import (
    _require_zone_c_project,
    _resolve_git_adapter,
    lock_revision_actor,
)
from semantica_agent.modules.semantics.validator import load_zone_c, require_writable_zone_c_path
from semantica_agent.modules.warehouse.usecases import _resolve_target_succeeded_batch

from . import approved_evidence
from .topic_evidence import TopicBinding, freeze_topics, verify_topics

ALLOWED_PROPOSAL_SOURCES = frozenset(
    {"conversation", "coldstart", "correction", "gaps", "manual", "b_zone_alignment", "migration"}
)
EVIDENCE_REQUIRED_SOURCES = frozenset({"conversation", "coldstart", "correction", "gaps"})
PendingVerificationStatus = Literal[
    "RESOLVED",
    "CONFLICTED",
    "UNRESOLVED",
    "BUDGET_EXHAUSTED",
    "SOURCE_UNAVAILABLE",
    "QUARANTINED",
]


class FileChangeInput(BaseModel):
    """Single file change submitted via Form (`structured_doc`) or YAML (`yaml_content`)."""

    file_path: str = Field(min_length=1, max_length=255)
    operation: Literal["create", "update", "delete"] = "update"
    yaml_content: str | None = None
    structured_doc: dict[str, Any] | None = None


class FieldPairInput(BaseModel):
    """Old/new physical or semantic field pair for alignment inspection."""

    old_field: str = Field(min_length=1, max_length=255)
    new_field: str = Field(min_length=1, max_length=255)
    target_asset: str = ""
    status: str = "matched"


class AmbiguousCandidateInput(BaseModel):
    """Alignment ambiguity item requiring explicit operator clarification before approval."""

    item_id: str = Field(min_length=1, max_length=64)
    old_field: str = Field(min_length=1, max_length=255)
    candidates: list[str] = Field(min_length=1)
    selected_candidate: str | None = None


class EvidenceAnchorInput(BaseModel):
    """Versioned evidence anchor frozen into an S11 proposal revision."""

    evidence_id: str = Field(default_factory=lambda: f"ev_{uuid4().hex[:10]}", max_length=64)
    source_type: Literal["zone_a", "zone_b", "zone_c", "manual", "conversation", "sql_log"] = (
        "zone_a"
    )
    target_ref: str = ""
    doc_id: str | None = None
    version_id: str | None = None
    start_line: int | None = None
    end_line: int | None = None
    excerpt: str = ""
    scope: str = ""
    effective_from: str | None = None
    effective_to: str | None = None
    authority: str | None = None


class PendingVerificationItemInput(BaseModel):
    """Required or advisory verification item carried by a revision."""

    item_id: str = Field(default_factory=lambda: f"pnd_{uuid4().hex[:10]}", max_length=64)
    target_ref: str = ""
    description: str = Field(min_length=1, max_length=512)
    required: bool = True
    status: PendingVerificationStatus = "UNRESOLVED"
    resolution_note: str = ""


class ConflictSide(BaseModel):
    """One side of an evidence conflict with document version, line range, and scope."""

    source_ref: str = Field(min_length=1, max_length=256)
    doc_id: str | None = None
    version_id: str | None = None
    lines: str | None = None
    claim: str = Field(min_length=1, max_length=1000)
    scope: str = ""
    effective_window: str = ""


class EvidenceConflictInput(BaseModel):
    """Side-by-side rule conflict blocking approval until human resolution."""

    conflict_id: str = Field(default_factory=lambda: f"cnf_{uuid4().hex[:10]}", max_length=64)
    target_ref: str = ""
    scope: str = ""
    effective_window: str = ""
    side_a: ConflictSide
    side_b: ConflictSide
    status: Literal["open", "resolved"] = "open"
    resolution_rationale: str = ""


class CreateProposalRequest(BaseModel):
    """Payload to register a review proposal with optional frozen evidence & conflicts."""

    source: Literal[
        "conversation",
        "coldstart",
        "correction",
        "gaps",
        "manual",
        "b_zone_alignment",
    ] = "manual"
    title: str = Field(min_length=1, max_length=256)
    summary: str = ""
    preview_manifest_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    topic_bindings: list[TopicBinding] = Field(default_factory=list)
    files: list[FileChangeInput] = Field(default_factory=list)
    evidence_release_id: str | None = Field(default=None, min_length=1, max_length=64)
    evidence_base_sha256: str | None = Field(default=None, pattern="^[a-f0-9]{64}$")
    unassigned_metric: PendingMetric | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    evidence_items: list[EvidenceAnchorInput] = Field(default_factory=list)
    pending_items: list[PendingVerificationItemInput] = Field(default_factory=list)
    conflicts: list[EvidenceConflictInput] = Field(default_factory=list)
    field_pairs: list[FieldPairInput] = Field(default_factory=list)
    ambiguous_candidates: list[AmbiguousCandidateInput] = Field(default_factory=list)
    clarifications: dict[str, str] = Field(default_factory=dict)
    decision_rationale: str = ""


class PatchDraftRequest(BaseModel):
    """Save an edited draft revision (files and/or evidence/conflicts/rationale)."""

    expected_revision: int = Field(ge=1)
    preview_id: str | None = Field(default=None, min_length=1, max_length=64)
    preview_manifest_sha256: str | None = Field(default=None, max_length=64)
    title: str | None = Field(default=None, min_length=1, max_length=256)
    summary: str | None = None
    summary_note: str = ""
    ontology_path: str | None = Field(default=None, max_length=255)
    topic_bindings: list[TopicBinding] = Field(default_factory=list)
    files: list[FileChangeInput] | None = None
    evidence_refs: list[str] | None = None
    evidence_items: list[EvidenceAnchorInput] | None = None
    pending_items: list[PendingVerificationItemInput] | None = None
    conflicts: list[EvidenceConflictInput] | None = None
    clarifications: dict[str, str] | None = None
    field_pairs: list[FieldPairInput] | None = None
    decision_rationale: str | None = None


class DecideProposalRequest(BaseModel):
    """Approve or reject the current revision without performing any Zone C Git writes."""

    disclosure: Literal["confirmed", "cannot_redact"] | None = None
    action: Literal["approve", "reject"]
    expected_revision: int = Field(ge=1)
    expected_manifest_sha256: str | None = None
    expected_evidence_sha256: str | None = None
    comment: str = ""


class ReopenProposalRequest(BaseModel):
    """Reopen an approved or rejected proposal into revision + 1 as pending_review."""

    expected_revision: int | None = Field(default=None, ge=1)
    comment: str = ""


class ProposalFileSnapshot(BaseModel):
    """Validated file entry inside a revision snapshot."""

    file_path: str
    operation: str
    layer: str
    template_version: int
    base_commit: str | None
    yaml_content: str
    structured_doc: dict[str, Any]
    content_sha256: str
    diff_text: str


class ProposalDecisionRecord(BaseModel):
    """Immutable review decision log entry."""

    decision_id: str
    revision: int
    action: str
    reviewer_user_id: str
    reviewer_username: str
    comment: str
    manifest_sha256: str
    manifest_version: str = MANIFEST_ALGORITHM_VERSION
    evidence_sha256: str = ""
    base_c_commit: str | None = None
    base_commits: dict[str, str | None]
    created_at: str


class ProposalRevisionSummary(BaseModel):
    """Summary of one historical revision with frozen snapshot & evidence hashes."""

    revision_id: str
    revision: int
    manifest_sha256: str
    manifest_version: str = MANIFEST_ALGORITHM_VERSION
    base_c_commit: str | None = None
    a_snapshot_ref: str | None = None
    b_snapshot_ref: str | None = None
    config_version: int | None = None
    evidence_sha256: str = ""
    base_commits: dict[str, str | None]
    summary_note: str
    edited_by_user_id: str
    edited_by_username: str
    created_at: str


class DistillationRevisionDetail(BaseModel):
    """Full immutable read-only view of a specific historical or current revision."""

    proposal_id: str
    project_id: str
    revision_id: str
    revision: int
    manifest_version: str = MANIFEST_ALGORITHM_VERSION
    manifest_sha256: str
    base_c_commit: str | None = None
    a_snapshot_ref: str | None = None
    b_snapshot_ref: str | None = None
    config_version: int | None = None
    evidence_sha256: str = ""
    base_commits: dict[str, str | None]
    files: list[ProposalFileSnapshot]
    evidence_refs: list[str]
    evidence_items: list[dict[str, Any]]
    pending_items: list[dict[str, Any]]
    conflicts: list[dict[str, Any]]
    impact_summary: dict[str, Any]
    field_pairs: list[dict[str, Any]]
    ambiguous_candidates: list[dict[str, Any]]
    clarifications: dict[str, str]
    decision_rationale: str
    summary_note: str
    edited_by_user_id: str
    edited_by_username: str
    created_at: str


class DistillationProposalSummary(BaseModel):
    """Queue card representation of a distillation review proposal."""

    proposal_id: str
    project_id: str
    source: str
    status: str
    current_revision: int
    title: str
    summary: str
    linked_draft_id: str | None
    manifest_version: str = MANIFEST_ALGORITHM_VERSION
    manifest_sha256: str
    base_c_commit: str | None = None
    a_snapshot_ref: str | None = None
    b_snapshot_ref: str | None = None
    config_version: int | None = None
    evidence_sha256: str = ""
    base_commits: dict[str, str | None]
    file_count: int
    file_paths: list[str]
    affected_metrics: list[str]
    unresolved_ambiguities_count: int
    blocking_count: int = 0
    open_conflicts_count: int = 0
    unresolved_pending_count: int = 0
    created_by_user_id: str
    created_by_username: str
    approved_revision: int | None
    approved_by_username: str | None
    approved_at: str | None
    rejected_revision: int | None
    rejected_by_username: str | None
    rejected_reason: str | None
    rejected_at: str | None
    commit_status: str | None = None
    committed_sha: str | None = None
    committed_revision: int | None = None
    committed_at: str | None = None
    commit_job_id: str | None = None
    build_job_id: str | None = None
    commit_error_code: str | None = None
    commit_error_message: str | None = None
    commit_conflict_details: dict[str, Any] | None = None
    created_at: str
    updated_at: str


class DistillationProposalDetail(DistillationProposalSummary):
    synthesis_blocked: bool = False
    """Full inspection view for S11 human review workbench."""

    alignment_generated: bool = False
    join_reports: dict[str, dict[str, Any]] = Field(default_factory=dict)
    delivery: RevisionDelivery | None = None

    evidence_refs: list[str]
    evidence_items: list[dict[str, Any]] = Field(default_factory=list)
    pending_items: list[dict[str, Any]] = Field(default_factory=list)
    conflicts: list[dict[str, Any]] = Field(default_factory=list)
    impact_summary: dict[str, Any] = Field(default_factory=dict)
    decision_rationale: str = ""
    field_pairs: list[dict[str, Any]]
    ambiguous_candidates: list[dict[str, Any]]
    clarifications: dict[str, str]
    files: list[ProposalFileSnapshot]
    revisions: list[ProposalRevisionSummary]
    decisions: list[ProposalDecisionRecord]


def _require_project(session: Session, project_id: str) -> Project:
    project = session.get(Project, project_id)
    if project is None:
        raise AppError(status_code=404, code="PROJECT_NOT_FOUND", message="Project not found")
    return project


def _parse_json_list(raw: str | None) -> list[Any]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _compute_manifest_sha256(files: list[dict[str, Any]]) -> str:
    return manifest_digest(files)


def _compute_evidence_sha256(
    *,
    impact_summary: dict,
    base_c_commit: str,
    a_snapshot_ref: str | None,
    b_snapshot_ref: str | None,
    config_version: int | None,
    evidence_refs: list[str],
    evidence_items: list[dict[str, Any]],
    pending_items: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    field_pairs: list[dict[str, Any]],
    ambiguous_candidates: list[dict[str, Any]],
    clarifications: dict[str, str],
    decision_rationale: str,
) -> str:
    payload = {
        **(
            {"review": impact_summary, "base": base_c_commit}
            if "review_dependencies" in impact_summary or impact_summary.get("review_only_blocker")
            else {}
        ),
        "a_snapshot_ref": a_snapshot_ref,
        "b_snapshot_ref": b_snapshot_ref,
        "config_version": config_version,
        "evidence_refs": sorted(set(evidence_refs)),
        "evidence_items": evidence_items,
        "pending_items": pending_items,
        "conflicts": conflicts,
        "field_pairs": field_pairs,
        "ambiguous_candidates": ambiguous_candidates,
        "clarifications": clarifications,
        "decision_rationale": decision_rationale.strip(),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def reviewed_files(rev: DistillationRevision):
    try:
        files = json.loads(rev.files_json)
        bases = json.loads(rev.base_commits_json)
        if (
            isinstance(files, list)
            and isinstance(bases, dict)
            and len(files) == len(bases)
            and bases == {f["file_path"]: f["base_commit"] for f in files}
            and manifest_version(files) == rev.manifest_version
            and frozen_manifest_matches(files, rev.manifest_sha256)
        ):
            return files, bases
    except (ValueError, TypeError, KeyError, AttributeError):
        pass
    raise AppError(
        status_code=409, code="MANIFEST_HASH_MISMATCH", message="文件或路径基准无法核验，请重新审校"
    )


def _revision_digest(rev, impact):
    return _compute_evidence_sha256(
        impact_summary=impact,
        base_c_commit=rev.base_c_commit,
        a_snapshot_ref=rev.a_snapshot_ref,
        b_snapshot_ref=rev.b_snapshot_ref,
        config_version=rev.config_version,
        evidence_refs=json.loads(rev.evidence_refs_json),
        evidence_items=json.loads(rev.evidence_items_json),
        pending_items=json.loads(rev.pending_items_json),
        conflicts=json.loads(rev.conflicts_json),
        field_pairs=json.loads(rev.field_pairs_json),
        ambiguous_candidates=json.loads(rev.ambiguous_candidates_json),
        clarifications=json.loads(rev.clarifications_json),
        decision_rationale=rev.decision_rationale,
    )


def verify_review_evidence(rev: DistillationRevision) -> dict:
    try:
        impact = json.loads(rev.impact_summary_json)
        if isinstance(impact, dict) and _revision_digest(rev, impact) == rev.evidence_sha256:
            return impact
    except (ValueError, TypeError, AttributeError):
        pass
    raise AppError(
        status_code=409,
        code="EVIDENCE_HASH_MISMATCH",
        message="证据或审校基准无法核验，请保存新修订后重新审校",
    )


def _compute_evidence_fingerprint(
    *,
    source: str,
    evidence_refs: list[str],
    field_pairs: list[dict[str, Any]],
    manifest_sha256: str,
    evidence_sha256: str = "",
) -> str:
    payload = {
        "source": source,
        "evidence_refs": sorted(set(evidence_refs)),
        "field_pairs": field_pairs,
        "manifest_sha256": manifest_sha256,
        "evidence_sha256": evidence_sha256,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _resolve_frozen_project_context(session: Session, project: Project) -> dict[str, Any]:
    """Capture project's current C HEAD, A snapshot, B snapshot, and platform config version."""
    latest_commit = session.scalar(
        select(ZoneCCommit)
        .where(ZoneCCommit.project_id == project.project_id)
        .order_by(ZoneCCommit.created_at.desc(), ZoneCCommit.commit_id.desc())
    )
    file_rows = list(
        session.scalars(select(ZoneCFile).where(ZoneCFile.project_id == project.project_id)).all()
    )
    if project.git_head:
        base_c_commit = project.git_head
    elif latest_commit is not None:
        base_c_commit = latest_commit.commit_sha
    elif file_rows:
        base_c_commit = hashlib.sha256(
            json.dumps(
                sorted((r.file_path, r.commit_sha) for r in file_rows),
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()[:16]
    else:
        base_c_commit = "empty_tree"

    a_snapshot_ref = current_snapshot_ref(session, project.project_id)

    if project.project_type == "knowledge_only":
        b_snapshot_ref: str | None = None
    else:
        b_batch = _resolve_target_succeeded_batch(session, project.project_id, None)
        b_snapshot_ref = b_batch.batch_id if b_batch is not None else "b_snap_empty"

    cfg = session.scalar(
        select(PlatformModelConfig).where(PlatformModelConfig.config_id == "default")
    )
    config_version = int(cfg.version) if cfg is not None else 1

    return {
        "base_c_commit": base_c_commit,
        "a_snapshot_ref": a_snapshot_ref,
        "b_snapshot_ref": b_snapshot_ref,
        "config_version": config_version,
    }


def _normalize_ambiguities_and_clarifications(
    *,
    raw_ambiguities: list[AmbiguousCandidateInput | dict[str, Any]],
    raw_clarifications: dict[str, str],
) -> tuple[list[dict[str, Any]], dict[str, str], int]:
    """Validate selected candidates and return normalized ambiguities + unresolved count."""
    normalized_items: list[dict[str, Any]] = []
    by_id: dict[str, dict[str, Any]] = {}
    for item in raw_ambiguities:
        d = item.model_dump() if isinstance(item, AmbiguousCandidateInput) else dict(item)
        item_id = str(d.get("item_id", "")).strip()
        candidates = [str(c) for c in (d.get("candidates") or []) if str(c).strip()]
        selected = d.get("selected_candidate")
        if item_id in raw_clarifications:
            selected = raw_clarifications[item_id]
        entry = {
            "item_id": item_id,
            "old_field": str(d.get("old_field", "")),
            "candidates": candidates,
            "selected_candidate": selected,
        }
        normalized_items.append(entry)
        by_id[item_id] = entry

    clean_clarifications: dict[str, str] = {}
    for key, val in raw_clarifications.items():
        if key not in by_id:
            raise AppError(
                status_code=422,
                code="DISTILL_UNKNOWN_CLARIFICATION_ITEM",
                message=f"Unknown ambiguity item_id '{key}'",
            )
        if val not in by_id[key]["candidates"]:
            raise AppError(
                status_code=422,
                code="DISTILL_INVALID_CLARIFICATION",
                message=(
                    f"Clarification '{val}' for '{key}' is not in candidates "
                    f"{by_id[key]['candidates']}"
                ),
            )
        clean_clarifications[key] = val

    unresolved = 0
    for entry in normalized_items:
        sel = entry.get("selected_candidate")
        if sel is not None and sel in entry["candidates"]:
            clean_clarifications[entry["item_id"]] = sel
        elif len(entry["candidates"]) > 1:
            unresolved += 1

    return normalized_items, clean_clarifications, unresolved


def _compute_blocking_counts(
    *,
    source: str,
    evidence_refs: list[str],
    evidence_items: list[dict[str, Any]],
    pending_items: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    ambiguities: list[dict[str, Any]],
    clarifications: dict[str, str],
) -> tuple[int, int, int, int, int]:
    """Return (blocking_total, open_conflicts, unresolved_pending, unresolved_ambs, missing_ev)."""
    open_conflicts = 0
    for c in conflicts:
        if not isinstance(c, dict):
            continue
        status = str(c.get("status") or "open")
        rationale = str(c.get("resolution_rationale") or "").strip()
        if status != "resolved" or not rationale:
            open_conflicts += 1

    unresolved_pending = 0
    for item in pending_items:
        if not isinstance(item, dict):
            continue
        if bool(item.get("required", True)) and str(item.get("status") or "UNRESOLVED") != (
            "RESOLVED"
        ):
            unresolved_pending += 1

    unresolved_ambs = 0
    for amb in ambiguities:
        if not isinstance(amb, dict):
            continue
        item_id = str(amb.get("item_id", ""))
        candidates = amb.get("candidates") or []
        selected = clarifications.get(item_id) or amb.get("selected_candidate")
        if len(candidates) > 1 and (not isinstance(selected, str) or selected not in candidates):
            unresolved_ambs += 1

    missing_ev = (
        1
        if (source in EVIDENCE_REQUIRED_SOURCES and not evidence_refs and not evidence_items)
        else 0
    )
    total = open_conflicts + unresolved_pending + unresolved_ambs + missing_ev
    return total, open_conflicts, unresolved_pending, unresolved_ambs, missing_ev


def _load_baseline_file_records(
    session: Session,
    project_id: str,
) -> dict[str, BaselineFileRecord]:
    rows = session.scalars(select(ZoneCFile).where(ZoneCFile.project_id == project_id)).all()
    return {
        row.file_path: BaselineFileRecord(
            file_path=row.file_path,
            yaml_content=row.yaml_content,
            commit_sha=row.commit_sha,
            structured_doc=load_zone_c(row.file_path, row.yaml_content),
        )
        for row in rows
    }


def _validate_and_prepare_files(
    *,
    session: Session,
    project: Project,
    file_inputs: list[FileChangeInput],
    manual: bool = False,
    draft: bool = False,
    actor: SessionData,
) -> tuple[list[dict[str, Any]], dict[str, str | None], str, dict[str, Any]]:
    """Overlay full change batch onto Zone C baseline and validate changed + unedited files."""
    if (
        manual
        and draft
        and any(item.file_path.strip().startswith("ontology/") for item in file_inputs)
    ):
        require_permission(actor, "knowledge:assets", project_id=project.project_id)
    if not manual:
        for item in file_inputs:
            require_writable_zone_c_path(item.file_path)
    baseline = _load_baseline_file_records(session, project.project_id)

    res = validate_zone_c_batch_overlay(
        pending_history=lambda refs: pending_history(session, project.project_id, refs),
        allow_pending_expansions=manual and draft,
        baseline_files=baseline,
        project_type=project.project_type,
        changes=[
            BatchFileChangeInput(
                file_path=item.file_path,
                operation=item.operation,
                yaml_content=item.yaml_content,
                structured_doc=item.structured_doc,
            )
            for item in file_inputs
        ],
    )
    if not res.valid:
        first = res.issues[0]
        status_code = 422
        raise AppError(
            status_code=status_code,
            code=first.code,
            message=first.message,
            data={"issues": [i.to_dict() for i in res.issues]},
        )

    prepared = [
        {
            "file_path": f.file_path,
            "operation": f.operation,
            "layer": f.layer,
            "template_version": f.template_version,
            "base_commit": f.base_commit,
            "yaml_content": f.yaml_content,
            "structured_doc": f.structured_doc,
            "content_sha256": f.content_sha256,
            "diff_text": f.diff_text,
        }
        for f in res.prepared_files
    ]
    return prepared, res.base_commits, res.manifest_sha256, res.impact_summary


def _revision_evidence_refs(rev: DistillationRevision, proposal: DistillationProposal) -> list[str]:
    if rev.evidence_refs_json and rev.evidence_refs_json != "[]":
        return [str(x) for x in _parse_json_list(rev.evidence_refs_json)]
    if rev.evidence_sha256:
        return [str(x) for x in _parse_json_list(rev.evidence_refs_json)]
    return [str(x) for x in _parse_json_list(proposal.evidence_refs_json)]


def _zone_a_anchors(
    refs: list[str], items: list[dict[str, Any]], conflicts: list[dict[str, Any]]
) -> set[tuple[str, str]]:
    """Collect document versions, including legacy doc_id@version_id#lines references."""
    anchors = set()
    sources = [*refs]
    for item in items:
        if item.get("source_type") == "zone_a" or item.get("doc_id"):
            anchors.add((item.get("doc_id") or "", item.get("version_id") or ""))
    for conflict in conflicts:
        for key in ("side_a", "side_b"):
            side = conflict.get(key) or {}
            if side.get("doc_id"):
                anchors.add((side["doc_id"], side.get("version_id") or ""))
            else:
                sources.append(side.get("source_ref") or "")
    for ref in sources:
        doc, _, version = ref.strip().partition("#")[0].partition("@")
        if doc.startswith(("doc_", "doc:")):
            anchors.add((doc, version))
    return anchors


def _require_fresh_zone_a_evidence(
    session: Session,
    project_id: str,
    revision: DistillationRevision,
    refs: list[str],
    items: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
) -> dict[str, str]:
    anchors = _zone_a_anchors(refs, items, conflicts)
    if not anchors:
        return {}
    published = require_current_evidence(
        session,
        project_id,
        revision.a_snapshot_ref,
        {doc for doc, _ in anchors},
    )
    # Before the first import older proposals may contain only symbolic names (doc_air@v2).
    if revision.a_snapshot_ref == "a_snap_empty" and all(
        doc and not re.fullmatch(r"doc_[0-9a-f]{14}", doc) and not version.startswith("ver_")
        for doc, version in anchors
    ):
        return {}
    if not anchors.issubset(published.items()):
        raise AppError(
            status_code=409,
            code="A_EVIDENCE_STALE",
            message="A 区证据版本不可用，请重新核对文档后再审批",
        )
    return published


def _revision_field_pairs(
    rev: DistillationRevision, proposal: DistillationProposal
) -> list[dict[str, Any]]:
    if rev.evidence_sha256:
        return [x for x in _parse_json_list(rev.field_pairs_json) if isinstance(x, dict)]
    return [x for x in _parse_json_list(proposal.field_pairs_json) if isinstance(x, dict)]


def _revision_ambiguities(
    rev: DistillationRevision, proposal: DistillationProposal
) -> list[dict[str, Any]]:
    if rev.evidence_sha256:
        return [x for x in _parse_json_list(rev.ambiguous_candidates_json) if isinstance(x, dict)]
    return [x for x in _parse_json_list(proposal.ambiguous_candidates_json) if isinstance(x, dict)]


def _revision_clarifications(
    rev: DistillationRevision, proposal: DistillationProposal
) -> dict[str, str]:
    if rev.evidence_sha256:
        return {str(k): str(v) for k, v in _parse_json_dict(rev.clarifications_json).items()}
    return {str(k): str(v) for k, v in _parse_json_dict(proposal.clarifications_json).items()}


def _build_proposal_summary(
    proposal: DistillationProposal,
    latest_revision: DistillationRevision,
) -> DistillationProposalSummary:
    files = _parse_json_list(latest_revision.files_json)
    base_commits = _parse_json_dict(latest_revision.base_commits_json)
    impact_summary = _parse_json_dict(latest_revision.impact_summary_json)
    affected_metrics = [
        str(m)
        for m in (
            impact_summary.get("affected_metrics")
            if isinstance(impact_summary.get("affected_metrics"), list)
            else _parse_json_list(proposal.affected_metrics_json)
        )
    ]
    ev_refs = _revision_evidence_refs(latest_revision, proposal)
    ev_items = [
        x for x in _parse_json_list(latest_revision.evidence_items_json) if isinstance(x, dict)
    ]
    pending_items = [
        x for x in _parse_json_list(latest_revision.pending_items_json) if isinstance(x, dict)
    ]
    conflicts = [x for x in _parse_json_list(latest_revision.conflicts_json) if isinstance(x, dict)]
    ambiguities = _revision_ambiguities(latest_revision, proposal)
    clarifications = _revision_clarifications(latest_revision, proposal)
    blocking, open_conf, unresolved_pend, unresolved_ambs, _ = _compute_blocking_counts(
        source=proposal.source,
        evidence_refs=ev_refs,
        evidence_items=ev_items,
        pending_items=pending_items,
        conflicts=conflicts,
        ambiguities=ambiguities,
        clarifications=clarifications,
    )
    return DistillationProposalSummary(
        proposal_id=proposal.proposal_id,
        project_id=proposal.project_id,
        source=proposal.source,
        status=proposal.status,
        current_revision=proposal.current_revision,
        title=proposal.title,
        summary=proposal.summary,
        linked_draft_id=proposal.linked_draft_id,
        manifest_version=latest_revision.manifest_version or MANIFEST_ALGORITHM_VERSION,
        manifest_sha256=latest_revision.manifest_sha256,
        base_c_commit=latest_revision.base_c_commit,
        a_snapshot_ref=latest_revision.a_snapshot_ref,
        b_snapshot_ref=latest_revision.b_snapshot_ref,
        config_version=latest_revision.config_version,
        evidence_sha256=latest_revision.evidence_sha256,
        base_commits=base_commits,
        file_count=len(files),
        file_paths=[str(f.get("file_path", "")) for f in files if isinstance(f, dict)],
        affected_metrics=affected_metrics,
        unresolved_ambiguities_count=unresolved_ambs,
        blocking_count=blocking,
        open_conflicts_count=open_conf,
        unresolved_pending_count=unresolved_pend,
        created_by_user_id=proposal.created_by_user_id,
        created_by_username=proposal.created_by_username,
        approved_revision=proposal.approved_revision,
        approved_by_username=proposal.approved_by_username,
        approved_at=_format_utc(proposal.approved_at) if proposal.approved_at else None,
        rejected_revision=proposal.rejected_revision,
        rejected_by_username=proposal.rejected_by_username,
        rejected_reason=proposal.rejected_reason,
        rejected_at=_format_utc(proposal.rejected_at) if proposal.rejected_at else None,
        commit_status=proposal.commit_status,
        committed_sha=proposal.committed_sha,
        committed_revision=proposal.committed_revision,
        committed_at=_format_utc(proposal.committed_at) if proposal.committed_at else None,
        commit_job_id=proposal.commit_job_id,
        build_job_id=proposal.build_job_id,
        commit_error_code=proposal.commit_error_code,
        commit_error_message=proposal.commit_error_message,
        commit_conflict_details=(
            _parse_json_dict(proposal.commit_conflict_json)
            if proposal.commit_conflict_json
            else None
        ),
        created_at=_format_utc(proposal.created_at),
        updated_at=_format_utc(proposal.updated_at),
    )


def _build_proposal_detail(
    session: Session,
    proposal: DistillationProposal,
) -> DistillationProposalDetail:
    revisions = list(
        session.scalars(
            select(DistillationRevision)
            .where(DistillationRevision.proposal_id == proposal.proposal_id)
            .order_by(DistillationRevision.revision.asc())
        ).all()
    )
    if not revisions:
        raise AppError(
            status_code=404,
            code="DISTILL_REVISION_NOT_FOUND",
            message="Proposal revision not found",
        )
    latest = next(
        (r for r in revisions if r.revision == proposal.current_revision),
        revisions[-1],
    )
    summary = _build_proposal_summary(proposal, latest)
    decisions = list(
        session.scalars(
            select(DistillationDecision)
            .where(DistillationDecision.proposal_id == proposal.proposal_id)
            .order_by(DistillationDecision.created_at.asc())
        ).all()
    )
    raw_files = _parse_json_list(latest.files_json)
    reports = {}
    if "quality_report_sha256" in latest.files_json:
        from semantica_agent.modules.semantics.join_proofs import review_reports

        reports = review_reports(
            session,
            _require_project(session, proposal.project_id),
            raw_files,
            latest.b_snapshot_ref,
        )
    from semantica_agent.modules.semantics.batch_validator import needs_b_snapshot

    from .alignment import Target

    impact = json.loads(latest.impact_summary_json)
    generated = (
        proposal.source == "b_zone_alignment"
        and session.scalar(
            select(Target.fingerprint).where(
                Target.project_id == proposal.project_id, Target.proposal_id == proposal.proposal_id
            )
        )
        is not None
    )
    from .evidence_ledger import synthesis_blocked

    return DistillationProposalDetail(
        synthesis_blocked=synthesis_blocked(session, proposal),
        alignment_generated=generated,
        join_reports=reports,
        **summary.model_dump(),
        delivery=revision_delivery(
            session,
            proposal.project_id,
            proposal.build_job_id,
            latest.base_c_commit
            if proposal.commit_status == "evidence_only"
            else proposal.committed_sha,
            b_version=latest.b_snapshot_ref
            if generated
            or needs_b_snapshot(impact)
            or any(f.get("layer") == "mapping" for f in raw_files)
            else None,
            affected=impact.get("affected_entities", []) + impact.get("affected_metrics", []),
        ),
        evidence_refs=_revision_evidence_refs(latest, proposal),
        evidence_items=[
            x for x in _parse_json_list(latest.evidence_items_json) if isinstance(x, dict)
        ],
        pending_items=[
            x for x in _parse_json_list(latest.pending_items_json) if isinstance(x, dict)
        ],
        conflicts=[x for x in _parse_json_list(latest.conflicts_json) if isinstance(x, dict)],
        impact_summary=_parse_json_dict(latest.impact_summary_json),
        decision_rationale=latest.decision_rationale or "",
        field_pairs=_revision_field_pairs(latest, proposal),
        ambiguous_candidates=_revision_ambiguities(latest, proposal),
        clarifications=_revision_clarifications(latest, proposal),
        files=[ProposalFileSnapshot(**f) for f in raw_files if isinstance(f, dict)],
        revisions=[
            ProposalRevisionSummary(
                revision_id=r.revision_id,
                revision=r.revision,
                manifest_sha256=r.manifest_sha256,
                manifest_version=r.manifest_version or MANIFEST_ALGORITHM_VERSION,
                base_c_commit=r.base_c_commit,
                a_snapshot_ref=r.a_snapshot_ref,
                b_snapshot_ref=r.b_snapshot_ref,
                config_version=r.config_version,
                evidence_sha256=r.evidence_sha256,
                base_commits=_parse_json_dict(r.base_commits_json),
                summary_note=r.summary_note,
                edited_by_user_id=r.edited_by_user_id,
                edited_by_username=r.edited_by_username,
                created_at=_format_utc(r.created_at),
            )
            for r in revisions
        ],
        decisions=[
            ProposalDecisionRecord(
                decision_id=d.decision_id,
                revision=d.revision,
                action=d.action,
                reviewer_user_id=d.reviewer_user_id,
                reviewer_username=d.reviewer_username,
                comment=d.comment,
                manifest_sha256=d.manifest_sha256,
                manifest_version=d.manifest_version or MANIFEST_ALGORITHM_VERSION,
                evidence_sha256=d.evidence_sha256,
                base_c_commit=d.base_c_commit,
                base_commits=_parse_json_dict(d.base_commits_json),
                created_at=_format_utc(d.created_at),
            )
            for d in decisions
        ],
    )


def register_manual_zone_c_draft_proposal(
    session: Session,
    *,
    project: Project,
    actor: SessionData,
    request_id: str,
    now: datetime,
    proposal_id: str,
    draft_id: str,
    file_path: str,
    operation: str,
    layer: str,
    template_version: int,
    base_commit: str | None,
    canonical_yaml: str,
    structured_doc: dict[str, Any],
    content_sha256: str,
    diff_text: str,
    commit_message: str | None,
    expected_mapping_batch: str | None = None,
    expected_mapping_head: str | None = None,
    scenario_ref: str | None = None,
    previous: DistillationProposal | None = None,
) -> None:
    """Register an S11 manual review proposal with frozen snapshots inside S06 draft tx."""
    ctx = _resolve_frozen_project_context(session, project)
    if expected_mapping_batch and (
        ctx["b_snapshot_ref"] != expected_mapping_batch
        or ctx["base_c_commit"] != expected_mapping_head
    ):
        raise AppError(status_code=409, code="MAPPING_VERSION_STALE", message="映射基准已变化")
    file_entry = {
        "file_path": file_path,
        "operation": operation,
        "layer": layer,
        "template_version": template_version,
        "base_commit": base_commit,
        "yaml_content": canonical_yaml,
        "structured_doc": structured_doc,
        "content_sha256": content_sha256,
        "diff_text": diff_text,
    }
    if scenario_ref:
        file_entry["scenario_ref"] = scenario_ref
    base_commits = {file_path: base_commit}
    manifest_sha256 = _compute_manifest_sha256([file_entry])
    baseline = _load_baseline_file_records(session, project.project_id)
    overlay_res = validate_zone_c_batch_overlay(
        pending_history=lambda refs: pending_history(session, project.project_id, refs),
        baseline_files=baseline,
        project_type=project.project_type,
        changes=[
            BatchFileChangeInput(
                file_path=file_path,
                operation=operation,
                yaml_content=canonical_yaml,
                structured_doc=None if file_path.endswith(".md") else structured_doc,
            )
        ],
    )
    if not overlay_res.valid and (
        scenario_ref
        or any(issue.code == "METRIC_DEPENDENCY_CHANGED" for issue in overlay_res.issues)
    ):
        issue = overlay_res.issues[0]
        raise AppError(
            status_code=422,
            code=issue.code,
            message=f"{issue.file_path} · {issue.path} · {issue.message}",
        )
    impact_summary = overlay_res.impact_summary if overlay_res.valid else {}
    if project.project_type == "warehouse":
        impact_summary["evidence_parents"] = approved_evidence.parents(
            session, project, [file_entry]
        )
    if file_path.endswith(".md"):
        freeze_topics(session, project.project_id, [file_entry], impact_summary, [], 1)
    affected_metrics = list(impact_summary.get("affected_metrics") or [])
    evidence_sha256 = _compute_evidence_sha256(
        impact_summary=impact_summary,
        base_c_commit=ctx["base_c_commit"],
        a_snapshot_ref=ctx["a_snapshot_ref"],
        b_snapshot_ref=ctx["b_snapshot_ref"],
        config_version=ctx["config_version"],
        evidence_refs=[],
        evidence_items=[],
        pending_items=[],
        conflicts=[],
        field_pairs=[],
        ambiguous_candidates=[],
        clarifications={},
        decision_rationale="",
    )
    fingerprint = _compute_evidence_fingerprint(
        source="manual",
        evidence_refs=[],
        field_pairs=[],
        manifest_sha256=manifest_sha256,
        evidence_sha256=evidence_sha256,
    )
    title = commit_message.strip() if commit_message and commit_message.strip() else file_path
    if previous is not None:
        proposal = previous
        proposal.current_revision += 1
        proposal.evidence_fingerprint = fingerprint
        proposal.title = title[:256]
        proposal.summary = f"Zone C 手工草案 {file_path} ({operation})"
        proposal.affected_metrics_json = json.dumps(affected_metrics, ensure_ascii=False)
        proposal.updated_at = now
    else:
        proposal = DistillationProposal(
            proposal_id=proposal_id,
            project_id=project.project_id,
            source="manual",
            status="pending_review",
            current_revision=1,
            title=title[:256],
            summary=f"Zone C 手工草案 {file_path} ({operation})",
            linked_draft_id=draft_id,
            evidence_fingerprint=fingerprint,
            evidence_refs_json="[]",
            field_pairs_json="[]",
            affected_metrics_json=json.dumps(affected_metrics, ensure_ascii=False),
            ambiguous_candidates_json="[]",
            clarifications_json="{}",
            created_by_user_id=actor.user.user_id,
            created_by_username=actor.user.username,
            created_at=now,
            updated_at=now,
        )
    revision = DistillationRevision(
        revision_id=f"drev_{uuid4().hex[:12]}",
        proposal_id=proposal_id,
        project_id=project.project_id,
        revision=proposal.current_revision,
        manifest_sha256=manifest_sha256,
        manifest_version=manifest_version([file_entry]),
        base_c_commit=ctx["base_c_commit"],
        a_snapshot_ref=ctx["a_snapshot_ref"],
        b_snapshot_ref=ctx["b_snapshot_ref"],
        config_version=ctx["config_version"],
        base_commits_json=json.dumps(base_commits, sort_keys=True),
        files_json=json.dumps([file_entry], ensure_ascii=False),
        evidence_refs_json="[]",
        evidence_items_json="[]",
        evidence_sha256=evidence_sha256,
        pending_items_json="[]",
        conflicts_json="[]",
        impact_summary_json=json.dumps(impact_summary, ensure_ascii=False),
        field_pairs_json="[]",
        ambiguous_candidates_json="[]",
        clarifications_json="{}",
        decision_rationale="",
        summary_note="Revised manual draft"
        if previous
        else "Initial manual draft from Zone C editor",
        edited_by_user_id=actor.user.user_id,
        edited_by_username=actor.user.username,
        created_at=now,
    )
    session.add(proposal)
    session.flush()
    session.add(revision)
    _record_audit(
        session,
        action="distillation_draft_saved" if previous else "distillation_proposal_created",
        outcome="success",
        request_id=request_id,
        now=now,
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=actor.session_id,
        reason_code=f"{proposal_id}:manual_draft:rev{proposal.current_revision}",
    )


def list_distillation_items(
    engine: Engine,
    *,
    project_id: str,
    actor: SessionData,
    source: str | None = None,
    status: str | None = None,
    page: int = 1,
    page_size: int | None = None,
    keyword: str = "",
    layer: str | None = None,
    now: datetime | None = None,
) -> tuple[list[DistillationProposalSummary], int]:
    """List review queue proposals in a project filtered optionally by source and status."""
    require_permission(actor, "distill:manage", project_id=project_id)
    _ = _utc_now(now)
    with create_session_factory(engine)() as session:
        _require_project(session, project_id)
        stmt = select(DistillationProposal).where(DistillationProposal.project_id == project_id)
        if source is not None:
            if source not in ALLOWED_PROPOSAL_SOURCES:
                raise AppError(
                    status_code=422,
                    code="DISTILL_INVALID_SOURCE",
                    message=f"Unsupported proposal source '{source}'",
                )
            stmt = stmt.where(DistillationProposal.source == source)
        if status is not None:
            stmt = stmt.where(DistillationProposal.status == status)
        p, r = DistillationProposal, DistillationRevision
        stmt = stmt.join(
            r,
            (r.proposal_id == p.proposal_id)
            & (r.project_id == p.project_id)
            & (r.revision == p.current_revision),
        )
        if term := keyword.strip():
            stmt = stmt.where(
                p.title.contains(term, autoescape=True)
                | p.proposal_id.contains(term, autoescape=True)
                | p.summary.contains(term, autoescape=True)
            )
        if layer == "scenarios":
            stmt = stmt.where(r.impact_summary_json.contains('"ref": "scenario:'))
        elif layer:
            prefix = "semantic_models" if layer == "semantic" else layer
            stmt = stmt.where(r.files_json.contains('"file_path": "' + prefix + "/"))
        total = session.scalar(select(func.count()).select_from(stmt.subquery()))
        stmt = stmt.add_columns(r).order_by(p.updated_at.desc(), p.proposal_id)
        if page_size is not None:
            stmt = stmt.offset((page - 1) * page_size).limit(page_size)
        return [_build_proposal_summary(item, rev) for item, rev in session.execute(stmt)], total


def get_distillation_item(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    actor: SessionData,
) -> DistillationProposalDetail:
    """Return full proposal details including diffs, frozen snapshots, and review history."""
    require_permission(actor, "distill:manage", project_id=project_id)
    with create_session_factory(engine)() as session:
        _require_project(session, project_id)
        proposal = session.scalar(
            select(DistillationProposal).where(
                DistillationProposal.proposal_id == proposal_id,
                DistillationProposal.project_id == project_id,
            )
        )
        if proposal is None:
            raise AppError(
                status_code=404,
                code="DISTILL_PROPOSAL_NOT_FOUND",
                message="Distillation proposal not found",
            )
        return _build_proposal_detail(session, proposal)


def get_distillation_revision(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    revision: int,
    actor: SessionData,
) -> DistillationRevisionDetail:
    """Read an immutable historical or current revision with its exact frozen evidence."""
    require_permission(actor, "distill:manage", project_id=project_id)
    with create_session_factory(engine)() as session:
        _require_project(session, project_id)
        proposal = session.scalar(
            select(DistillationProposal).where(
                DistillationProposal.proposal_id == proposal_id,
                DistillationProposal.project_id == project_id,
            )
        )
        if proposal is None:
            raise AppError(
                status_code=404,
                code="DISTILL_PROPOSAL_NOT_FOUND",
                message="Distillation proposal not found",
            )
        rev = session.scalar(
            select(DistillationRevision).where(
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == revision,
            )
        )
        if rev is None:
            raise AppError(
                status_code=404,
                code="DISTILL_REVISION_NOT_FOUND",
                message=f"Revision {revision} not found for proposal '{proposal_id}'",
            )
        raw_files = _parse_json_list(rev.files_json)
        return DistillationRevisionDetail(
            proposal_id=proposal_id,
            project_id=project_id,
            revision_id=rev.revision_id,
            revision=rev.revision,
            manifest_version=rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
            manifest_sha256=rev.manifest_sha256,
            base_c_commit=rev.base_c_commit,
            a_snapshot_ref=rev.a_snapshot_ref,
            b_snapshot_ref=rev.b_snapshot_ref,
            config_version=rev.config_version,
            evidence_sha256=rev.evidence_sha256,
            base_commits=_parse_json_dict(rev.base_commits_json),
            files=[ProposalFileSnapshot(**f) for f in raw_files if isinstance(f, dict)],
            evidence_refs=_revision_evidence_refs(rev, proposal),
            evidence_items=[
                x for x in _parse_json_list(rev.evidence_items_json) if isinstance(x, dict)
            ],
            pending_items=[
                x for x in _parse_json_list(rev.pending_items_json) if isinstance(x, dict)
            ],
            conflicts=[x for x in _parse_json_list(rev.conflicts_json) if isinstance(x, dict)],
            impact_summary=_parse_json_dict(rev.impact_summary_json),
            field_pairs=_revision_field_pairs(rev, proposal),
            ambiguous_candidates=_revision_ambiguities(rev, proposal),
            clarifications=_revision_clarifications(rev, proposal),
            decision_rationale=rev.decision_rationale or "",
            summary_note=rev.summary_note,
            edited_by_user_id=rev.edited_by_user_id,
            edited_by_username=rev.edited_by_username,
            created_at=_format_utc(rev.created_at),
        )


def _create_frozen_proposal_record(
    session: Session,
    *,
    project: Project,
    actor: SessionData,
    request_id: str,
    ts: datetime,
    source: str,
    title: str,
    summary: str,
    prepared_files: list[dict[str, Any]],
    base_commits: dict[str, str | None],
    manifest_sha256: str,
    impact_summary: dict[str, Any],
    evidence_refs: list[str],
    evidence_items: list[dict[str, Any]],
    pending_items: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    field_pairs: list[dict[str, Any]],
    ambiguities: list[dict[str, Any]],
    clarifications: dict[str, str],
    decision_rationale: str,
    summary_note: str = "Initial proposal revision",
    previous: DistillationProposal | None = None,
) -> DistillationProposalDetail:
    if (
        project.project_type == "warehouse"
        and prepared_files
        and "evidence_parents" not in impact_summary
    ):
        impact_summary["evidence_parents"] = approved_evidence.parents(
            session, project, prepared_files
        )
    ctx = _resolve_frozen_project_context(session, project)
    evidence_sha256 = _compute_evidence_sha256(
        impact_summary=impact_summary,
        base_c_commit=ctx["base_c_commit"],
        a_snapshot_ref=ctx["a_snapshot_ref"],
        b_snapshot_ref=ctx["b_snapshot_ref"],
        config_version=ctx["config_version"],
        evidence_refs=evidence_refs,
        evidence_items=evidence_items,
        pending_items=pending_items,
        conflicts=conflicts,
        field_pairs=field_pairs,
        ambiguous_candidates=ambiguities,
        clarifications=clarifications,
        decision_rationale=decision_rationale,
    )
    fingerprint = _compute_evidence_fingerprint(
        source=source,
        evidence_refs=evidence_refs,
        field_pairs=field_pairs,
        manifest_sha256=manifest_sha256,
        evidence_sha256=evidence_sha256,
    )
    rejected_dup = session.scalar(
        select(DistillationProposal).where(
            DistillationProposal.project_id == project.project_id,
            DistillationProposal.source == source,
            DistillationProposal.evidence_fingerprint == fingerprint,
            DistillationProposal.status == "rejected",
        )
    )
    if rejected_dup is not None:
        raise AppError(
            status_code=409,
            code="DISTILL_DUPLICATE_REJECTED_EVIDENCE",
            message=(
                f"Identical evidence was already rejected in proposal "
                f"'{rejected_dup.proposal_id}'; reopen it instead of creating a duplicate"
            ),
        )

    affected_metrics = list(impact_summary.get("affected_metrics") or [])
    proposal_id = previous.proposal_id if previous else f"prop_{uuid4().hex[:12]}"
    proposal = previous or DistillationProposal(
        proposal_id=proposal_id,
        project_id=project.project_id,
        source=source,
        status="pending_review",
        current_revision=1,
        title=title.strip(),
        summary=summary.strip(),
        linked_draft_id=None,
        evidence_fingerprint=fingerprint,
        evidence_refs_json=json.dumps(evidence_refs, ensure_ascii=False),
        field_pairs_json=json.dumps(field_pairs, ensure_ascii=False),
        affected_metrics_json=json.dumps(affected_metrics, ensure_ascii=False),
        ambiguous_candidates_json=json.dumps(ambiguities, ensure_ascii=False),
        clarifications_json=json.dumps(clarifications, ensure_ascii=False),
        created_by_user_id=actor.user.user_id,
        created_by_username=actor.user.username,
        created_at=ts,
        updated_at=ts,
    )
    if previous:
        proposal.current_revision += 1
        proposal.evidence_fingerprint = fingerprint
        proposal.evidence_refs_json = json.dumps(evidence_refs, ensure_ascii=False)
        proposal.updated_at = ts
    revision = DistillationRevision(
        revision_id=f"drev_{uuid4().hex[:12]}",
        proposal_id=proposal_id,
        project_id=project.project_id,
        revision=proposal.current_revision,
        manifest_sha256=manifest_sha256,
        manifest_version=manifest_version(prepared_files),
        base_c_commit=ctx["base_c_commit"],
        a_snapshot_ref=ctx["a_snapshot_ref"],
        b_snapshot_ref=ctx["b_snapshot_ref"],
        config_version=ctx["config_version"],
        base_commits_json=json.dumps(base_commits, sort_keys=True),
        files_json=json.dumps(prepared_files, ensure_ascii=False),
        evidence_refs_json=json.dumps(evidence_refs, ensure_ascii=False),
        evidence_items_json=json.dumps(evidence_items, ensure_ascii=False),
        evidence_sha256=evidence_sha256,
        pending_items_json=json.dumps(pending_items, ensure_ascii=False),
        conflicts_json=json.dumps(conflicts, ensure_ascii=False),
        impact_summary_json=json.dumps(impact_summary, ensure_ascii=False),
        field_pairs_json=json.dumps(field_pairs, ensure_ascii=False),
        ambiguous_candidates_json=json.dumps(ambiguities, ensure_ascii=False),
        clarifications_json=json.dumps(clarifications, ensure_ascii=False),
        decision_rationale=decision_rationale.strip(),
        summary_note=summary_note,
        edited_by_user_id=actor.user.user_id,
        edited_by_username=actor.user.username,
        created_at=ts,
    )
    session.add(proposal)
    session.flush()
    session.add(revision)
    _record_audit(
        session,
        action="distillation_draft_saved" if previous else "distillation_proposal_created",
        outcome="success",
        request_id=request_id,
        now=ts,
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=actor.session_id,
        reason_code=f"{proposal_id}:{source}",
    )
    session.flush()
    return _build_proposal_detail(session, proposal)


def create_distillation_proposal(
    engine: Engine,
    *,
    project_id: str,
    actor: SessionData,
    payload: CreateProposalRequest,
    request_id: str,
    now: datetime | None = None,
) -> DistillationProposalDetail:
    """Create a multi-file review proposal with frozen snapshots and evidence."""
    permission = "knowledge:assets" if payload.source == "manual" else "distill:manage"
    grants = require_permission(actor, permission, project_id=project_id)
    ts = _utc_now(now)
    with create_session_factory(engine).begin() as session:
        if payload.unassigned_metric:
            require_permission(actor, "distill:manage", project_id=project_id)
            if engine.dialect.name == "sqlite":
                session.execute(text("BEGIN IMMEDIATE"))
        if payload.evidence_base_sha256 and not payload.evidence_release_id:
            raise approved_evidence.stale()
        project = _require_zone_c_project(session, project_id, require_writable=True)
        if payload.evidence_release_id:
            payload.files = approved_evidence.release_files(session, project, actor, payload)
        if payload.unassigned_metric:
            session.refresh(project, with_for_update=True)
            return _unassigned(session, project, actor, payload, request_id, ts)
        if not payload.files:
            raise AppError(
                status_code=422, code="DISTILL_EMPTY_FILES", message="请选择文件或待归属指标"
            )
        if payload.topic_bindings:
            require_permission(actor, "distill:manage", project_id=project_id)
            require_permission(actor, "knowledge:assets", project_id=project_id)
        result = _register_draft(session, project, actor, payload, request_id, ts)
        if (
            not {"admin:platform", "distill:manage"}.intersection(grants)
            and "topic_evidence" in result.impact_summary
        ):
            # A writer can submit a topic without access to the restricted review ledger.
            result.impact_summary.pop("topic_evidence")
        return result


def _pending_definition(metric):
    data = metric.model_dump(exclude_none=True)
    if not data["knowledge_refs"]:
        del data["knowledge_refs"]
    return data


def _unassigned(session, project, actor, payload, request_id, ts):
    metric = _pending_definition(payload.unassigned_metric)
    ref = metric["ref"]
    if (
        project.project_type != "warehouse"
        or payload.files
        or payload.source != "manual"
        or payload.model_fields_set
        - {
            "title",
            "summary",
            "source",
            "decision_rationale",
            "unassigned_metric",
            "files",
            "evidence_refs",
            "evidence_items",
        }
        or not (
            any(s.strip() for s in payload.evidence_refs)
            or any(e.excerpt.strip() or (e.doc_id and e.version_id) for e in payload.evidence_items)
        )
        or any(e.target_ref and e.target_ref != ref for e in payload.evidence_items)
    ):
        raise AppError(
            status_code=422,
            code="INVALID_PENDING_METRIC",
            message="待归属本体提案须单独提交指标及证据",
        )
    try:
        check_scalars(metric)
    except Invalid as exc:
        raise AppError(status_code=422, code="INVALID_PENDING_METRIC", message=str(exc)) from exc
    _require_free_ref(session, project, ref)
    refs = list(dict.fromkeys(payload.evidence_refs))
    items = [dict(e.model_dump(), target_ref=ref) for e in payload.evidence_items]
    previous = None
    active = list(_active_metric_proposals(session, project.project_id, ref))
    if len(active) > 1:
        raise AppError(
            status_code=409,
            code="METRIC_REF_CONFLICT",
            message="多个活跃提案使用同一指标标识，请人工复核",
        )
    for proposal, rev, saved in active:
        if saved != metric:
            raise AppError(
                status_code=409,
                code="METRIC_REF_CONFLICT",
                message="拟用标识已有不同口径，请人工复核",
            )
        if json.loads(rev.files_json) or proposal.status == "approved":
            # A file-backed or approved revision is frozen. Never replace it with a fileless draft.
            return _build_proposal_detail(session, proposal)
        previous = proposal
        old_refs = json.loads(rev.evidence_refs_json)
        old_items = json.loads(rev.evidence_items_json)
        refs = list(dict.fromkeys(old_refs + refs))

        def identity(item):
            return {k: v for k, v in item.items() if k != "evidence_id"}

        items = old_items + [
            i for i in items if not any(identity(i) == identity(j) for j in old_items)
        ]
        if refs == old_refs and items == old_items:
            return _build_proposal_detail(session, proposal)
        break
    return _create_frozen_proposal_record(
        session,
        project=project,
        actor=actor,
        request_id=request_id,
        ts=ts,
        source="manual",
        title=payload.title,
        summary="待归属本体 · " + ref,
        prepared_files=[],
        base_commits={},
        manifest_sha256=manifest_digest([]),
        impact_summary={"unassigned_metric": metric, "affected_metrics": [ref]},
        evidence_refs=refs,
        evidence_items=items,
        pending_items=[
            PendingVerificationItemInput(target_ref=ref, description="待归属本体").model_dump()
        ],
        conflicts=[],
        field_pairs=[],
        ambiguities=[],
        clarifications={},
        decision_rationale=payload.decision_rationale.strip(),
        previous=previous,
    )


def _active_metric_proposals(session, pid, ref):
    from semantica_agent.modules.semantics.validator import load_strict_yaml

    p, r = DistillationProposal, DistillationRevision
    candidates = (
        select(p, r)
        .join(
            r,
            (r.project_id == p.project_id)
            & (r.proposal_id == p.proposal_id)
            & (r.revision == p.current_revision),
        )
        .where(
            p.project_id == pid,
            p.status.in_(["pending_review", "approved"]),
            p.committed_sha.is_(None),
            r.impact_summary_json.contains(ref, autoescape=True),
        )
        .order_by(p.created_at, p.proposal_id)
    )
    for proposal, rev in session.execute(candidates):
        impact = verify_review_evidence(rev)
        saved = impact.get("unassigned_metric")
        if saved and saved["ref"] == ref:
            yield proposal, rev, saved
            continue
        # Unchanged siblings in another ontology edit do not reserve the ref.
        if not any(
            c["ref"] == ref and c["change"] != "removed" for c in impact.get("changed_keys", [])
        ):
            continue
        frozen, _ = reviewed_files(rev)
        pending = (
            m
            for f in frozen
            if f["file_path"].startswith("ontology/")
            for m in ontology_data(load_strict_yaml(f["yaml_content"])).get("pending_metrics", [])
            if m["ref"] == ref
        )
        match = next(pending, None)
        yield (
            proposal,
            rev,
            _pending_definition(PendingMetric.model_validate(match)) if match else None,
        )


def _require_free_ref(session, project, ref, *, binding_proposal=None):
    docs = {
        p: f.structured_doc
        for p, f in _load_baseline_file_records(session, project.project_id).items()
    }
    if ref in build_assets(docs, include_yaml=False) or (
        binding_proposal
        and any(
            p.proposal_id != binding_proposal
            for p, _, _ in _active_metric_proposals(session, project.project_id, ref)
        )
    ):
        raise AppError(
            status_code=409, code="METRIC_REF_CONFLICT", message="指标标识已被占用，请人工消解"
        )
    return docs


def _check_active_metric_conflicts(
    session: Session,
    project_id: str,
    impact_summary: dict[str, Any],
    *,
    exclude_proposal: str | None = None,
) -> None:
    for entry in impact_summary.get("changed_keys", []):
        if (
            entry.get("kind") not in {"metric", "pending_metric"}
            or entry.get("change") == "removed"
        ):
            continue
        ref = entry["ref"]
        for active_prop, _, saved in _active_metric_proposals(session, project_id, ref):
            if active_prop.proposal_id != exclude_proposal and (
                entry.get("change") == "added" or saved is not None
            ):
                raise AppError(
                    status_code=409,
                    code="METRIC_REF_CONFLICT",
                    message="指标标识已被活跃提案占用，请人工消解",
                )


def _expansion_requirements(impact):
    for candidate in impact.get("pending_expansions", []):
        item = PendingVerificationItemInput(
            target_ref=candidate["ref"], description=candidate["reason"]
        )
        yield dict(item.model_dump(), depends_on_metrics=candidate["depends_on_metrics"])


def _register_draft(session, project, actor, payload, request_id, ts):
    """Register a validated draft in the caller's existing transaction."""
    if payload.source == "b_zone_alignment" and project.project_type == "knowledge_only":
        raise AppError(
            status_code=422,
            code="PROJECT_NO_WAREHOUSE_ZONE",
            message="Pure knowledge projects cannot submit b_zone_alignment proposals",
        )

    prepared_files, base_commits, manifest_sha256, impact_summary = _validate_and_prepare_files(
        session=session,
        project=project,
        manual=payload.source == "manual",
        draft=True,
        actor=actor,
        file_inputs=payload.files,
    )
    if project.project_type == "warehouse":
        impact_summary["evidence_parents"] = approved_evidence.parents(
            session, project, prepared_files
        )
        if payload.source == "manual" or not impact_summary["changed_keys"]:
            head = project.git_head
            actor = lock_revision_actor(session, project.project_id, actor, "knowledge:assets")
            require_permission(actor, "knowledge:assets", project_id=project.project_id)
            session.refresh(project)
            _require_zone_c_project(session, project.project_id, require_writable=True)
            if project.git_head != head:
                raise approved_evidence.stale()
            if payload.evidence_release_id:
                approved_evidence.check_release(session, project, payload)
            if payload.topic_bindings or payload.evidence_release_id:
                require_permission(actor, "distill:manage", project_id=project.project_id)
            approved_evidence.check_parents(session, project, prepared_files, impact_summary)
    freeze_topics(
        session, project.project_id, prepared_files, impact_summary, payload.topic_bindings, 1
    )
    items = [ev.model_dump() for ev in payload.evidence_items]
    duplicate = approved_evidence.freeze(
        session,
        project,
        actor,
        prepared_files,
        impact_summary,
        items,
        payload.evidence_refs,
        payload.conflicts,
        payload.topic_bindings,
    )
    if duplicate:
        return _build_proposal_detail(session, duplicate)
    if payload.evidence_release_id and not impact_summary.get("evidence_only"):
        raise approved_evidence.stale()
    _check_active_metric_conflicts(session, project.project_id, impact_summary)
    if (
        payload.preview_manifest_sha256 is not None
        and payload.preview_manifest_sha256 != manifest_sha256
    ):
        raise AppError(
            status_code=409,
            code="SEMANTIC_BASE_COMMIT_CONFLICT",
            message="预览基准已变化，请核对后重新预览",
        )
    field_pairs = [fp.model_dump() for fp in payload.field_pairs]
    ambiguities, clarifications, _unresolved = _normalize_ambiguities_and_clarifications(
        raw_ambiguities=list(payload.ambiguous_candidates),
        raw_clarifications=payload.clarifications,
    )
    return _create_frozen_proposal_record(
        session,
        project=project,
        actor=actor,
        request_id=request_id,
        ts=ts,
        source=payload.source,
        title=payload.title,
        summary=payload.summary,
        prepared_files=prepared_files,
        base_commits=base_commits,
        manifest_sha256=manifest_sha256,
        impact_summary=impact_summary,
        evidence_refs=list(payload.evidence_refs),
        evidence_items=items,
        pending_items=[pi.model_dump() for pi in payload.pending_items]
        + list(_expansion_requirements(impact_summary)),
        conflicts=[cf.model_dump() for cf in payload.conflicts],
        field_pairs=field_pairs,
        ambiguities=ambiguities,
        clarifications=clarifications,
        decision_rationale=payload.decision_rationale,
    )


def _require_reconciled(engine, project, proposal, git_root):
    if proposal.commit_status == "evidence_only":
        raise approved_evidence.stale()
    if proposal.status != "approved" or proposal.committed_at:
        return
    repo = _resolve_git_adapter(engine, project, zone_c_git_root=git_root)
    if repo.get_head_sha() != (project.git_head or None):
        raise AppError(
            status_code=409,
            code="COMMIT_RECONCILE_REQUIRED",
            message="请先核对 Git 提交并完成补记，再重提修订",
        )


def _supersede_commit(session, project_id, proposal_id, prior_rev_num, ts):
    prior_run = session.scalar(
        select(ZoneCCommitRun).where(
            ZoneCCommitRun.project_id == project_id,
            ZoneCCommitRun.proposal_id == proposal_id,
            ZoneCCommitRun.revision == prior_rev_num,
        )
    )
    if prior_run is not None and prior_run.status != "committed":
        prior_run.status = "superseded"
        prior_run.error_code = "PROPOSAL_REOPENED"
        prior_run.error_message = "Revision superseded before commit execution"
        prior_run.updated_at = ts

    reopen_dedupe = f"zone_c_commit:{proposal_id}:rev{prior_rev_num}"
    pending_commit_jobs = list(
        session.scalars(
            select(BackgroundJob).where(
                BackgroundJob.project_id == project_id,
                BackgroundJob.kind == "zone_c_commit",
                BackgroundJob.dedupe_key == reopen_dedupe,
                BackgroundJob.state.in_(
                    ("pending_dispatch", "queued", "running", "needs_reconcile")
                ),
            )
        ).all()
    )
    for pjob in pending_commit_jobs:
        pjob.state = "failed"
        pjob.lease_token = None
        pjob.lease_until = None
        pjob.error_code = "PROPOSAL_REOPENED"
        pjob.error_message = "Revision superseded before commit execution"
        pjob.updated_at = ts


def patch_distillation_draft(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    actor: SessionData,
    payload: PatchDraftRequest,
    reset: bool = False,
    settings=None,
    request_id: str,
    zone_c_git_root: Path | None = None,
    now: datetime | None = None,
) -> DistillationProposalDetail:
    """Save edited files or frozen evidence/conflicts, bumping revision & invalidating approval."""
    require_permission(actor, "distill:manage", project_id=project_id)
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        proposal = session.scalar(
            select(DistillationProposal).where(
                DistillationProposal.proposal_id == proposal_id,
                DistillationProposal.project_id == project_id,
            )
        )
        if proposal is None:
            raise AppError(
                status_code=404,
                code="DISTILL_PROPOSAL_NOT_FOUND",
                message="Distillation proposal not found",
            )
        if proposal.current_revision != payload.expected_revision:
            raise AppError(
                status_code=409,
                code="REVISION_CONFLICT",
                message=(
                    f"Expected revision {payload.expected_revision}, "
                    f"but current revision is {proposal.current_revision}"
                ),
            )

        current_rev = session.scalar(
            select(DistillationRevision).where(
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == proposal.current_revision,
            )
        )
        if current_rev is None:
            raise AppError(
                status_code=404,
                code="DISTILL_REVISION_NOT_FOUND",
                message="Current proposal revision not found",
            )

        current_impact = verify_review_evidence(current_rev)
        originals, bases = reviewed_files(current_rev)
        ontology_bases = {path: sha for path, sha in bases.items() if path.startswith("ontology/")}
        if ontology_bases:
            live = dict(
                session.execute(
                    select(ZoneCFile.file_path, ZoneCFile.commit_sha).where(
                        ZoneCFile.project_id == project_id, ZoneCFile.file_path.in_(ontology_bases)
                    )
                ).all()
            )
            for path, expected in ontology_bases.items():
                if live.get(path) != expected:
                    raise AppError(
                        status_code=409,
                        code="BASE_COMMIT_STALE",
                        message="所属本体已变化，请重载复核",
                        data={
                            "current": {
                                "base_commit": project.git_head,
                                "file_path": path,
                                "file_commit": live.get(path),
                            }
                        },
                    )
        from .synthesis_preview import advance_review, current_runs

        if proposal.status != "pending_review" and current_runs(session, proposal, lock=False):
            raise AppError(
                status_code=409, code="DISTILL_PROPOSAL_NOT_PENDING", message="请先重开审校"
            )
        preview_id = payload.preview_id
        if preview_id or reset:
            if proposal.status != "pending_review":
                raise AppError(
                    status_code=409, code="DISTILL_PROPOSAL_NOT_PENDING", message="仅可修改待审稿"
                )
            if preview_id:
                from .regeneration import validate_preview

                if payload.model_fields_set - {"preview_id", "expected_revision"}:
                    raise AppError(
                        status_code=422, code="INVALID_PREVIEW", message="采纳时不能另附改动"
                    )
                require_permission(actor, "ask:chat", project_id=project_id)
                from .synthesis_locks import prepare

                prepare(session, project_id, {proposal_id}, preview=True)
                payload = validate_preview(
                    session,
                    project,
                    proposal,
                    current_rev,
                    preview_id,
                    user_id=actor.user.user_id,
                    settings=settings,
                )
            else:
                from .batch import initial_draft

                payload = initial_draft(session, proposal, current_rev)

        unassigned = current_impact.get("unassigned_metric")
        if unassigned or payload.ontology_path:
            path = payload.ontology_path
            if (
                not unassigned
                or not path
                or not path.startswith("ontology/")
                or payload.model_fields_set - {"ontology_path", "expected_revision", "summary_note"}
            ):
                raise AppError(
                    status_code=422,
                    code="ONTOLOGY_REQUIRED",
                    message="请选择归属本体，保留原提案口径与证据",
                )
            docs = _require_free_ref(
                session, project, unassigned["ref"], binding_proposal=proposal_id
            )
            if path not in docs:
                raise AppError(status_code=422, code="ONTOLOGY_REQUIRED", message="归属本体不存在")
            doc = docs[path]
            doc.setdefault("annotations", {}).setdefault(
                "semantica", {"schema_version": 1}
            ).setdefault("pending_metrics", []).append(unassigned)
            payload.files = [FileChangeInput(file_path=path, structured_doc=doc)]
        if current_impact.get("review_only_blocker"):
            if payload.files is not None:
                raise AppError(
                    status_code=409,
                    code="DISTILL_REVIEW_ONLY_BLOCKED",
                    message="只审阻断提案不支持直接附加提交文件，请补齐依据或驳回后重建",
                )
            prepared_files, base_commits = [], {}
            manifest_sha256, impact_summary = manifest_digest([]), dict(current_impact)
        elif payload.files is not None:
            if proposal.source == "manual":
                require_permission(actor, "knowledge:assets", project_id=project_id)
            if not payload.files:
                raise AppError(
                    status_code=422,
                    code="DISTILL_EMPTY_FILES",
                    message="Revision must include at least one file change",
                )
            prepared_files, base_commits, manifest_sha256, impact_summary = (
                _validate_and_prepare_files(
                    session=session,
                    project=project,
                    manual=proposal.source == "manual",
                    draft=True,
                    actor=actor,
                    file_inputs=payload.files,
                )
            )
            _check_active_metric_conflicts(
                session, project.project_id, impact_summary, exclude_proposal=proposal_id
            )
        else:
            existing_files_raw = _parse_json_list(current_rev.files_json)
            prepared_files, base_commits, manifest_sha256, impact_summary = (
                _validate_and_prepare_files(
                    session=session,
                    project=project,
                    manual=proposal.source == "manual",
                    draft=True,
                    actor=actor,
                    file_inputs=[
                        FileChangeInput(
                            file_path=f["file_path"],
                            operation=f.get("operation", "update"),
                            yaml_content=f["yaml_content"],
                        )
                        for f in existing_files_raw
                        if isinstance(f, dict)
                    ],
                )
            )

        if (
            payload.preview_manifest_sha256 is not None
            and manifest_sha256 != payload.preview_manifest_sha256
        ):
            raise AppError(
                status_code=409, code="BASE_COMMIT_STALE", message="预览所用文件已变化，请重新核对"
            )
        for original in originals:
            if scenario_ref := original.get("scenario_ref"):
                from semantica_agent.modules.semantics.scenario_drafts import require_local_edit

                path = original["file_path"]
                target = next((f for f in prepared_files if f["file_path"] == path), None)
                if not target or target["base_commit"] != original["base_commit"]:
                    raise AppError(
                        status_code=409,
                        code="BASE_COMMIT_STALE",
                        message="所属本体已变化，请重载复核",
                        data={"current": {"base_commit": project.git_head}},
                    )
                draft = session.get(ZoneCDraft, proposal.linked_draft_id)
                require_local_edit(
                    _load_baseline_file_records(session, project_id)[path].structured_doc,
                    target["structured_doc"],
                    scenario_ref,
                    draft.operation,
                )
                target["scenario_ref"] = scenario_ref
        if payload.topic_bindings:
            require_permission(actor, "knowledge:assets", project_id=project_id)
        if project.project_type == "warehouse" and prepared_files:
            impact_summary["evidence_parents"] = approved_evidence.parents(
                session, project, prepared_files
            )
        freeze_topics(
            session,
            project_id,
            prepared_files,
            impact_summary,
            payload.topic_bindings,
            proposal.current_revision + 1,
            current_rev,
        )
        old_refs = _revision_evidence_refs(current_rev, proposal)
        old_items = [
            x for x in _parse_json_list(current_rev.evidence_items_json) if isinstance(x, dict)
        ]
        old_conflicts = [
            x for x in _parse_json_list(current_rev.conflicts_json) if isinstance(x, dict)
        ]
        ev_refs = list(payload.evidence_refs) if payload.evidence_refs is not None else old_refs
        ev_items = (
            [ev.model_dump() for ev in payload.evidence_items]
            if payload.evidence_items is not None
            else old_items
        )
        pending_items = (
            [pi.model_dump() for pi in payload.pending_items]
            if payload.pending_items is not None
            else [
                x for x in _parse_json_list(current_rev.pending_items_json) if isinstance(x, dict)
            ]
        )
        conflicts = (
            [cf.model_dump() for cf in payload.conflicts]
            if payload.conflicts is not None
            else old_conflicts
        )
        from .batch import preserve_requirements

        # Only the server writes depends_on_metrics. Preserve prior obligations
        # for the revision check, then replace them with this tree's findings.
        generated = {
            item["item_id"]: item
            for item in json.loads(current_rev.pending_items_json)
            if "depends_on_metrics" in item
        }
        pending_items = [item for item in pending_items if item["item_id"] not in generated]
        if unassigned:
            for item in pending_items:
                item.update(status="RESOLVED", resolution_note=payload.ontology_path)
            payload.summary = "待绑定，不能取数 · " + unassigned["ref"]
        preserve_requirements(current_rev, [*pending_items, *generated.values()], conflicts)
        pending_items.extend(_expansion_requirements(impact_summary))
        rationale = (
            payload.decision_rationale.strip()
            if payload.decision_rationale is not None
            else (current_rev.decision_rationale or "")
        )

        merged_clarifications = {} if reset else _revision_clarifications(current_rev, proposal)
        if payload.clarifications is not None:
            merged_clarifications = {**merged_clarifications, **payload.clarifications}
        ambiguities, clean_clarifications, _unresolved = _normalize_ambiguities_and_clarifications(
            raw_ambiguities=_revision_ambiguities(current_rev, proposal),
            raw_clarifications={str(k): str(v) for k, v in merged_clarifications.items()},
        )
        field_pairs = (
            [fp.model_dump() for fp in payload.field_pairs]
            if payload.field_pairs is not None
            else _revision_field_pairs(current_rev, proposal)
        )

        # Validate independent edits concurrently. Claim only the state that was reviewed.
        from .synthesis_locks import prepare

        if not preview_id and proposal.source != "manual":
            prepare(
                session,
                project_id,
                {proposal_id},
                documents={doc for doc, _ in _zone_a_anchors(ev_refs, ev_items, conflicts)},
            )
        before = (project.git_head, proposal.status, proposal.committed_at)
        actor = lock_revision_actor(session, project_id, actor, "distill:manage")
        session.refresh(project)
        session.refresh(proposal, with_for_update=True)
        if (
            (proposal.source == "manual" and payload.files is not None)
            or payload.topic_bindings
            or payload.evidence_items is not None
            or current_impact.get("evidence_only")
        ):
            require_permission(actor, "knowledge:assets", project_id=project_id)
        if current_impact.get("evidence_only"):
            orig_bases = {f["file_path"]: f.get("base_commit") for f in originals}
            live_bases = {
                f.file_path: f.commit_sha
                for f in session.scalars(
                    select(ZoneCFile).where(
                        ZoneCFile.project_id == project_id,
                        ZoneCFile.file_path.in_(orig_bases),
                    )
                )
            }
            if (
                live_bases != orig_bases
                or {f["file_path"]: f.get("base_commit") for f in prepared_files} != orig_bases
            ):
                raise approved_evidence.stale()
        approved_evidence.check_parents(session, project, originals, current_impact)
        approved_evidence.check_parents(session, project, prepared_files, impact_summary)
        _require_zone_c_project(session, project_id, require_writable=True)
        if proposal.current_revision != payload.expected_revision or before != (
            project.git_head,
            proposal.status,
            proposal.committed_at,
        ):
            raise AppError(
                status_code=409, code="REVISION_CONFLICT", message="审校状态已变化，请刷新修订"
            )
        if approved_evidence.freeze(
            session,
            project,
            actor,
            prepared_files,
            impact_summary,
            ev_items,
            ev_refs,
            conflicts,
            payload.topic_bindings,
        ):
            raise approved_evidence.stale()
        if (
            current_impact.get("evidence_only")
            and payload.files is None
            and not impact_summary.get("evidence_only")
        ):
            raise approved_evidence.stale()
        if preview_id:
            require_permission(actor, "ask:chat", project_id=project_id)
            if payload != validate_preview(
                session,
                project,
                proposal,
                current_rev,
                preview_id,
                user_id=actor.user.user_id,
                settings=settings,
                adopt=True,
            ):
                raise AppError(status_code=409, code="INVALID_PREVIEW", message="预览来源已变化")
        _require_reconciled(engine, project, proposal, zone_c_git_root)
        ctx = _resolve_frozen_project_context(session, project)
        # Editing a rationale or re-sending the same anchors must not refresh their snapshot.
        anchors = _zone_a_anchors(ev_refs, ev_items, conflicts)
        synthesis = bool(preview_id and preview_id.startswith("synth_"))
        if (
            not synthesis
            and anchors
            and anchors == _zone_a_anchors(old_refs, old_items, old_conflicts)
        ):
            ctx["a_snapshot_ref"] = current_rev.a_snapshot_ref
        evidence_sha256 = _compute_evidence_sha256(
            impact_summary=impact_summary,
            base_c_commit=ctx["base_c_commit"],
            a_snapshot_ref=ctx["a_snapshot_ref"],
            b_snapshot_ref=ctx["b_snapshot_ref"],
            config_version=ctx["config_version"],
            evidence_refs=ev_refs,
            evidence_items=ev_items,
            pending_items=pending_items,
            conflicts=conflicts,
            field_pairs=field_pairs,
            ambiguous_candidates=ambiguities,
            clarifications=clean_clarifications,
            decision_rationale=rationale,
        )

        refresh_run = None
        if not synthesis:
            refresh_run = advance_review(session, proposal, proposal.current_revision)
        next_revision = proposal.current_revision + 1
        affected_metrics = list(impact_summary.get("affected_metrics") or [])

        # Claim the revision before inserting it. Another editor can finish during validation.
        claimed = session.execute(
            update(DistillationProposal)
            .where(
                DistillationProposal.project_id == project_id,
                DistillationProposal.proposal_id == proposal_id,
                DistillationProposal.current_revision == payload.expected_revision,
            )
            .values(current_revision=next_revision)
        )
        if claimed.rowcount != 1:
            raise AppError(
                status_code=409,
                code="REVISION_CONFLICT",
                message=f"Revision {payload.expected_revision} was superseded while saving",
            )

        if proposal.commit_job_id:
            _supersede_commit(session, project_id, proposal_id, payload.expected_revision, ts)
        proposal.status = "pending_review"
        proposal.approved_revision = None
        proposal.approved_by_user_id = None
        proposal.approved_by_username = None
        proposal.approved_at = None
        proposal.rejected_revision = None
        proposal.rejected_by_user_id = None
        proposal.rejected_by_username = None
        proposal.rejected_reason = None
        proposal.rejected_at = None
        proposal.committed_sha = None
        proposal.committed_at = None
        proposal.committed_revision = None
        proposal.build_job_id = None
        proposal.commit_status = None
        proposal.commit_job_id = None
        proposal.commit_error_code = None
        proposal.commit_error_message = None
        proposal.commit_conflict_json = None
        if payload.title is not None:
            proposal.title = payload.title.strip()
        if payload.summary is not None:
            proposal.summary = payload.summary.strip()
        proposal.evidence_refs_json = json.dumps(ev_refs, ensure_ascii=False)
        proposal.affected_metrics_json = json.dumps(affected_metrics, ensure_ascii=False)
        proposal.field_pairs_json = json.dumps(field_pairs, ensure_ascii=False)
        proposal.ambiguous_candidates_json = json.dumps(ambiguities, ensure_ascii=False)
        proposal.clarifications_json = json.dumps(clean_clarifications, ensure_ascii=False)
        proposal.evidence_fingerprint = _compute_evidence_fingerprint(
            source=proposal.source,
            evidence_refs=ev_refs,
            field_pairs=[x for x in field_pairs if isinstance(x, dict)],
            manifest_sha256=manifest_sha256,
            evidence_sha256=evidence_sha256,
        )
        proposal.updated_at = ts

        new_rev = DistillationRevision(
            revision_id=f"drev_{uuid4().hex[:12]}",
            proposal_id=proposal_id,
            project_id=project_id,
            revision=next_revision,
            manifest_sha256=manifest_sha256,
            manifest_version=manifest_version(prepared_files),
            base_c_commit=ctx["base_c_commit"],
            a_snapshot_ref=ctx["a_snapshot_ref"],
            b_snapshot_ref=ctx["b_snapshot_ref"],
            config_version=ctx["config_version"],
            base_commits_json=json.dumps(base_commits, sort_keys=True),
            files_json=json.dumps(prepared_files, ensure_ascii=False),
            evidence_refs_json=json.dumps(ev_refs, ensure_ascii=False),
            evidence_items_json=json.dumps(ev_items, ensure_ascii=False),
            evidence_sha256=evidence_sha256,
            pending_items_json=json.dumps(pending_items, ensure_ascii=False),
            conflicts_json=json.dumps(conflicts, ensure_ascii=False),
            impact_summary_json=json.dumps(impact_summary, ensure_ascii=False),
            field_pairs_json=json.dumps(field_pairs, ensure_ascii=False),
            ambiguous_candidates_json=json.dumps(ambiguities, ensure_ascii=False),
            clarifications_json=json.dumps(clean_clarifications, ensure_ascii=False),
            decision_rationale=rationale,
            summary_note=payload.summary_note.strip() or f"Draft edited at rev {next_revision}",
            edited_by_user_id=actor.user.user_id,
            edited_by_username=actor.user.username,
            created_at=ts,
        )
        session.add(new_rev)
        if refresh_run:
            from .synthesis_preview import rebase_preview

            session.flush()
            rebase_preview(session, refresh_run, settings, actor.user.user_id)

        if proposal.linked_draft_id:
            linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
            if linked_draft is not None:
                linked_draft.revision = next_revision
                if len(prepared_files) == 1:
                    f0 = prepared_files[0]
                    linked_draft.file_path = f0["file_path"]
                    if not f0.get("scenario_ref"):
                        linked_draft.operation = f0["operation"]
                        linked_draft.layer = f0["layer"]
                    linked_draft.base_commit = f0["base_commit"]
                    linked_draft.template_version = f0["template_version"]
                    linked_draft.yaml_content = f0["yaml_content"]
                    linked_draft.content_sha256 = f0["content_sha256"]
                    linked_draft.diff_text = f0["diff_text"]
                    linked_draft.status = "pending_review"
                else:
                    # Single-file draft expanded into multi-file revision cannot use single PUT.
                    linked_draft.status = "superseded_by_multifile"
                linked_draft.updated_at = ts

        _record_audit(
            session,
            action="distillation_draft_saved",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{project_id}:{proposal_id}:rev{next_revision}",
        )
        session.commit()
        return _build_proposal_detail(session, proposal)


def check_origin(session, project, proposal, actor):
    project_id = project.project_id
    proposal_id = proposal.proposal_id
    if proposal.source == "b_zone_alignment":
        from .alignment import check_alignment

        check_alignment(session, project, proposal_id, actor)
    if proposal.source in {"correction", "gaps", "conversation", "coldstart"}:
        from .feedback import PREFIXES, Feedback, check_scan_sources

        initial_refs = session.scalar(
            select(DistillationRevision.evidence_refs_json).where(
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == 1,
            )
        )
        refs = _parse_json_list(initial_refs)
        if proposal.source in {"conversation", "coldstart"}:
            if (
                len(refs) != 1
                or not isinstance(refs[0], str)
                or not refs[0].startswith(PREFIXES[proposal.source])
                or not (origin := session.get(Feedback, refs[0]))
                or origin.channel != proposal.source
                or origin.project_id != project_id
            ):
                raise AppError(
                    status_code=409,
                    code="FEEDBACK_CHANGED",
                    message="无法确认扫描来源，请重新核对",
                )
        from semantica_agent.modules.builds.usecases import current_id

        from .synthesis_preview import current_runs

        runs = current_runs(session, proposal, lock=False)
        reanalyzed = bool(
            runs
            and all(
                r.previous_id and r.frozen.get("release_id") == current_id(session, project_id)
                for r in runs
            )
        )
        for ref in refs:
            if isinstance(ref, str) and ref.startswith(tuple(PREFIXES.values())):
                source = session.get(Feedback, ref)
                if source:
                    check_scan_sources(session, source, require_current=not reanalyzed)
                if source and (
                    source.project_id != project_id or source.details["proposal_id"] != proposal_id
                ):
                    raise AppError(
                        status_code=409,
                        code="FEEDBACK_CHANGED",
                        message="已收到新反馈，请审阅最新候选",
                    )


def _recheck_dependencies(session, project, proposal, actor, current_rev, reviewed, raw_files):
    project_id = project.project_id
    live_ctx = _resolve_frozen_project_context(session, project)
    ev_refs = _revision_evidence_refs(current_rev, proposal)
    ev_items = json.loads(current_rev.evidence_items_json)
    conflicts = json.loads(current_rev.conflicts_json)
    _require_fresh_zone_a_evidence(
        session,
        project_id,
        current_rev,
        ev_refs,
        ev_items,
        conflicts,
    )

    # Re-verify full-tree overlay right before recording approval.
    from semantica_agent.modules.semantics.batch_validator import (
        matches_review,
        needs_b_snapshot,
    )

    if (
        needs_b_snapshot(reviewed) or any(f.get("layer") == "mapping" for f in raw_files)
    ) and live_ctx["b_snapshot_ref"] != current_rev.b_snapshot_ref:
        raise AppError(
            status_code=409,
            code="MAPPING_VERSION_STALE",
            message="B1 快照已变化，请更新关联依据后再审批",
        )
    _, _, manifest, live_impact = _validate_and_prepare_files(
        session=session,
        project=project,
        manual=proposal.source == "manual",
        actor=actor,
        file_inputs=[
            FileChangeInput(
                file_path=f["file_path"],
                operation=f.get("operation", "update"),
                yaml_content=f["yaml_content"],
            )
            for f in raw_files
        ],
    )

    approved_evidence.check_parents(session, project, raw_files, reviewed)
    if reviewed.get("evidence_only"):
        approved_evidence.check_base(project, actor, current_rev, reviewed)
        reviewed = {
            k: v
            for k, v in reviewed.items()
            if k not in {"evidence_only", "evidence_changes", "evidence_parents"}
        }
    if manifest != current_rev.manifest_sha256 or not matches_review(reviewed, live_impact):
        raise AppError(
            status_code=409,
            code="BASE_COMMIT_STALE",
            message="文件、关联依赖或影响范围已变化，请重新审校",
        )
    from semantica_agent.modules.semantics.join_proofs import require_join_reports
    from semantica_agent.modules.semantics.ledger import require_promotions

    require_promotions(session, project, raw_files, current_rev.b_snapshot_ref, reviewed)
    require_join_reports(session, project, raw_files, current_rev.b_snapshot_ref)


def _decide_in_session(
    session: Session,
    *,
    project,
    actor: SessionData,
    proposal_id: str,
    payload: DecideProposalRequest,
    request_id: str,
    ts: datetime,
    settings=None,
    auto_policy=False,
) -> DistillationProposal:
    project_id = project.project_id
    proposal = session.scalar(
        select(DistillationProposal)
        .with_for_update()
        .execution_options(populate_existing=True)
        .where(
            DistillationProposal.proposal_id == proposal_id,
            DistillationProposal.project_id == project_id,
        )
    )
    if proposal is None:
        raise AppError(
            status_code=404,
            code="DISTILL_PROPOSAL_NOT_FOUND",
            message="Distillation proposal not found",
        )
    if proposal.current_revision != payload.expected_revision:
        raise AppError(
            status_code=409,
            code="REVISION_CONFLICT",
            message=(
                f"Expected revision {payload.expected_revision}, "
                f"but current revision is {proposal.current_revision}"
            ),
        )
    if proposal.status != "pending_review":
        raise AppError(
            status_code=409,
            code="DISTILL_PROPOSAL_NOT_PENDING",
            message=f"Proposal is currently '{proposal.status}' and must be pending_review",
        )

    current_rev = session.scalar(
        select(DistillationRevision).where(
            DistillationRevision.proposal_id == proposal_id,
            DistillationRevision.revision == proposal.current_revision,
        )
    )
    if current_rev is None:
        raise AppError(
            status_code=404,
            code="DISTILL_REVISION_NOT_FOUND",
            message="Current proposal revision not found",
        )

    if (
        payload.expected_manifest_sha256 is not None
        and payload.expected_manifest_sha256 != current_rev.manifest_sha256
    ):
        raise AppError(
            status_code=409,
            code="MANIFEST_HASH_MISMATCH",
            message="Manifest hash mismatch: draft files or format differ from current rev",
        )
    if (
        payload.expected_evidence_sha256 is not None
        and payload.expected_evidence_sha256 != current_rev.evidence_sha256
    ):
        raise AppError(
            status_code=409,
            code="EVIDENCE_HASH_MISMATCH",
            message="Evidence hash mismatch: frozen evidence changed since review loaded",
        )

    if payload.action == "approve":
        from .evidence_ledger import require_reviewed

        if not current_rev.base_c_commit or not current_rev.evidence_sha256:
            raise AppError(
                status_code=409,
                code="BASELINE_REAPPROVAL_REQUIRED",
                message=(
                    "Historical revision lacks verifiable frozen baseline; "
                    "save a new revision and re-review"
                ),
            )

        try:
            reviewed = verify_review_evidence(current_rev)
        except AppError:
            # A missing scan binding is more specific than a stale evidence digest.
            check_origin(session, project, proposal, actor)
            raise
        raw_files, recorded_base_commits = reviewed_files(current_rev)
        if reviewed.get("review_only_blocker") or (
            not raw_files and not reviewed.get("evidence_only")
        ):
            raise AppError(
                status_code=409,
                code="DISTILL_REVIEW_ONLY_BLOCKED",
                message="只审阻断提案不含可执行文件，禁止直接批准或提交",
            )
        require_reviewed(session, proposal, actor.user.user_id, settings)
        if any(f["file_path"].endswith(".md") for f in raw_files):
            if not auto_policy and payload.disclosure != "confirmed":
                raise AppError(
                    status_code=409,
                    code="TOPIC_DISCLOSURE_REQUIRED",
                    message="须确认专题可向项目知识读者披露，无法脱敏时请驳回",
                )
            verify_topics(session, current_rev, raw_files, reviewed, fresh=True)
            if not reviewed.get("changed_keys") and not reviewed.get("evidence_only"):
                raise AppError(
                    status_code=409, code="TOPIC_NO_CHANGE", message="无正文变更，无需提交"
                )
        if recorded_base_commits:
            current_files = {
                row.file_path: row.commit_sha
                for row in session.scalars(
                    select(ZoneCFile).where(
                        ZoneCFile.project_id == project_id,
                        ZoneCFile.file_path.in_(list(recorded_base_commits.keys())),
                    )
                ).all()
            }
            for path, recorded_sha in recorded_base_commits.items():
                live_sha = current_files.get(path)
                if live_sha != recorded_sha:
                    raise AppError(
                        status_code=409,
                        code="BASE_COMMIT_STALE",
                        data={
                            "current": {
                                "base_commit": project.git_head,
                                "file_commit": live_sha,
                            }
                        },
                        message=(
                            f"Base commit for '{path}' drifted from "
                            f"'{recorded_sha}' to '{live_sha}'"
                        ),
                    )

        ev_refs = _revision_evidence_refs(current_rev, proposal)
        ev_items = [
            x for x in _parse_json_list(current_rev.evidence_items_json) if isinstance(x, dict)
        ]
        pending_items = [
            x for x in _parse_json_list(current_rev.pending_items_json) if isinstance(x, dict)
        ]
        conflicts = [x for x in _parse_json_list(current_rev.conflicts_json) if isinstance(x, dict)]
        ambiguities = _revision_ambiguities(current_rev, proposal)
        clarifications = _revision_clarifications(current_rev, proposal)

        _, open_conf, unresolved_pend, unresolved_ambs, missing_ev = _compute_blocking_counts(
            source=proposal.source,
            evidence_refs=ev_refs,
            evidence_items=ev_items,
            pending_items=pending_items,
            conflicts=conflicts,
            ambiguities=ambiguities,
            clarifications=clarifications,
        )
        if open_conf > 0:
            raise AppError(
                status_code=409,
                code="DISTILL_CONFLICT_UNRESOLVED",
                message=("Open evidence conflicts must be resolved with rationale before approve"),
            )
        if unresolved_pend > 0:
            raise AppError(
                status_code=409,
                code="DISTILL_BLOCKING_ITEMS_UNRESOLVED",
                message=("Unresolved required verification items block approval until RESOLVED"),
            )
        if unresolved_ambs > 0:
            raise AppError(
                status_code=409,
                code="CLARIFICATION_REQUIRED",
                message=(
                    "Ambiguous alignment candidates must be clarified before "
                    "approving this proposal"
                ),
            )
        if missing_ev > 0:
            raise AppError(
                status_code=409,
                code="DISTILL_EVIDENCE_REQUIRED",
                message="Generated proposals require traceable evidence before approval",
            )

        check_origin(session, project, proposal, actor)
        if payload.expected_manifest_sha256 is None:
            raise AppError(
                status_code=422,
                code="DISTILL_MANIFEST_REQUIRED",
                message="Approval requires expected_manifest_sha256",
            )
        _recheck_dependencies(session, project, proposal, actor, current_rev, reviewed, raw_files)
        proposal.status = "approved"
        proposal.approved_revision = proposal.current_revision
        proposal.approved_by_user_id = actor.user.user_id
        proposal.approved_by_username = actor.user.username
        proposal.approved_at = ts

    if payload.action == "approve" and reviewed.get("evidence_only"):
        if not payload.expected_evidence_sha256:
            raise approved_evidence.stale()
        approved_evidence.enqueue(session, proposal, current_rev, ts)
        audit_action = "distillation_proposal_approved"
    elif payload.action == "approve":
        commit_dedupe = f"zone_c_commit:{proposal_id}:rev{proposal.current_revision}"
        existing_job = session.scalar(
            select(BackgroundJob).where(
                BackgroundJob.project_id == project_id,
                BackgroundJob.kind == "zone_c_commit",
                BackgroundJob.dedupe_key == commit_dedupe,
                BackgroundJob.state.in_(
                    ("pending_dispatch", "queued", "running", "needs_reconcile")
                ),
            )
        )
        if existing_job is None:
            job_id = f"job_{uuid4().hex[:12]}"
            session.add(
                BackgroundJob(
                    job_id=job_id,
                    project_id=project_id,
                    kind="zone_c_commit",
                    dedupe_key=commit_dedupe,
                    state="pending_dispatch",
                    attempt=0,
                    max_attempts=3,
                    idempotent=True,
                    lease_token=None,
                    lease_until=None,
                    user_id=actor.user.user_id,
                    input_version=current_rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
                    payload_json=json.dumps(
                        {
                            "project_id": project_id,
                            "proposal_id": proposal_id,
                            "revision": proposal.current_revision,
                            "manifest_sha256": current_rev.manifest_sha256,
                            "evidence_sha256": current_rev.evidence_sha256,
                            "base_c_commit": current_rev.base_c_commit,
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
            )
        else:
            job_id = existing_job.job_id

        existing_run = session.scalar(
            select(ZoneCCommitRun).where(
                ZoneCCommitRun.project_id == project_id,
                ZoneCCommitRun.proposal_id == proposal_id,
                ZoneCCommitRun.revision == proposal.current_revision,
            )
        )
        file_paths_json = json.dumps(
            [str(f.get("file_path", "")) for f in raw_files if isinstance(f, dict)],
            ensure_ascii=False,
        )
        commit_msg = (payload.comment.strip() or proposal.title)[:240]
        if existing_run is None:
            session.add(
                ZoneCCommitRun(
                    commit_run_id=f"zcr_{uuid4().hex[:12]}",
                    project_id=project_id,
                    proposal_id=proposal_id,
                    revision=proposal.current_revision,
                    status="queued",
                    commit_sha=None,
                    parent_commit_sha=None,
                    base_c_commit=current_rev.base_c_commit,
                    manifest_version=current_rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
                    manifest_sha256=current_rev.manifest_sha256,
                    evidence_sha256=current_rev.evidence_sha256,
                    file_paths_json=file_paths_json,
                    commit_message=commit_msg,
                    commit_job_id=job_id,
                    build_job_id=None,
                    recovered_from_git=False,
                    error_code=None,
                    error_message=None,
                    conflict_details_json=None,
                    committed_by_user_id=None,
                    committed_by_username=None,
                    created_at=ts,
                    updated_at=ts,
                    committed_at=None,
                )
            )
        elif existing_run.status != "committed":
            existing_run.status = "queued"
            existing_run.commit_job_id = job_id
            existing_run.commit_message = commit_msg
            existing_run.error_code = None
            existing_run.error_message = None
            existing_run.conflict_details_json = None
            existing_run.updated_at = ts

        proposal.commit_status = "queued"
        proposal.commit_job_id = job_id
        proposal.commit_error_code = None
        proposal.commit_error_message = None
        proposal.commit_conflict_json = None
        audit_action = "distillation_proposal_approved"
    else:
        if proposal.source == "b_zone_alignment" and not payload.comment.strip():
            raise AppError(
                status_code=422, code="REJECTION_REASON_REQUIRED", message="请填写对齐驳回理由"
            )
        proposal.status = "rejected"
        proposal.rejected_revision = proposal.current_revision
        proposal.rejected_by_user_id = actor.user.user_id
        proposal.rejected_by_username = actor.user.username
        proposal.rejected_reason = payload.comment.strip()
        proposal.rejected_at = ts
        audit_action = "distillation_proposal_rejected"

    proposal.updated_at = ts
    decision = DistillationDecision(
        decision_id=f"ddec_{uuid4().hex[:12]}",
        proposal_id=proposal_id,
        project_id=project_id,
        revision=proposal.current_revision,
        action=payload.action,
        reviewer_user_id=actor.user.user_id,
        reviewer_username=actor.user.username,
        comment=(
            (
                "按配置策略自动确认项目知识读者可见并自动通过。"
                if any(f["file_path"].endswith(".md") for f in raw_files)
                else "按配置策略自动通过。"
            )
            if auto_policy and payload.action == "approve"
            else (
                "已确认项目知识读者可见。"
                if payload.action == "approve" and payload.disclosure == "confirmed"
                else ""
            )
        )
        + payload.comment.strip(),
        manifest_sha256=current_rev.manifest_sha256,
        manifest_version=current_rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
        evidence_sha256=current_rev.evidence_sha256,
        base_c_commit=current_rev.base_c_commit,
        base_commits_json=current_rev.base_commits_json,
        created_at=ts,
    )
    session.add(decision)

    if proposal.linked_draft_id:
        linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
        if linked_draft is not None and linked_draft.status != "superseded_by_multifile":
            linked_draft.status = proposal.status
            linked_draft.updated_at = ts

    _record_audit(
        session,
        action=audit_action,
        outcome="success",
        request_id=request_id,
        now=ts,
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=actor.session_id,
        reason_code=f"{project_id}:{proposal_id}:rev{proposal.current_revision}"
        + (":auto" if auto_policy and payload.action == "approve" else ""),
    )
    return proposal


def _has_uncommitted_path_overlap(session, *, project_id, exclude_proposal_id, candidate_paths):
    revisions = session.execute(
        select(DistillationRevision.files_json)
        .join(
            DistillationProposal,
            (DistillationProposal.proposal_id == DistillationRevision.proposal_id)
            & (DistillationProposal.project_id == DistillationRevision.project_id),
        )
        .where(
            DistillationProposal.project_id == project_id,
            DistillationProposal.proposal_id != exclude_proposal_id,
            DistillationProposal.status == "approved",
            (
                DistillationProposal.commit_status.is_(None)
                | (DistillationProposal.commit_status != "evidence_only")
            ),
            (
                DistillationProposal.committed_sha.is_(None)
                | DistillationProposal.commit_status.in_(("queued", "running", "needs_reconcile"))
            ),
            DistillationRevision.revision == DistillationProposal.approved_revision,
        )
    )
    paths = set()
    for (files_json,) in revisions:
        paths.update(
            str(file.get("file_path", ""))
            for file in _parse_json_list(files_json)
            if isinstance(file, dict) and file.get("file_path")
        )
    runs = session.scalars(
        select(ZoneCCommitRun).where(
            ZoneCCommitRun.project_id == project_id,
            ZoneCCommitRun.proposal_id != exclude_proposal_id,
            ZoneCCommitRun.status.in_(("queued", "running", "needs_reconcile")),
        )
    )
    for run in runs:
        paths.update(str(path) for path in _parse_json_list(run.file_paths_json) if path)
    return bool(paths & candidate_paths)


def _maybe_auto_approve_in_session(
    session,
    *,
    project,
    actor,
    proposal_id,
    request_id,
    settings,
    ts,
):
    if settings is None or settings.distillation_require_manual_approval:
        return False
    from semantica_agent.semantic_audit.quarantine import blocks_auto_approval

    session.flush()
    proposal = session.scalar(
        select(DistillationProposal)
        .where(
            DistillationProposal.proposal_id == proposal_id,
            DistillationProposal.project_id == project.project_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    current_rev = (
        session.scalar(
            select(DistillationRevision).where(
                DistillationRevision.project_id == project.project_id,
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == proposal.current_revision,
            )
        )
        if proposal
        else None
    )
    if (
        proposal is None
        or proposal.status != "pending_review"
        or proposal.current_revision != 1
        or proposal.source == "manual"
        or current_rev is None
        or not current_rev.base_c_commit
        or not current_rev.evidence_sha256
    ):
        return False
    try:
        reviewed = verify_review_evidence(current_rev)
        raw_files, _ = reviewed_files(current_rev)
    except AppError:
        return False
    if (
        not raw_files
        or reviewed.get("review_only_blocker")
        or reviewed.get("unassigned_metric")
        or reviewed.get("evidence_only")
    ):
        return False
    ev_refs = _revision_evidence_refs(current_rev, proposal)
    ev_items = [x for x in _parse_json_list(current_rev.evidence_items_json) if isinstance(x, dict)]
    pending_items = [
        x for x in _parse_json_list(current_rev.pending_items_json) if isinstance(x, dict)
    ]
    conflicts = [x for x in _parse_json_list(current_rev.conflicts_json) if isinstance(x, dict)]
    if blocks_auto_approval(pending_items):
        return False
    ambiguities = _revision_ambiguities(current_rev, proposal)
    clarifications = _revision_clarifications(current_rev, proposal)
    total, _, _, _, _ = _compute_blocking_counts(
        source=proposal.source,
        evidence_refs=ev_refs,
        evidence_items=ev_items,
        pending_items=pending_items,
        conflicts=conflicts,
        ambiguities=ambiguities,
        clarifications=clarifications,
    )
    if (
        conflicts
        or ambiguities
        or any(str(item.get("status", "")).upper() != "RESOLVED" for item in pending_items)
        or total != 0
    ):
        return False
    candidate_paths = {
        str(file.get("file_path", ""))
        for file in raw_files
        if isinstance(file, dict) and file.get("file_path")
    }
    if not candidate_paths or _has_uncommitted_path_overlap(
        session,
        project_id=project.project_id,
        exclude_proposal_id=proposal_id,
        candidate_paths=candidate_paths,
    ):
        return False
    try:
        with session.begin_nested():
            from semantica_agent.modules.iam.usecases import resolve_job_actor

            fresh_actor = resolve_job_actor(
                session, user_id=actor.user.user_id, job_id=actor.session_id
            )
            require_permission(fresh_actor, "distill:manage", project_id=project.project_id)
            require_permission(fresh_actor, "knowledge:assets", project_id=project.project_id)
            decide_payload = DecideProposalRequest(
                action="approve",
                expected_revision=proposal.current_revision,
                expected_manifest_sha256=current_rev.manifest_sha256,
                expected_evidence_sha256=current_rev.evidence_sha256,
                comment="",
            )
            _decide_in_session(
                session,
                project=project,
                actor=fresh_actor,
                proposal_id=proposal_id,
                payload=decide_payload,
                request_id=request_id,
                ts=ts,
                settings=settings,
                auto_policy=True,
            )
            session.flush()
    except AppError as exc:
        if exc.status_code not in (403, 409, 422):
            raise
        session.refresh(proposal)
        return False
    return True


def decide_distillation_item(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    actor: SessionData,
    payload: DecideProposalRequest,
    request_id: str,
    now: datetime | None = None,
    settings=None,
) -> DistillationProposalDetail:
    require_permission(actor, "distill:manage", project_id=project_id)
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        from .synthesis_locks import prepare

        if payload.action == "approve":
            prepare(session, project_id, {proposal_id})
        actor = lock_revision_actor(session, project_id, actor, "distill:manage")
        project = _require_zone_c_project(session, project_id, require_writable=True)
        proposal = _decide_in_session(
            session,
            project=project,
            actor=actor,
            proposal_id=proposal_id,
            payload=payload,
            request_id=request_id,
            ts=ts,
            settings=settings,
            auto_policy=False,
        )
        session.commit()
        return _build_proposal_detail(session, proposal)


def reopen_distillation_item(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    actor: SessionData,
    payload: ReopenProposalRequest,
    request_id: str,
    settings=None,
    zone_c_git_root: Path | None = None,
    now: datetime | None = None,
) -> DistillationProposalDetail:
    """Reopen an approved/rejected proposal as revision + 1 in pending_review, keeping history."""
    require_permission(actor, "distill:manage", project_id=project_id)
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        from .synthesis_locks import prepare

        prepare(session, project_id, {proposal_id})
        actor = lock_revision_actor(session, project_id, actor, "distill:manage")
        project = _require_zone_c_project(session, project_id, require_writable=True)
        proposal = session.scalar(
            select(DistillationProposal)
            .with_for_update()
            .execution_options(populate_existing=True)
            .where(
                DistillationProposal.proposal_id == proposal_id,
                DistillationProposal.project_id == project_id,
            )
        )
        if proposal is None:
            raise AppError(
                status_code=404,
                code="DISTILL_PROPOSAL_NOT_FOUND",
                message="Distillation proposal not found",
            )
        _require_reconciled(engine, project, proposal, zone_c_git_root)
        if (
            payload.expected_revision is not None
            and payload.expected_revision != proposal.current_revision
        ):
            raise AppError(
                status_code=409,
                code="REVISION_CONFLICT",
                message=(
                    f"Expected revision {payload.expected_revision}, "
                    f"but current revision is {proposal.current_revision}"
                ),
            )
        if proposal.status == "pending_review":
            raise AppError(
                status_code=409,
                code="DISTILL_ALREADY_PENDING",
                message="Proposal is already in pending_review state",
            )

        current_rev = session.scalar(
            select(DistillationRevision).where(
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == proposal.current_revision,
            )
        )
        if current_rev is None:
            raise AppError(
                status_code=404,
                code="DISTILL_REVISION_NOT_FOUND",
                message="Current proposal revision not found",
            )

        reviewed = verify_review_evidence(current_rev)
        raw_files, _ = reviewed_files(current_rev)
        check_origin(session, project, proposal, actor)
        _recheck_dependencies(session, project, proposal, actor, current_rev, reviewed, raw_files)
        from .synthesis_preview import advance_review

        refresh_run = advance_review(session, proposal, proposal.current_revision)
        prior_rev_num = proposal.current_revision
        next_revision = prior_rev_num + 1
        proposal.current_revision = next_revision
        proposal.status = "pending_review"
        proposal.approved_revision = None
        proposal.approved_by_user_id = None
        proposal.approved_by_username = None
        proposal.approved_at = None
        proposal.rejected_revision = None
        proposal.rejected_by_user_id = None
        proposal.rejected_by_username = None
        proposal.rejected_reason = None
        proposal.rejected_at = None
        proposal.committed_sha = None
        proposal.committed_at = None
        proposal.committed_revision = None
        proposal.build_job_id = None
        proposal.commit_status = None
        proposal.commit_job_id = None
        proposal.commit_error_code = None
        proposal.commit_error_message = None
        proposal.commit_conflict_json = None
        proposal.updated_at = ts

        _supersede_commit(session, project_id, proposal_id, prior_rev_num, ts)
        new_rev = DistillationRevision(
            revision_id=f"drev_{uuid4().hex[:12]}",
            proposal_id=proposal_id,
            project_id=project_id,
            revision=next_revision,
            manifest_sha256=current_rev.manifest_sha256,
            manifest_version=current_rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
            base_c_commit=current_rev.base_c_commit,
            a_snapshot_ref=current_rev.a_snapshot_ref,
            b_snapshot_ref=current_rev.b_snapshot_ref,
            config_version=current_rev.config_version,
            base_commits_json=current_rev.base_commits_json,
            files_json=current_rev.files_json,
            evidence_refs_json=current_rev.evidence_refs_json,
            evidence_items_json=current_rev.evidence_items_json,
            evidence_sha256=current_rev.evidence_sha256,
            pending_items_json=current_rev.pending_items_json,
            conflicts_json=current_rev.conflicts_json,
            impact_summary_json=current_rev.impact_summary_json,
            field_pairs_json=current_rev.field_pairs_json,
            ambiguous_candidates_json=current_rev.ambiguous_candidates_json,
            clarifications_json=current_rev.clarifications_json,
            decision_rationale=current_rev.decision_rationale,
            summary_note=payload.comment.strip() or f"Reopened from rev {prior_rev_num}",
            edited_by_user_id=actor.user.user_id,
            edited_by_username=actor.user.username,
            created_at=ts,
        )
        if reviewed.get("topic_evidence"):
            for row in reviewed["topic_evidence"]:
                row["review_revision"] = next_revision
            new_rev.impact_summary_json = json.dumps(reviewed, ensure_ascii=False)
            new_rev.evidence_sha256 = _revision_digest(new_rev, reviewed)
        decision = DistillationDecision(
            decision_id=f"ddec_{uuid4().hex[:12]}",
            proposal_id=proposal_id,
            project_id=project_id,
            revision=prior_rev_num,
            action="reopen",
            reviewer_user_id=actor.user.user_id,
            reviewer_username=actor.user.username,
            comment=payload.comment.strip(),
            manifest_sha256=current_rev.manifest_sha256,
            manifest_version=current_rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
            evidence_sha256=current_rev.evidence_sha256,
            base_c_commit=current_rev.base_c_commit,
            base_commits_json=current_rev.base_commits_json,
            created_at=ts,
        )
        session.add(new_rev)
        session.add(decision)
        if refresh_run:
            from .synthesis_preview import rebase_preview

            session.flush()
            rebase_preview(session, refresh_run, settings, actor.user.user_id)

        if proposal.linked_draft_id:
            linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
            if linked_draft is not None and linked_draft.status != "superseded_by_multifile":
                linked_draft.revision = next_revision
                linked_draft.status = "pending_review"
                linked_draft.updated_at = ts

        _record_audit(
            session,
            action="distillation_proposal_reopened",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{project_id}:{proposal_id}:rev{next_revision}",
        )
        session.commit()
        return _build_proposal_detail(session, proposal)


class RevokeJoinRequest(BaseModel):
    revision: int = Field(ge=1)
    ref: str = Field(pattern=r"^join:[a-z][a-z0-9_]*__[a-z][a-z0-9_]*$", max_length=192)
    report_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    reason: str = Field(pattern=r"\S", max_length=400)


def revoke_join(engine, project_id, proposal_id, actor, payload: RevokeJoinRequest, request_id):
    """Revocation is a terminal decision for this report, including on historical releases."""
    from semantica_agent.modules.iam.usecases import resolve_job_actor
    from semantica_agent.modules.warehouse.publication import lock_project

    require_permission(actor, "distill:manage", project_id=project_id)
    with create_session_factory(engine).begin() as session:
        lock_project(session, project_id)
        actor = resolve_job_actor(session, user_id=actor.user.user_id, job_id=actor.session_id)
        require_permission(actor, "distill:manage", project_id=project_id)
        if _require_project(session, project_id).status != "active":
            raise AppError(
                status_code=409, code="PROJECT_INACTIVE", message="仅活跃项目可撤销关联证明"
            )
        row = session.scalar(
            select(DistillationRevision).where(
                DistillationRevision.project_id == project_id,
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == payload.revision,
            )
        )
        if not row:
            raise AppError(
                status_code=404, code="DISTILL_REVISION_NOT_FOUND", message="审批修订不可用"
            )
        files = json.loads(row.files_json)
        decision = DistillationDecision
        if (
            not frozen_manifest_matches(files, row.manifest_sha256)
            or not any(
                j.get("ref") == payload.ref
                and j.get("quality_report_sha256") == payload.report_sha256
                for f in files
                if f.get("layer") == "semantic"
                for relationship in parse_doc_safely(f["yaml_content"]).get("relationships", [])
                for j in [relationship["nonportable_extensions"][0]["data"]]
            )
            or not session.scalar(
                select(decision.decision_id).where(
                    decision.project_id == project_id,
                    decision.proposal_id == proposal_id,
                    decision.revision == payload.revision,
                    decision.manifest_sha256 == row.manifest_sha256,
                    decision.action == "approve",
                )
            )
        ):
            raise AppError(
                status_code=409, code="JOIN_REPORT_MISMATCH", message="与已批关联证明不符"
            )
        if session.scalar(
            select(decision.decision_id).where(
                decision.project_id == project_id,
                decision.action == "revoke_join",
                decision.evidence_sha256 == payload.report_sha256,
            )
        ):
            return
        ts = _utc_now()
        session.add(
            decision(
                decision_id=f"ddec_{uuid4().hex[:12]}",
                proposal_id=proposal_id,
                project_id=project_id,
                revision=row.revision,
                action="revoke_join",
                reviewer_user_id=actor.user.user_id,
                reviewer_username=actor.user.username,
                comment=f"{payload.ref} · {payload.reason}",
                manifest_sha256=row.manifest_sha256,
                evidence_sha256=payload.report_sha256,
                base_c_commit=row.base_c_commit,
                base_commits_json=row.base_commits_json,
                created_at=ts,
            )
        )
        from ..builds.impacts import cause, entries, save
        from ..builds.models import Build, CurrentRelease
        from ..builds.policy import baseline

        current = session.get(CurrentRelease, project_id)
        if current:
            view = baseline(session, project_id, current.release_id)
            proof = view.get("join_proofs", {}).get(payload.ref)
            if proof and proof["report_sha256"] == payload.report_sha256:
                build = session.scalar(
                    select(Build).filter_by(project_id=project_id, release_id=current.release_id)
                )
                items = entries(session, view)
                finding = cause(view, payload.ref, "join_proof", payload.report_sha256)
                items[finding["id"]] = finding
                save(session, build, items)
        _record_audit(
            session,
            action="join_proof_revoked",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=payload.report_sha256,
        )
