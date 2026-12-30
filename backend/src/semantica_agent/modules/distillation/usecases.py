"""Use cases for S11 human review queue, frozen revision evidence, and cross-file validation."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any, Literal, NotRequired, TypedDict
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator
from sqlalchemy import Engine, func, select, text, update
from sqlalchemy.orm import Session, aliased, defer, load_only, undefer

from semantica_agent.core.envelope import project_row
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory, database_session, read_snapshot
from semantica_agent.modules.builds.delivery import (
    RevisionDelivery,
    _commit_progress,
    delivery_view,
    release_eligibility,
    revision_delivery,
)
from semantica_agent.modules.builds.models import Build, CurrentRelease, Rollback
from semantica_agent.modules.distillation.models import (
    DistillationDecision,
    DistillationProposal,
    DistillationRevision,
)
from semantica_agent.modules.documents.snapshots import (
    current_snapshot_ref,
    require_current_evidence,
)
from semantica_agent.modules.iam.authz import (
    compute_effective_project_permissions,
    require_permission,
)
from semantica_agent.modules.iam.models import AuthAuditLog, IamRole, IamUser
from semantica_agent.modules.iam.usecases import (
    SessionData,
    _format_utc,
    _parse_permissions,
    _utc_now,
)
from semantica_agent.modules.iam.usecases import record_actor_audit as _record_audit
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import ACTIVE_STATES
from semantica_agent.modules.operations.models import PlatformModelConfig
from semantica_agent.modules.projects.models import Project, ProjectMember
from semantica_agent.modules.semantics.baselines import base_c_commit
from semantica_agent.modules.semantics.baselines import (
    load_baseline_file_records as _load_baseline_file_records,
)
from semantica_agent.modules.semantics.batch_validator import (
    MANIFEST_ALGORITHM_VERSION,
    BatchFileChangeInput,
    frozen_manifest_matches,
    manifest_digest,
    manifest_version,
    parse_doc_safely,
    validate_zone_c_batch_overlay,
)
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.models import (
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
from semantica_agent.modules.semantics.validator import require_writable_zone_c_path
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot
from semantica_agent.modules.warehouse.usecases import _resolve_target_succeeded_batch

from . import approved_evidence
from .evolution import clustering
from .evolution.resolution import FROZEN_KEYS, freeze_diff, revision_diff
from .evolution_models import (
    EvolutionCase,
    EvolutionCaseSignal,
    EvolutionRevisionSource,
    EvolutionSignal,
)
from .evolution_models import ZoneCCommitGroup as Group
from .evolution_models import ZoneCCommitGroupMember as Member
from .feedback_receipts import mention_source_kind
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


Note = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class _Operation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ResolvePending(_Operation):
    op: Literal["resolve_pending"]
    item_id: Note
    resolution_note: Note


class ResolveConflict(_Operation):
    op: Literal["resolve_conflict"]
    conflict_id: Note
    chosen_side: Literal["side_a", "side_b", "a", "b"]
    resolution_rationale: Note


class SelectCandidate(_Operation):
    op: Literal["select_candidate"]
    item_id: Note
    candidate_id: Note


class VerifyCorrection(_Operation):
    op: Literal["verify_correction"]
    conclusion: Literal["accepted", "partially_accepted", "rejected", "unrelated"]
    source_refs: list[Note] = Field(min_length=1, max_length=100)


class RecordRationale(_Operation):
    op: Literal["record_rationale"]
    rationale: Note


ResolutionOp = Annotated[
    ResolvePending | ResolveConflict | SelectCandidate | VerifyCorrection | RecordRationale,
    Field(discriminator="op"),
]


class PatchDraftRequest(BaseModel):
    """Save an edited draft revision (files and/or evidence/conflicts/rationale)."""

    model_config = ConfigDict(extra="forbid")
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
    resolution_ops: list[ResolutionOp] | None = Field(default=None, min_length=1, max_length=100)

    @model_validator(mode="after")
    def exclusive(self):
        if self.resolution_ops is not None and self.model_fields_set - {
            "expected_revision",
            "resolution_ops",
            "summary_note",
        }:
            raise ValueError("逐项裁决与整组覆盖互斥")
        return self


def _resolve_ops(payload, rev, pending, conflicts, sources):
    def invalid():
        return AppError.conflict("REVIEW_REQUIREMENT_CHANGED", "请核对修订、来源与必需证明")

    by_id = {item["item_id"]: item for item in pending}
    by_conflict = {item["conflict_id"]: item for item in conflicts}
    verified = {s["source_id"] for s in sources if s["requires_personal_verification"]}
    decisions = {}
    rationale = rev.decision_rationale or ""
    for op in payload.resolution_ops:
        if isinstance(op, ResolvePending):
            item = by_id.get(op.item_id)
            if (
                not item
                or item["status"] == "QUARANTINED"
                or "depends_on_metrics" in item
                or item["target_ref"].startswith("join:")
                or re.search(r"JOIN|关联证明", item["description"], re.I)
            ):
                raise invalid()
            item.update(status="RESOLVED", resolution_note=op.resolution_note)
        elif isinstance(op, ResolveConflict):
            conflict = by_conflict.get(op.conflict_id)
            if not conflict:
                raise invalid()
            side = "side_a" if op.chosen_side in ("side_a", "a") else "side_b"
            conflict.update(
                status="resolved", chosen_side=side, resolution_rationale=op.resolution_rationale
            )
        elif isinstance(op, SelectCandidate):
            payload.clarifications = {**(payload.clarifications or {}), op.item_id: op.candidate_id}
        elif isinstance(op, VerifyCorrection):
            if not set(op.source_refs) <= verified or decisions.keys() & set(op.source_refs):
                raise invalid()
            decisions.update(dict.fromkeys(op.source_refs, op.conclusion))
        else:
            rationale = op.rationale
    if decisions:
        rationale += "\n纠错核验 " + json.dumps(decisions, sort_keys=True)
    payload.decision_rationale = rationale.strip()
    return decisions


class DecideProposalRequest(BaseModel):
    """Approve or reject the current revision without performing any Zone C Git writes."""

    disclosure: Literal["confirmed", "cannot_redact"] | None = None
    action: Literal["approve", "reject"]
    expected_revision: int = Field(strict=True, ge=1)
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


class PersonalVerificationSummary(BaseModel):
    required_count: int = 0
    completed_count: int = 0
    remaining_count: int = 0


def _verification_summary(sources, revision):
    required = [s for s in sources if s.get("requires_personal_verification")]
    completed = sum(
        bool(s.get("verification_conclusion")) and s.get("verification_revision") == revision
        for s in required
    )
    return PersonalVerificationSummary(
        required_count=len(required),
        completed_count=completed,
        remaining_count=len(required) - completed,
    )


class DistillationRevisionDetail(BaseModel):
    personal_verification: PersonalVerificationSummary | None = None
    semantic_diff_status: Literal["ready", "empty", "unavailable"] = "unavailable"
    source: str = ""
    semantic_diffs: list[dict] = Field(default_factory=list)
    semantic_diff_facts: dict = Field(default_factory=dict)
    revision_sources: list[dict] = Field(default_factory=list)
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


class ProposerSummary(BaseModel):
    display_name: str | None = None
    contributor_count: int = 0
    origin: Literal["feedback", "migration", "alignment", "coldstart", "manual", "system"] = (
        "system"
    )
    draft_origin: Literal["ai_generated", "human_authored", "system_aligned"] = "ai_generated"


class ProposalDeliverySummary(BaseModel):
    effective: bool = False
    waiting_reason: str | None = None
    state: str | None = None
    stage: str | None = None
    current_release: str | None = None
    eligibility: str | None = None


class RelatedCaseSummary(BaseModel):
    case_id: str
    generation: int
    status: str
    has_conflict: bool = False
    priority: str = "P2"
    title: str = ""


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
    source_kinds: list[str] = Field(default_factory=list)
    proposer_summary: ProposerSummary | None = None
    layer_counts: dict[str, int] = Field(default_factory=dict)
    # A literal OpenAPI default makes openapi-typescript require this on legacy cards.
    evidence_only: bool = Field(default_factory=bool)
    delivery_summary: ProposalDeliverySummary | None = None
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
    related_cases: list[RelatedCaseSummary] = Field(default_factory=list)
    personal_verification: PersonalVerificationSummary | None = None
    semantic_diff_status: Literal["ready", "empty", "unavailable"] = "unavailable"
    semantic_diffs: list[dict] = Field(default_factory=list)
    semantic_diff_facts: dict = Field(default_factory=dict)
    revision_sources: list[dict] = Field(default_factory=list)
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
        raise AppError.not_found("PROJECT_NOT_FOUND", "Project not found")
    return project


def _parse_json_list(raw: str | None) -> list[Any]:
    if not raw or raw == "[]":
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _parse_json_dict(raw: str | None) -> dict[str, Any]:
    if not raw or raw == "{}":
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _parse_event_outcome(raw: str | None) -> dict[str, Any] | None:
    if raw is None or raw == "":
        return {}
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    if not isinstance(parsed, dict):
        return None
    for key in ("merged_into", "attempt_job_id"):
        if key in parsed and (not isinstance(parsed[key], str) or not parsed[key]):
            return None
    return parsed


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
            if "review_digest_version" in impact_summary
            or "review_dependencies" in impact_summary
            or impact_summary.get("review_only_blocker")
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


def _freeze_evidence(ctx, *, decision_rationale: str, **sections) -> dict[str, Any]:
    """Digest and store the same evidence sections, preserving legacy rationale on edits."""
    evidence_sha256 = _compute_evidence_sha256(
        **ctx, **sections, decision_rationale=decision_rationale
    )
    return dict(
        **ctx,
        **{f"{key}_json": json.dumps(value, ensure_ascii=False) for key, value in sections.items()},
        decision_rationale=decision_rationale,
        evidence_sha256=evidence_sha256,
    )


def reviewed_files(rev: DistillationRevision):
    try:
        files = json.loads(rev.files_json)
        bases = json.loads(rev.base_commits_json)
        if (
            isinstance(files, list)
            and isinstance(bases, dict)
            and len(files) == len(bases)
            and bases == {f["file_path"]: f["base_commit"] for f in files}
            and all(require_writable_zone_c_path(f["file_path"]) for f in files)
            and manifest_version(files) == rev.manifest_version
            and frozen_manifest_matches(files, rev.manifest_sha256)
        ):
            return files, bases
    except (ValueError, TypeError, KeyError, AttributeError, AppError):
        pass
    raise AppError.conflict("MANIFEST_HASH_MISMATCH", "文件或路径基准无法核验，请重新审校")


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
            # Only the overlay fields recur in S06's live dependency comparison.
            return {
                k: v
                for k, v in impact.items()
                if k not in FROZEN_KEYS and k not in ("dataset_contracts", "merged_sources")
            }
    except (ValueError, TypeError, AttributeError):
        pass
    raise AppError.conflict(
        "EVIDENCE_HASH_MISMATCH", "证据或审校基准无法核验，请保存新修订后重新审校"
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


def _resolve_frozen_project_context(
    session: Session, project: Project, *, source: str | None = None
) -> dict[str, Any]:
    """Capture project's current C HEAD, A snapshot, B snapshot, and platform config version."""
    head = base_c_commit(session, project)
    a_snapshot_ref = current_snapshot_ref(session, project.project_id)

    if project.project_type == "knowledge_only":
        b_snapshot_ref: str | None = None
    else:
        # Only generated alignment reviews are pinned to the delivery pointer.
        # S06's manual and legacy mapping workflows select their own review batch.
        b_batch = (
            latest_delivered_batch(session, project.project_id)
            if source == "b_zone_alignment"
            else _resolve_target_succeeded_batch(session, project.project_id, None)
        )
        b_snapshot_ref = b_batch.batch_id if b_batch is not None else "b_snap_empty"

    cfg = session.scalar(
        select(PlatformModelConfig).where(PlatformModelConfig.config_id == "default")
    )
    config_version = int(cfg.version) if cfg is not None else 1

    return {
        "base_c_commit": head,
        "a_snapshot_ref": a_snapshot_ref,
        "b_snapshot_ref": b_snapshot_ref,
        "config_version": config_version,
    }


def _dataset_contracts(session, pid, batch, files):
    """Freeze only verifiable declarations, separate from the native file manifest."""
    from semantica_agent.modules.semantics.mapping_types import build_assets
    from semantica_agent.modules.semantics.physical_contracts import (
        build_dataset_contract_projection,
    )

    docs = {
        f["file_path"]: f["structured_doc"]
        for f in files
        if f.get("layer") == "semantic"
        and f.get("structured_doc")
        and f.get("operation") != "delete"
    }
    if not docs or not batch or batch == "b_snap_empty":
        return {}
    datasets = [a for a in build_assets(docs, include_yaml=False).values() if a.kind == "dataset"]
    tables = {
        t.table_fqn: t
        for t in session.scalars(
            select(ZoneBTableSnapshot).where(
                ZoneBTableSnapshot.project_id == pid,
                ZoneBTableSnapshot.batch_id == batch,
                ZoneBTableSnapshot.table_fqn.in_({ds.table_ref for ds in datasets}),
            )
        )
    }
    result = {}
    for ds in datasets:
        table = tables.get(ds.table_ref)
        if table is None or table.query_policy != "queryable":
            continue
        try:
            projection = build_dataset_contract_projection(ds, table)
        except ValueError:
            # An incomplete mapping may still be reviewed for explanation. Never
            # certify its missing columns or manufacture types from an older B.
            continue
        result[ds.ref] = projection
    return result


def _freeze_contracts(session, pid, ctx, files, impact):
    if impact.get("review_digest_version") or impact.get("review_dependencies"):
        projections = _dataset_contracts(session, pid, ctx["b_snapshot_ref"], files)
        if projections:
            impact["dataset_contracts"] = projections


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
            raise AppError.invalid(
                "DISTILL_UNKNOWN_CLARIFICATION_ITEM", f"Unknown ambiguity item_id '{key}'"
            )
        if val not in by_id[key]["candidates"]:
            raise AppError.invalid(
                "DISTILL_INVALID_CLARIFICATION",
                f"Clarification '{val}' for '{key}' is not in candidates "
                f"{by_id[key]['candidates']}",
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


def explicit_review_counts(
    pending_items: list[dict[str, Any]],
    conflicts: list[dict[str, Any]],
    ambiguities: list[dict[str, Any]],
    clarifications: dict[str, str],
) -> tuple[int, int, int]:
    """Count outstanding decisions without hydrating evidence or file contents."""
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

    return open_conflicts, unresolved_pending, unresolved_ambs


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
    open_conflicts, unresolved_pending, unresolved_ambs = explicit_review_counts(
        pending_items, conflicts, ambiguities, clarifications
    )
    missing_ev = (
        1
        if (source in EVIDENCE_REQUIRED_SOURCES and not evidence_refs and not evidence_items)
        else 0
    )
    total = open_conflicts + unresolved_pending + unresolved_ambs + missing_ev
    return total, open_conflicts, unresolved_pending, unresolved_ambs, missing_ev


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
            if item.operation == "delete" and not item.file_path.endswith(".md"):
                raise AppError.invalid("SEMANTIC_INVALID_OPERATION", "删除模型文件请手工送审")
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
        raise AppError.invalid(
            first.code, first.message, data={"issues": [i.to_dict() for i in res.issues]}
        )

    prepared = [
        {name: getattr(f, name) for name in ProposalFileSnapshot.model_fields}
        for f in res.prepared_files
    ]
    return prepared, res.base_commits, res.manifest_sha256, res.impact_summary


def _revision_evidence_refs(rev: DistillationRevision, proposal: DistillationProposal) -> list[str]:
    raw = rev.evidence_refs_json
    if not rev.evidence_sha256 and (not raw or raw == "[]"):
        raw = proposal.evidence_refs_json
    return [str(x) for x in _parse_json_list(raw)]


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
        raise AppError.conflict("A_EVIDENCE_STALE", "A 区证据版本不可用，请重新核对文档后再审批")
    return published


def _json_objects(raw: str) -> list[dict[str, Any]]:
    return [item for item in _parse_json_list(raw) if isinstance(item, dict)]


def _revision_field_pairs(
    rev: DistillationRevision, proposal: DistillationProposal
) -> list[dict[str, Any]]:
    source = rev if rev.evidence_sha256 else proposal
    return _json_objects(source.field_pairs_json)


def _revision_ambiguities(
    rev: DistillationRevision, proposal: DistillationProposal
) -> list[dict[str, Any]]:
    source = rev if rev.evidence_sha256 else proposal
    return _json_objects(source.ambiguous_candidates_json)


def _revision_clarifications(
    rev: DistillationRevision, proposal: DistillationProposal
) -> dict[str, str]:
    source = rev if rev.evidence_sha256 else proposal
    return {str(k): str(v) for k, v in _parse_json_dict(source.clarifications_json).items()}


class _FilePath(TypedDict):
    file_path: str
    layer: NotRequired[str | None]


_LAYERS = {
    "ontology": "ontology",
    "semantic_models": "semantic",
    "mappings": "mapping",
    "knowledge": "knowledge",
}


def _layer_counts(files):
    counts = Counter()
    for file in files:
        if not isinstance(file, dict):
            continue
        prefix, slash, _ = str(file.get("file_path", "")).partition("/")
        layer = file.get("layer") or (slash and _LAYERS.get(prefix))
        if layer in _LAYERS.values():
            counts[layer] += 1
    return dict(counts)


_FILE_PATHS = TypeAdapter(list[_FilePath])


def _card_files(raw):
    # Skip bodies, structured documents and diffs when reading paths for a card.
    # Mixed historical arrays still count every entry and project only objects.
    try:
        return _FILE_PATHS.validate_json(raw, strict=True)
    except (ValueError, TypeError):
        return _parse_json_list(raw)


def _review_requirements(rev, proposal, *, pending=None):
    return dict(
        evidence_refs=_revision_evidence_refs(rev, proposal),
        evidence_items=_json_objects(rev.evidence_items_json),
        pending_items=_json_objects(rev.pending_items_json) if pending is None else pending,
        conflicts=_json_objects(rev.conflicts_json),
        ambiguous_candidates=_revision_ambiguities(rev, proposal),
        clarifications=_revision_clarifications(rev, proposal),
    )


def _review_counts(proposal, fields):
    return _compute_blocking_counts(
        source=proposal.source,
        evidence_refs=fields["evidence_refs"],
        evidence_items=fields["evidence_items"],
        pending_items=fields["pending_items"],
        conflicts=fields["conflicts"],
        ambiguities=fields["ambiguous_candidates"],
        clarifications=fields["clarifications"],
    )


def _review_fields(rev, proposal, *, strict_impact=False, card=False):
    # Full proposals require a valid impact object for delivery. Cards and older
    # revision snapshots retain their tolerant handling of legacy data.
    return dict(
        files=_card_files(rev.files_json) if card else _parse_json_list(rev.files_json),
        impact_summary=(
            json.loads(rev.impact_summary_json)
            if strict_impact
            else _parse_json_dict(rev.impact_summary_json)
        ),
        **_review_requirements(rev, proposal),
    )


def _review_detail_fields(rev, proposal, fields):
    corrupt_files = False
    if rev.files_json and rev.files_json != "[]":
        try:
            parsed = json.loads(rev.files_json)
            if not isinstance(parsed, list):
                corrupt_files = True
        except Exception:
            corrupt_files = True
    return dict(
        fields,
        **revision_diff(fields["files"], fields["impact_summary"], corrupt_files=corrupt_files),
        files=[ProposalFileSnapshot(**f) for f in fields["files"] if isinstance(f, dict)],
        field_pairs=_revision_field_pairs(rev, proposal),
        decision_rationale=rev.decision_rationale or "",
    )


def _history_record(model, row, **fields):
    return project_row(
        model,
        row,
        manifest_version=row.manifest_version or MANIFEST_ALGORITHM_VERSION,
        base_commits=_parse_json_dict(row.base_commits_json),
        created_at=_format_utc(row.created_at),
        **fields,
    )


_ORIGINS = {
    "manual": "manual",
    "b_zone_alignment": "alignment",
    "migration": "migration",
    "coldstart": "coldstart",
    "correction": "feedback",
    "gaps": "feedback",
    "conversation": "feedback",
}


def _proposer(proposal, contributors, names):
    origin = _ORIGINS.get(proposal.source, "system")
    name = next((names[uid] for uid in contributors if names.get(uid)), None)
    count = len(contributors)
    if not count and origin in {"manual", "alignment", "migration"}:
        name = proposal.created_by_username if proposal.created_by_user_id in names else None
        count = 1
    return ProposerSummary(
        display_name=name,
        contributor_count=count,
        origin=origin,
        draft_origin={"manual": "human_authored", "alignment": "system_aligned"}.get(
            origin, "ai_generated"
        ),
    )


def _contributor_names(session, pid, ids):
    """Resolve names only for active identities with a live project grant or platform access."""
    if not ids:
        return {}
    admin_roles = [
        role_id
        for role_id, permissions in session.execute(
            select(IamRole.role_id, IamRole.permissions_json).where(IamRole.enabled)
        )
        if "admin:platform" in _parse_permissions(permissions)
    ]
    members = (
        select(ProjectMember.user_id)
        .join(IamRole, IamRole.role_id == ProjectMember.role_id)
        .where(ProjectMember.project_id == pid, IamRole.enabled)
    )
    users = (
        select(IamUser.user_id, IamUser.username)
        .join(IamRole, IamRole.role_id == IamUser.role_id)
        .where(
            IamUser.user_id.in_(ids),
            IamUser.status == "active",
            IamRole.enabled,
            IamUser.user_id.in_(members) | IamUser.role_id.in_(admin_roles),
        )
    )
    return dict(session.execute(users).all())


def _page_sources(session, pid, rows):
    """Resolve current frozen sources, active cases and legacy feedback in page-sized batches."""
    from .feedback import Feedback, Mention

    kinds = defaultdict(set)
    contributors = defaultdict(dict)
    receipts = defaultdict(set)
    items = defaultdict(set)
    revisions = {}

    def collect(key, kind, uid):
        if isinstance(kind, str) and kind:
            kinds[key].add(kind)
        if isinstance(uid, str) and uid:
            contributors[key][uid] = None

    for proposal, rev, fields in rows:
        key = proposal.proposal_id
        revisions[key] = rev.revision_id
        for origin in fields["impact_summary"].get("merged_sources", []):
            collect(key, origin["source"], origin["user_id"])
        for ref in fields["evidence_refs"]:
            items[ref].add(key)
        for anchor in fields["evidence_items"]:
            if anchor.get("project_id") == pid:
                collect(key, anchor.get("source_kind"), anchor.get("user_id"))
            elif "project_id" not in anchor:
                collect(key, anchor.get("source_kind"), None)
    source, signal = EvolutionRevisionSource, EvolutionSignal
    frozen = select(
        source.proposal_id, source.source_type, source.source_id, source.signal_id
    ).where(
        source.project_id == pid,
        source.proposal_id.in_(revisions),
        source.revision_id.in_(revisions.values()),
    )
    case, link = EvolutionCase, EvolutionCaseSignal
    linked = select(
        case.active_proposal_id, signal.channel, signal.source_ref, signal.signal_id
    ).where(
        case.project_id == pid,
        link.project_id == pid,
        signal.project_id == pid,
        case.active_proposal_id.in_(revisions),
        case.case_id == link.case_id,
        link.signal_id == signal.signal_id,
    )
    refs = frozen.union_all(linked).subquery()
    for key, channel, ref, uid, payload in session.execute(
        select(
            refs.c.proposal_id,
            refs.c.source_type,
            refs.c.source_id,
            signal.actor_user_id,
            signal.payload_json,
        )
        .outerjoin(signal, (signal.project_id == pid) & (signal.signal_id == refs.c.signal_id))
        .order_by(signal.created_at, signal.signal_id)
    ):
        receipts[channel, ref].add(key)
        collect(key, _parse_json_dict(payload).get("source_kind"), uid)
    proposal_ref = Feedback.details["proposal_id"].as_string()
    receipt = func.coalesce(Mention.receipt_id, Mention.fingerprint)
    feedback = (
        select(Mention, Feedback)
        .select_from(Feedback)
        .outerjoin(Mention)
        .options(
            load_only(Mention.receipt_id, Mention.user_id, Mention.source_ref, Mention.fields),
            load_only(Feedback.channel, Feedback.details),
        )
        .where(
            Feedback.project_id == pid,
            proposal_ref.in_(revisions)
            | Feedback.item_id.in_(items)
            | receipt.in_([ref for _, ref in receipts]),
        )
    )
    for mention, row in session.execute(feedback.order_by(Mention.created_at, Mention.fingerprint)):
        keys = items[row.item_id].copy()
        if mention:
            keys.update(receipts[row.channel, mention.receipt_id or mention.fingerprint])
        if (key := row.details.get("proposal_id")) in revisions:
            keys.add(key)
        kind = row.details.get("source_kind")
        if mention:
            kind = mention.fields.get("source_kind") or kind or mention_source_kind(mention, row)
        if not kind and row.channel == "correction":
            kind = "web_correction"
        for key in keys:
            collect(key, kind, mention.user_id if mention else None)
    ids = {uid for group in contributors.values() for uid in group}
    ids.update(
        p.created_by_user_id
        for p, _, _ in rows
        if not contributors[p.proposal_id]
        and p.source in {"manual", "migration", "b_zone_alignment"}
    )
    names = _contributor_names(session, pid, ids)
    return {
        p.proposal_id: (
            sorted(kinds[p.proposal_id]),
            _proposer(p, contributors[p.proposal_id], names),
        )
        for p, _, _ in rows
    }


def _related_cases(session, proposal):
    from .evolution.inbox import _inbox_title

    title = _inbox_title(proposal.title, None, None, has_proposal=True)
    case = EvolutionCase
    return [
        RelatedCaseSummary(
            case_id=row.case_id,
            generation=row.generation,
            status=row.state,
            has_conflict=row.conflict_flag,
            priority=row.priority,
            title=title,
        )
        for row in session.scalars(
            select(case)
            .where(
                case.project_id == proposal.project_id,
                case.active_proposal_id == proposal.proposal_id,
                case.state.not_in(clustering.CLOSED),
            )
            .order_by(case.updated_at.desc(), case.case_id)
        )
    ]


def _build_proposal_summary(
    proposal: DistillationProposal,
    latest_revision: DistillationRevision,
    fields,
    attribution,
    delivery=None,
) -> DistillationProposalSummary:
    kinds, proposer = attribution
    files = fields["files"]
    metrics = fields["impact_summary"].get("affected_metrics")
    if not isinstance(metrics, list):
        metrics = _parse_json_list(proposal.affected_metrics_json)
    blocking, open_conf, unresolved_pend, unresolved_ambs, _ = _review_counts(proposal, fields)
    return project_row(
        DistillationProposalSummary,
        proposal,
        manifest_version=latest_revision.manifest_version or MANIFEST_ALGORITHM_VERSION,
        manifest_sha256=latest_revision.manifest_sha256,
        base_c_commit=latest_revision.base_c_commit,
        a_snapshot_ref=latest_revision.a_snapshot_ref,
        b_snapshot_ref=latest_revision.b_snapshot_ref,
        config_version=latest_revision.config_version,
        evidence_sha256=latest_revision.evidence_sha256,
        base_commits=_parse_json_dict(latest_revision.base_commits_json),
        file_count=len(files),
        source_kinds=kinds,
        proposer_summary=proposer,
        layer_counts=_layer_counts(files),
        evidence_only=bool(
            fields["impact_summary"].get("evidence_only")
            or proposal.commit_status == "evidence_only"
        ),
        delivery_summary=ProposalDeliverySummary.model_validate(delivery, from_attributes=True)
        if delivery
        else None,
        file_paths=[str(f.get("file_path", "")) for f in files if isinstance(f, dict)],
        affected_metrics=[str(m) for m in metrics],
        unresolved_ambiguities_count=unresolved_ambs,
        blocking_count=blocking,
        open_conflicts_count=open_conf,
        unresolved_pending_count=unresolved_pend,
        approved_at=_format_utc(proposal.approved_at) if proposal.approved_at else None,
        rejected_at=_format_utc(proposal.rejected_at) if proposal.rejected_at else None,
        committed_at=_format_utc(proposal.committed_at) if proposal.committed_at else None,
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
    latest: DistillationRevision | None = None,
    *,
    viewer: SessionData | None = None,
    grain_permission: str = "distill:manage",
) -> DistillationProposalDetail:
    # Writers read their flushed revision and history before releasing the proposal lock.
    # Otherwise the next writer can append a newer revision or decision to this response.
    r = DistillationRevision
    history = select(r).where(r.proposal_id == proposal.proposal_id).order_by(r.revision)
    if latest is None:
        # Writers can have pending edits in the identity map. Preserve those and
        # the legacy fallback to the last revision when the current one is missing.
        revisions = session.scalars(history).all()
    else:
        fields = ProposalRevisionSummary.model_fields
        columns = (getattr(r, k) for k in fields if k != "base_commits")
        revisions = session.execute(history.with_only_columns(r.base_commits_json, *columns)).all()
    if not revisions:
        raise AppError.not_found("DISTILL_REVISION_NOT_FOUND", "Proposal revision not found")
    if latest is None:
        latest = next(
            (row for row in revisions if row.revision == proposal.current_revision), revisions[-1]
        )
    fields = _review_fields(latest, proposal, strict_impact=True)
    decision = DistillationDecision
    decisions = session.execute(
        select(decision.__table__)
        .where(decision.proposal_id == proposal.proposal_id)
        # A decision precedes reopening its revision even if both clocks tie.
        .order_by(
            decision.created_at,
            decision.revision,
            decision.action == "reopen",
            decision.decision_id,
        )
    ).all()
    raw_files = fields["files"]
    reports = {}
    if "quality_report_sha256" in latest.files_json:
        from semantica_agent.modules.semantics.join_proofs import review_reports

        reports = review_reports(
            session,
            _require_project(session, proposal.project_id),
            raw_files,
            latest.b_snapshot_ref,
            actor_user_id=viewer.user.user_id if viewer else None,
            grain_permission=grain_permission,
        )
    from .alignment import Target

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

    manage = viewer and clustering.can_manage(viewer, proposal.project_id)
    sources = clustering.revision_sources(session, latest, viewer.user.user_id) if manage else []
    attribution = (
        _page_sources(session, proposal.project_id, [(proposal, latest, fields)])[
            proposal.proposal_id
        ]
        if manage
        else ([], _proposer(proposal, {}, {}))
    )
    delivery_inputs = _delivery_inputs(proposal, latest, fields)
    if proposal.build_job_id:
        event = session.get(BackgroundJob, proposal.build_job_id)
        if event and event.project_id == proposal.project_id and event.kind == "s07_build":
            if not _valid_build_payload(event, _build_payload(event), proposal, latest):
                # S07 reports recovery_incomplete before interpreting an event without a commit.
                delivery_inputs["commit"] = None
    delivery = revision_delivery(
        session,
        proposal.project_id,
        event_id=delivery_inputs["event_id"],
        commit=delivery_inputs["commit"],
        affected=delivery_inputs["affected"],
        viewer=viewer,
        proposal_id=proposal.proposal_id,
        revision=latest.revision,
    )
    summary = _build_proposal_summary(proposal, latest, fields, attribution, delivery)
    return DistillationProposalDetail(
        personal_verification=_verification_summary(sources, latest.revision),
        related_cases=_related_cases(session, proposal) if manage else [],
        synthesis_blocked=synthesis_blocked(session, proposal),
        alignment_generated=generated,
        join_reports=reports,
        **summary.model_dump(),
        delivery=delivery,
        revision_sources=sources,
        **_review_detail_fields(latest, proposal, fields),
        revisions=[_history_record(ProposalRevisionSummary, row) for row in revisions],
        decisions=[_history_record(ProposalDecisionRecord, row) for row in decisions],
    )


def _new_revision(proposal, actor, ts, files, bases, manifest, frozen, note, *, revision=None):
    """Freeze one revision using the same manifest version and file encoding in every editor."""
    return DistillationRevision(
        revision_id=f"drev_{uuid4().hex[:12]}",
        proposal_id=proposal.proposal_id,
        project_id=proposal.project_id,
        revision=proposal.current_revision if revision is None else revision,
        manifest_sha256=manifest,
        manifest_version=manifest_version(files),
        base_commits_json=json.dumps(bases, sort_keys=True),
        files_json=json.dumps(files, ensure_ascii=False),
        **frozen,
        summary_note=note,
        edited_by_user_id=actor.user.user_id,
        edited_by_username=actor.user.username,
        created_at=ts,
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
        raise AppError.conflict("MAPPING_VERSION_STALE", "映射基准已变化")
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
    manifest_sha256 = manifest_digest([file_entry])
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
        raise AppError.invalid(issue.code, f"{issue.file_path} · {issue.path} · {issue.message}")
    impact_summary = overlay_res.impact_summary if overlay_res.valid else {}
    if project.project_type == "warehouse":
        impact_summary["evidence_parents"] = approved_evidence.parents(
            session, project, [file_entry]
        )
    if file_path.endswith(".md"):
        freeze_topics(session, project.project_id, [file_entry], impact_summary, [], 1)
    affected_metrics = list(impact_summary.get("affected_metrics") or [])
    _freeze_contracts(session, project.project_id, ctx, [file_entry], impact_summary)
    freeze_diff(session, project.project_id, [file_entry], impact_summary)
    frozen = _freeze_evidence(
        ctx,
        impact_summary=impact_summary,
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
        evidence_sha256=frozen["evidence_sha256"],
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
    note = "Revised manual draft" if previous else "Initial manual draft from Zone C editor"
    revision = _new_revision(
        proposal, actor, now, [file_entry], base_commits, manifest_sha256, frozen, note
    )
    session.add(proposal)
    session.flush()
    session.add(revision)
    _record_audit(
        session,
        actor,
        action="distillation_draft_saved" if previous else "distillation_proposal_created",
        outcome="success",
        request_id=request_id,
        now=now,
        reason_code=f"{proposal_id}:manual_draft:rev{proposal.current_revision}",
    )


def _delivery_inputs(proposal, rev, fields):
    impact = fields["impact_summary"]
    affected = list(
        dict.fromkeys(
            [
                *(
                    ref
                    for k in ("affected_entities", "affected_metrics")
                    for ref in (impact.get(k) or [])
                    if isinstance(ref, str)
                ),
                *(
                    change["entity_ref"]
                    for change in (impact.get("evidence_changes") or [])
                    if isinstance(change, dict) and isinstance(change.get("entity_ref"), str)
                ),
            ]
        )
    )
    return dict(
        event_id=proposal.build_job_id or proposal.commit_job_id,
        commit=rev.base_c_commit
        if proposal.commit_status == "evidence_only"
        else proposal.committed_sha,
        affected=affected,
    )


def _build_payload(event):
    try:
        payload = json.loads(event.payload_json)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    if "group_id" in payload and (
        not isinstance(payload["group_id"], str) or not payload["group_id"]
    ):
        return None
    return payload


def _valid_build_payload(event, payload, proposal, revision):
    from semantica_agent.modules.builds.events import matches_approval

    if payload is None or payload.get("project_id") != proposal.project_id:
        return False
    if (
        proposal.commit_status == "evidence_only"
        or (event.dedupe_key or "").startswith("evidence:")
        or "base_commit_sha" in payload
    ):
        # Sharing a Git head with a published file build proves nothing about this approval.
        return bool(
            revision.base_c_commit
            and revision.manifest_sha256
            and revision.evidence_sha256
            and matches_approval(
                event,
                payload,
                dict(
                    build_job_id=proposal.build_job_id,
                    user_id=proposal.approved_by_user_id,
                    proposal_id=proposal.proposal_id,
                    revision=revision.revision,
                    base_c_commit=revision.base_c_commit,
                    manifest_sha256=revision.manifest_sha256,
                    evidence_sha256=revision.evidence_sha256,
                ),
            )
        )
    return bool(proposal.committed_sha and payload.get("commit_sha") == proposal.committed_sha)


def _pending_candidates(session, pid, events, current, view, payloads):
    """Check S11 outbox ownership in bulk, without scanning unrelated pending events."""
    from semantica_agent.modules.builds.events import (
        _has_revision,
        _version,
        covered,
        matches_approval,
        valid_reviews,
    )
    from semantica_agent.modules.builds.policy import digest

    if current.stage != "published" or digest(current.manifest) != current.published_digest:
        return set()
    known = {a["build_job_id"] for a in view.get("evidence_approvals", [])}
    approvals = (
        {a["build_job_id"]: a for a in approved_evidence.approvals(session, pid)}
        if any("base_commit_sha" in data for data in payloads.values())
        else {}
    )
    run = ZoneCCommitRun
    runs = {
        r.build_job_id: r
        for r in session.execute(
            select(
                run.build_job_id,
                run.commit_sha,
                run.proposal_id,
                run.revision,
                run.evidence_sha256,
                run.manifest_sha256,
                run.committed_by_user_id,
            ).where(
                run.project_id == pid, run.build_job_id.in_(payloads), run.status == "committed"
            )
        )
    }
    group_ids = {
        data["group_id"] for data in payloads.values() if isinstance(data.get("group_id"), str)
    }
    groups = _pending_groups(session, pid, group_ids) if group_ids else {}
    candidates = set()
    for job in events:
        key = job.job_id
        data = payloads[key]
        if data.get("project_id") != pid or (key in known and not covered(data, view)):
            continue
        if _version(data) == 2:
            group = groups.get((data.get("group_id"), key))
            reviews = data.get("commit_reviews")
            if (
                group
                and valid_reviews(reviews)
                and data.get("executor_id") == job.user_id
                and group[:4]
                == (data.get("commit_sha"), job.user_id, data.get("manifest_sha256"), len(reviews))
                and len(group[4]) == len(reviews)
                and all(
                    all(review[k] == value for k, value in stored.items())
                    for stored, review in zip(group[4], reviews, strict=True)
                )
                and approved_evidence.digest(reviews) == data["manifest_sha256"]
            ):
                candidates.add(key)
        elif key in approvals and matches_approval(job, data, approvals[key]):
            candidates.add(key)
        elif (
            key in runs
            and _version(data) == 1
            and _has_revision(data)
            and "commit_reviews" not in data
            and runs[key].committed_by_user_id == job.user_id
            and all(
                getattr(runs[key], k) == data.get(k)
                for k in (
                    "commit_sha",
                    "proposal_id",
                    "revision",
                    "manifest_sha256",
                    "evidence_sha256",
                )
            )
        ):
            candidates.add(key)
    return candidates


def _pending_groups(session, pid, ids):
    m, d, p, r = Member, DistillationDecision, DistillationProposal, ZoneCCommitRun
    groups = {}
    rows = session.execute(
        select(
            Group.group_id,
            Group.committed_sha,
            Group.sealed_digest,
            Group.member_count,
            r.build_job_id,
            r.committed_by_user_id,
            m.proposal_id,
            m.revision,
            m.manifest_sha256,
            m.evidence_sha256,
            m.approved_by_user_id,
        )
        .where(
            Group.project_id == pid,
            Group.group_id.in_(ids),
            Group.state == "COMMITTED",
            m.project_id == pid,
            m.group_id == Group.group_id,
            m.state == "COMMITTED",
            d.project_id == pid,
            d.decision_id == m.decision_id,
            d.proposal_id == m.proposal_id,
            d.revision == m.revision,
            d.action == "approve",
            d.reviewer_user_id == m.approved_by_user_id,
            d.manifest_sha256 == m.manifest_sha256,
            d.evidence_sha256 == m.evidence_sha256,
            r.project_id == pid,
            r.proposal_id == m.proposal_id,
            r.revision == m.revision,
            r.commit_sha == Group.committed_sha,
            r.status == "group_committed",
            p.project_id == pid,
            p.proposal_id == m.proposal_id,
            p.build_job_id == r.build_job_id,
            p.committed_sha == Group.committed_sha,
            p.committed_revision == m.revision,
            p.commit_status == "committed",
            p.commit_error_code.is_(None),
        )
        .order_by(m.proposal_id, m.revision)
    )
    for row in rows:
        *_, reviews = groups.setdefault(
            (row.group_id, row.build_job_id),
            (row.committed_sha, row.committed_by_user_id, row.sealed_digest, row.member_count, []),
        )
        reviews.append(
            {
                k: getattr(row, k)
                for k in (
                    "proposal_id",
                    "revision",
                    "manifest_sha256",
                    "evidence_sha256",
                    "approved_by_user_id",
                )
            }
        )
    return groups


def _pending_reasons(session, pid, events, current, view, payloads):
    from semantica_agent.modules.builds.usecases import active_job

    candidates = _pending_candidates(session, pid, events, current, view, payloads)
    if active_job(session, pid):
        return dict.fromkeys(candidates, "build_queue_locked")
    role = aliased(IamRole)
    permissions = {}
    for uid, platform, project in session.execute(
        select(IamUser.user_id, IamRole.permissions_json, role.permissions_json)
        .join(IamRole, IamRole.role_id == IamUser.role_id)
        .outerjoin(
            ProjectMember,
            (ProjectMember.user_id == IamUser.user_id) & (ProjectMember.project_id == pid),
        )
        .outerjoin(role, (role.role_id == ProjectMember.role_id) & role.enabled)
        .where(
            IamUser.user_id.in_({j.user_id for j in events}),
            IamUser.status == "active",
            IamRole.enabled,
        )
    ):
        permissions[uid] = set(
            compute_effective_project_permissions(json.loads(platform), json.loads(project or "[]"))
        )
    reasons = {}
    for job in events:
        if job.job_id not in candidates:
            continue
        granted = permissions.get(job.user_id, set())
        required = {"builds:manage"}
        if "base_commit_sha" in payloads[job.job_id]:
            required.update(("distill:manage", "knowledge:assets"))
        allowed = "admin:platform" in granted or required <= granted
        reasons[job.job_id] = "dispatch_pending" if allowed else "build_permission_missing"
    return reasons


def _build_wait(result, build, rolled_back):
    if result.effective:
        return None
    if result.state == "failed":
        return "build_failed"
    if result.state == "needs_reconcile":
        return "recovery_incomplete"
    if build and build.release_id:
        if build.release_id in rolled_back:
            return "release_rolled_back"
        if (
            build.stage == "published"
            and result.state == "succeeded"
            and result.current_release
            and build.release_id != result.current_release
        ):
            return "release_superseded"
    return {
        "running": "build_running",
        "queued": "build_queued",
        "pending_dispatch": "dispatch_pending",
    }.get(result.state, "recovery_incomplete")


def _page_builds(session, pid, inputs, targets, payloads, outcomes):
    """Fetch evidence and merged attempts by ID and the latest retry of each file commit."""
    from sqlalchemy import case

    if not targets:
        return {}, {}
    job = BackgroundJob
    with_manifest = {
        t
        for key, t in targets.items()
        if t
        and ("base_commit_sha" in payloads[key] or (outcomes.get(key) or {}).get("merged_into"))
    }
    target_ids = {t for t in targets.values() if t}
    query = (
        select(
            Build.job_id,
            Build.c_commit,
            Build.stage,
            Build.release_id,
            Build.published_digest,
            job.state,
            job.kind,
        )
        .join(job)
        .where(Build.project_id == pid, job.project_id == pid)
    )
    builds = (
        {
            b.job_id: b
            for b in session.execute(
                query.add_columns(
                    case((Build.job_id.in_(with_manifest), Build.manifest)).label("manifest")
                ).where(Build.job_id.in_(target_ids))
            )
        }
        if target_ids
        else {}
    )
    commits = {i["commit"] for i in inputs.values() if i["commit"]} | {
        b.c_commit for b in builds.values() if b.c_commit
    }
    rank = func.row_number().over(
        partition_by=Build.c_commit, order_by=(job.created_at.desc(), Build.job_id.desc())
    )
    ranked = query.add_columns(rank.label("rank")).where(Build.c_commit.in_(commits)).subquery()
    latest = {b.c_commit: b for b in session.execute(select(ranked).where(ranked.c.rank == 1))}
    return builds, latest


def _page_delivery(session, pid, actor, rows):
    """Read S07 state once per page. No build history, actions or payloads leave this projection."""
    from semantica_agent.modules.builds.delivery import merged_build_covers, parse_manifest_dict
    from semantica_agent.modules.builds.events import covered

    approved = [(p, r, f) for p, r, f in rows if p.status == "approved"]
    if not approved:
        return {}
    inputs = {p.proposal_id: _delivery_inputs(p, r, f) for p, r, f in approved}
    current = session.scalar(
        select(Build)
        .join(CurrentRelease, CurrentRelease.release_id == Build.release_id)
        .where(CurrentRelease.project_id == pid, Build.project_id == pid)
        .options(undefer(Build.manifest))
    )
    view = (
        parse_manifest_dict(
            current.manifest,
            expected_project_id=pid,
            expected_c_commit=current.c_commit,
            expected_digest=current.published_digest,
            require_digest=True,
        )
        if current
        else {}
    )
    if current and view is None:
        return {
            p.proposal_id: RevisionDelivery(current_release=current.release_id).waiting(
                "recovery_incomplete"
            )
            for p, _, _ in approved
        }
    nodes, blocks = {}, {}
    project = session.get(Project, pid)
    affected = {ref for entry in inputs.values() for ref in entry["affected"]}
    if current and affected:
        try:
            view, nodes, blocks = delivery_view(
                session,
                pid,
                view,
                affected,
                actor_user_id=actor.user.user_id,
                permission="distill:manage",
            )
        except (KeyError, TypeError, ValueError, AttributeError, AppError):
            return {
                p.proposal_id: RevisionDelivery(current_release=current.release_id).waiting(
                    "recovery_incomplete"
                )
                for p, _, _ in approved
            }

    job = BackgroundJob
    event_ids = {i["event_id"] for i in inputs.values() if i["event_id"]}
    events = {
        j.job_id: j
        for j in session.execute(
            select(
                job.job_id,
                job.project_id,
                job.kind,
                job.user_id,
                job.state,
                job.error_code,
                job.dedupe_key,
                job.payload_json,
                job.result_json,
            ).where(job.project_id == pid, job.job_id.in_(event_ids))
        )
    }
    payloads = {
        key: payload
        for key, j in events.items()
        if j.kind == "s07_build" and (payload := _build_payload(j)) is not None
    }
    outcomes = {key: _parse_event_outcome(j.result_json) for key, j in events.items()}
    targets = {
        key: outcome.get("merged_into")
        or (outcome.get("attempt_job_id") if "base_commit_sha" in payloads[key] else key)
        for key, outcome in outcomes.items()
        if key in payloads and outcome is not None
    }
    builds, latest = _page_builds(session, pid, inputs, targets, payloads, outcomes)
    release = current.release_id if current else None
    rolled_back = (
        set(session.scalars(select(Rollback.previous).filter_by(project_id=pid, target=release)))
        if release
        else set()
    )
    groups = {}
    by_job = {}
    for row in session.execute(
        select(
            Member.proposal_id, Member.revision, Group.state, Group.group_id, Group.commit_job_id
        )
        .join(Group, Group.group_id == Member.group_id)
        .where(Group.project_id == pid, Member.project_id == pid, Member.proposal_id.in_(inputs))
        .order_by(Member.added_at.desc(), Group.group_id.desc())
    ):
        groups.setdefault((row.proposal_id, row.revision), row.state)
        by_job[row.group_id, row.commit_job_id] = row.state
    reconcile = session.scalar(
        select(ZoneCCommitRun.commit_run_id)
        .filter_by(project_id=pid, status="needs_reconcile")
        .limit(1)
    )
    summaries = {}
    pending = []
    for p, rev, _ in approved:
        key = p.proposal_id
        data = inputs[key]
        eid, commit = data["event_id"], data["commit"]
        result = summaries[key] = RevisionDelivery(current_release=release)
        hidden, eligible = release_eligibility(result, view, nodes, blocks, data["affected"])
        if not eid:
            state = groups.get((key, rev.revision))
            if p.commit_status == "approved":
                result.waiting("handoff_required")
            elif state and state != "COMMITTED":
                result.waiting("group_" + state.lower())
            elif reconcile:
                result.waiting("commit_reconcile_required")
            continue
        event = events.get(eid)
        if event and event.kind == "zone_c_commit":
            _commit_progress(session, pid, result, event)
            state = by_job.get((result.group_id, eid))
            if state and state != "COMMITTED":
                result.waiting("group_" + state.lower())
            continue
        if (
            not event
            or not commit
            or outcomes.get(eid) is None
            or not _valid_build_payload(event, payloads.get(eid), p, rev)
        ):
            result.waiting("recovery_incomplete")
            continue
        payload, outcome, target = payloads[eid], outcomes[eid], targets[eid]
        if outcome.get("source_revoked") or (
            event.state == "failed" and event.error_code == "SOURCE_REVOKED"
        ):
            result.state = event.state
            result.waiting("source_revoked")
            continue
        if outcome.get("manual_publish") and (not current or current.c_commit != commit):
            result.waiting("publish_required")
            continue
        build = builds.get(target)
        if "base_commit_sha" in payload:
            result.state = event.state
            if target:
                if not build or not merged_build_covers(
                    session,
                    pid,
                    payload,
                    commit,
                    build.c_commit,
                    build.manifest,
                    build.kind,
                    target_digest=build.published_digest,
                    target_stage=build.stage,
                ):
                    result.waiting("recovery_incomplete")
                    continue
                result.state = build.state
            result.effective = bool(
                current and event.state == "succeeded" and covered(payload, view)
            )
        else:
            if outcome.get("merged_into"):
                if not build or not merged_build_covers(
                    session,
                    pid,
                    payload,
                    commit,
                    build.c_commit,
                    build.manifest,
                    build.kind,
                    target_digest=build.published_digest,
                    target_stage=build.stage,
                ):
                    result.waiting("recovery_incomplete")
                    continue
            sha = (build and build.c_commit) or commit
            build = latest.get(sha)
            result.state = build.state if build else event.state
            if build and current:
                result.effective = (
                    covered(payload, view)
                    if payload.get("group_id")
                    else bool(
                        release and build.release_id == release and result.state == "succeeded"
                    )
                )
        result.stage = build.stage if build else None
        if result.effective and hidden:
            result.effective = False
            result.waiting("source_revoked")
            continue
        if result.effective and eligible:
            result.eligibility = "eligible"
        result.waiting_reason = _build_wait(result, build, rolled_back)
        if not build and result.waiting_reason == "dispatch_pending":
            if "commit_sha" in payload and payload["commit_sha"] != project.git_head:
                result.waiting("event_superseded")
            elif not release:
                result.waiting("initial_full_build_required")
            else:
                pending.append((event, result))
    if pending:
        reasons = _pending_reasons(
            session,
            pid,
            [j for j, _ in pending],
            current,
            view,
            {j.job_id: payloads[j.job_id] for j, _ in pending},
        )
        for event, result in pending:
            result.waiting(reasons.get(event.job_id, "recovery_incomplete"))
    return summaries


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
    with read_snapshot(engine) as session:
        clustering.authorize(session, project_id, actor.user.user_id)
        p, r = DistillationProposal, DistillationRevision
        stmt = select(p).where(p.project_id == project_id)
        if source is not None:
            if source not in ALLOWED_PROPOSAL_SOURCES:
                _require_project(session, project_id)
                raise AppError.invalid(
                    "DISTILL_INVALID_SOURCE", f"Unsupported proposal source '{source}'"
                )
            origin = EvolutionRevisionSource
            stmt = stmt.where(
                (p.source == source)
                | select(origin.id)
                .where(
                    origin.project_id == project_id,
                    origin.proposal_id == p.proposal_id,
                    origin.revision_id == r.revision_id,
                    origin.source_type == source,
                )
                .exists()
            )
        if status is not None:
            stmt = stmt.where(p.status == status)
        stmt = stmt.join(
            r,
            (r.proposal_id == p.proposal_id)
            # Both keys are non-null. Keep this check separate from the lookup on the
            # unique (proposal_id, revision) key when PostgreSQL statistics lag a batch.
            & r.project_id.is_not_distinct_from(p.project_id)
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
            stmt = stmt.where(
                r.files_json.contains('"file_path": "' + prefix + "/", autoescape=True)
                | r.files_json.contains('"file_path":"' + prefix + "/", autoescape=True)
            )
        total = session.scalar(
            stmt.with_only_columns(func.count())
            .select_from(p)
            .join(Project, Project.project_id == p.project_id)
        )
        if not total:
            _require_project(session, project_id)
            return [], 0
        # Defer the editor-only fields when rendering queue cards.
        stmt = (
            stmt.add_columns(r)
            .options(
                defer(p.field_pairs_json),
                defer(r.field_pairs_json),
                defer(r.decision_rationale),
                defer(r.summary_note),
            )
            .order_by(p.updated_at.desc(), p.proposal_id)
        )
        if page_size is not None:
            offset = (page - 1) * page_size
            if offset >= total:
                return [], total
            stmt = stmt.offset(offset).limit(page_size)
        rows = [(p, r, _review_fields(r, p, card=True)) for p, r in session.execute(stmt)]
        attribution = _page_sources(session, project_id, rows)
        deliveries = _page_delivery(session, project_id, actor, rows)
        return [
            _build_proposal_summary(
                p, r, fields, attribution[p.proposal_id], deliveries.get(p.proposal_id)
            )
            for p, r, fields in rows
        ], total


def _proposal_revision(
    session, project_id, proposal_id, revision=DistillationProposal.current_revision
):
    p, r = DistillationProposal, DistillationRevision
    row = session.execute(
        select(p, r)
        .join(Project, Project.project_id == p.project_id)
        .outerjoin(r, (r.proposal_id == p.proposal_id) & (r.revision == revision))
        .where(p.proposal_id == proposal_id, p.project_id == project_id)
    ).one_or_none()
    if row is None:
        _require_project(session, project_id)
        raise AppError.not_found("DISTILL_PROPOSAL_NOT_FOUND", "Distillation proposal not found")
    return row


def get_distillation_item(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    actor: SessionData,
) -> DistillationProposalDetail:
    """Return full proposal details including diffs, frozen snapshots, and review history."""
    require_permission(actor, "distill:manage", project_id=project_id)
    clustering.sync_before_review(engine, project_id, actor)
    with read_snapshot(engine) as session:
        proposal, latest = _proposal_revision(session, project_id, proposal_id)
        return _build_proposal_detail(session, proposal, latest, viewer=actor)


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
    clustering.sync_before_review(engine, project_id, actor)
    with database_session(engine) as session:
        proposal, rev = _proposal_revision(session, project_id, proposal_id, revision)
        if rev is None:
            raise AppError.not_found(
                "DISTILL_REVISION_NOT_FOUND",
                f"Revision {revision} not found for proposal '{proposal_id}'",
            )
        sources = clustering.revision_sources(session, rev, actor.user.user_id)
        return _history_record(
            DistillationRevisionDetail,
            rev,
            proposal_id=proposal_id,
            project_id=project_id,
            source=proposal.source,
            revision_sources=sources,
            personal_verification=_verification_summary(sources, rev.revision),
            **_review_detail_fields(rev, proposal, _review_fields(rev, proposal)),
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
    grain_permission: str = "distill:manage",
) -> DistillationProposalDetail:
    if (
        project.project_type == "warehouse"
        and prepared_files
        and "evidence_parents" not in impact_summary
    ):
        impact_summary["evidence_parents"] = approved_evidence.parents(
            session, project, prepared_files
        )
    ctx = _resolve_frozen_project_context(session, project, source=source)
    match = None
    if (
        not previous
        and source in ("migration", "manual", "gaps", "correction")
        and len(prepared_files) == 1
        and prepared_files[0]["operation"] != "delete"
        and impact_summary.get("changed_keys")
        and not impact_summary.get("topic_evidence")
        and not (conflicts or ambiguities or clarifications or decision_rationale)
        and all(p["status"] == "RESOLVED" for p in pending_items)
        and clustering.can_manage(actor, project.project_id)
    ):
        from .proposal_merge import distinct, matching_migration

        match = matching_migration(
            session,
            project.project_id,
            source,
            request_id,
            ctx,
            manifest_sha256,
            impact_summary,
            evidence_refs,
            evidence_items,
        )
        if match:
            previous, prior, runs = match
            impact_summary["merged_sources"] = [
                dict(
                    source=previous.source,
                    title=previous.title,
                    summary=previous.summary,
                    user_id=previous.created_by_user_id,
                    revision=1,
                ),
                dict(
                    source=source,
                    title=title,
                    summary=summary,
                    user_id=actor.user.user_id,
                    revision=2,
                ),
            ]
            evidence_refs = distinct(json.loads(prior.evidence_refs_json) + evidence_refs)
            evidence_items = distinct(json.loads(prior.evidence_items_json) + evidence_items)
            other_source = previous.source if source == "migration" else source
            if other_source == "manual":
                manual = impact_summary["merged_sources"][0 if previous.source == "manual" else 1]
                anchor = EvidenceAnchorInput(
                    source_type="manual",
                    version_id=str(manual["revision"]),
                    excerpt=manual["summary"] or manual["title"],
                )
                manual["source_id"] = anchor.evidence_id
                evidence_items.append(anchor.model_dump())
            pending_items = distinct(json.loads(prior.pending_items_json) + pending_items)
            field_pairs = distinct(json.loads(prior.field_pairs_json) + field_pairs)
            summary_note = "跨来源合并相同变更，保留双方证据，待人工审校"
            if previous.source == "migration":
                from .synthesis_preview import advance_review

                advance_review(session, previous, 1)
            previous.source = source = "migration"
            previous.summary = summary_note
            previous.field_pairs_json = json.dumps(field_pairs, ensure_ascii=False)
    if source != "migration" and prepared_files:
        _check_active_metric_conflicts(session, project.project_id, impact_summary)
    _freeze_contracts(session, project.project_id, ctx, prepared_files, impact_summary)
    freeze_diff(session, project.project_id, prepared_files, impact_summary)
    frozen = _freeze_evidence(
        ctx,
        impact_summary=impact_summary,
        evidence_refs=evidence_refs,
        evidence_items=evidence_items,
        pending_items=pending_items,
        conflicts=conflicts,
        field_pairs=field_pairs,
        ambiguous_candidates=ambiguities,
        clarifications=clarifications,
        decision_rationale=decision_rationale.strip(),
    )
    fingerprint = _compute_evidence_fingerprint(
        source=source,
        evidence_refs=evidence_refs,
        field_pairs=field_pairs,
        manifest_sha256=manifest_sha256,
        evidence_sha256=frozen["evidence_sha256"],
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
        raise AppError.conflict(
            "DISTILL_DUPLICATE_REJECTED_EVIDENCE",
            f"Identical evidence was already rejected in proposal "
            f"'{rejected_dup.proposal_id}'; reopen it instead of creating a duplicate",
        )

    cases, sources = [], []
    if clustering.can_manage(actor, project.project_id):
        cases, sources = clustering.collect_sources(
            session, project.project_id, actor.user.user_id, evidence_refs, evidence_items
        )
        if any(
            case.active_proposal_id
            and (not previous or previous.proposal_id != case.active_proposal_id)
            for case in cases
        ):
            raise AppError.conflict("CASE_PROPOSAL_ACTIVE", "事项已有活动提案，请在原提案上补证")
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
        evidence_refs_json=frozen["evidence_refs_json"],
        field_pairs_json=frozen["field_pairs_json"],
        affected_metrics_json=json.dumps(affected_metrics, ensure_ascii=False),
        ambiguous_candidates_json=frozen["ambiguous_candidates_json"],
        clarifications_json=frozen["clarifications_json"],
        created_by_user_id=actor.user.user_id,
        created_by_username=actor.user.username,
        created_at=ts,
        updated_at=ts,
    )
    if previous:
        proposal.current_revision += 1
        proposal.evidence_fingerprint = fingerprint
        proposal.evidence_refs_json = frozen["evidence_refs_json"]
        proposal.updated_at = ts
    revision = _new_revision(
        proposal, actor, ts, prepared_files, base_commits, manifest_sha256, frozen, summary_note
    )
    session.add(proposal)
    session.flush()
    session.add(revision)
    if match:
        from .proposal_merge import merged_revision_sources

        sources = merged_revision_sources(
            session, actor.user.user_id, prior, runs, sources, other_source, ts
        )
    if sources:
        session.flush()
        for case in cases:
            case.active_proposal_id = proposal_id
            case.state = "CONFLICTED" if case.conflict_flag else "NEEDS_REVIEW"
            case.updated_at = ts
            case.generation += 1
        clustering.freeze_revision_sources(
            session,
            project_id=project.project_id,
            actor_user_id=actor.user.user_id,
            proposal_id=proposal_id,
            revision=revision.revision,
            sources=sources,
        )
    _record_audit(
        session,
        actor,
        action="distillation_draft_saved" if previous else "distillation_proposal_created",
        outcome="success",
        request_id=request_id,
        now=ts,
        reason_code=f"{proposal_id}:{source}",
    )
    session.flush()
    return _build_proposal_detail(
        session, proposal, revision, viewer=actor, grain_permission=grain_permission
    )


def _proposal_idempotency_digest(payload: CreateProposalRequest) -> str:
    """Compute a stable SHA-256 digest over client-supplied fields, ignoring random default IDs."""
    raw = payload.model_dump(mode="json", exclude_unset=True)
    for field_name, id_key in (
        ("evidence_items", "evidence_id"),
        ("pending_items", "item_id"),
        ("conflicts", "conflict_id"),
    ):
        models = getattr(payload, field_name, None)
        dumped = raw.get(field_name)
        if isinstance(models, list) and isinstance(dumped, list):
            for model_item, item_dict in zip(models, dumped, strict=False):
                if isinstance(item_dict, dict) and id_key not in model_item.model_fields_set:
                    item_dict.pop(id_key, None)
    canonical = json.dumps(raw, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


_VALID_PROPOSAL_RECEIPT_PERMS = frozenset(
    {
        "knowledge:assets",
        "distill:manage",
        "distill:manage,knowledge:assets",
    }
)


def create_distillation_proposal(
    engine: Engine,
    *,
    project_id: str,
    actor: SessionData,
    payload: CreateProposalRequest,
    request_id: str,
    client_request_id: str | None = None,
    allow_internal_source: bool = False,
    now: datetime | None = None,
) -> DistillationProposalDetail:
    """Create a multi-file review proposal with frozen snapshots and evidence."""
    if payload.source == "b_zone_alignment" and not allow_internal_source:
        raise AppError.invalid(
            "INVALID_PROPOSAL_SOURCE", "手工提案请使用 source='manual'，B-C 对齐请发起对齐扫描"
        )
    receipt_id = None
    digest = ""
    if client_request_id is not None:
        if not re.fullmatch(r"[a-zA-Z0-9._:-]{1,128}", client_request_id):
            raise AppError.invalid("INVALID_IDEMPOTENCY_KEY", "送审请求标识无效")
        scope = json.dumps([project_id, actor.user.user_id, client_request_id])
        receipt_id = "proposal_" + hashlib.sha256(scope.encode()).hexdigest()[:55]
        digest = _proposal_idempotency_digest(payload)
    permission = "knowledge:assets" if payload.source == "manual" else "distill:manage"
    require_permission(actor, permission, project_id=project_id)
    clustering.sync_before_review(engine, project_id, actor)
    ts = _utc_now(now)
    with create_session_factory(engine).begin() as session:
        if payload.unassigned_metric and engine.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        actor = lock_revision_actor(session, project_id, actor, permission)
        grants = require_permission(actor, permission, project_id=project_id)
        required_perms: set[str] = {permission}
        if payload.unassigned_metric:
            require_permission(actor, "distill:manage", project_id=project_id)
            required_perms.add("distill:manage")
        if payload.topic_bindings or payload.evidence_release_id:
            require_permission(actor, "distill:manage", project_id=project_id)
            require_permission(actor, "knowledge:assets", project_id=project_id)
            required_perms.update({"distill:manage", "knowledge:assets"})
        if payload.evidence_base_sha256 and not payload.evidence_release_id:
            raise approved_evidence.stale()
        project = _require_zone_c_project(session, project_id, require_writable=True)
        # The project write lock covers both the receipt lookup and the proposal insert.
        receipt = session.get(AuthAuditLog, receipt_id) if receipt_id else None
        can_manage = bool({"admin:platform", "distill:manage"}.intersection(grants))
        if receipt:
            if receipt.reason_code != digest:
                raise AppError.conflict("IDEMPOTENCY_KEY_REUSED", "送审请求标识已用于其他内容")
            # Re-verify every permission that the original operation required (including
            # dual-permission file-based re-attestation / approved-evidence reuse).
            # Fail closed on any missing, empty-segment, unknown, or insufficient permission set.
            if receipt.legacy_key not in _VALID_PROPOSAL_RECEIPT_PERMS:
                raise AppError.forbidden(
                    "IAM_PERMISSION_DENIED", "送审回执权限范围缺失，请重新提交"
                )
            stored_perms = set(receipt.legacy_key.split(","))
            if not required_perms.issubset(stored_perms):
                raise AppError.forbidden(
                    "IAM_PERMISSION_DENIED", "送审回执权限范围不足，请重新提交"
                )
            for req_perm in sorted(stored_perms):
                require_permission(actor, req_perm, project_id=project_id)
            proposal = _require_proposal(session, project_id, receipt.target_id)
            if can_manage:
                result = _build_proposal_detail(
                    session, proposal, viewer=actor, grain_permission=permission
                )
            else:
                # Replaying with creation-only permission returns only the initial creation
                # receipt (payload + revision 1) without disclosing later edits or reviews.
                initial_rev = session.scalar(
                    select(DistillationRevision).filter_by(
                        proposal_id=proposal.proposal_id, revision=1
                    )
                )
                if initial_rev is None:
                    raise AppError.not_found(
                        "DISTILL_REVISION_NOT_FOUND", "Proposal revision not found"
                    )
                result = _build_proposal_detail(
                    session,
                    proposal,
                    initial_rev,
                    viewer=actor,
                    grain_permission=permission,
                ).model_copy(
                    update={
                        "title": payload.title,
                        "summary": payload.summary,
                        "status": "pending_review",
                        "current_revision": 1,
                        "approved_revision": None,
                        "approved_by_username": None,
                        "approved_at": None,
                        "rejected_revision": None,
                        "rejected_by_username": None,
                        "rejected_reason": None,
                        "rejected_at": None,
                        "commit_status": None,
                        "committed_sha": None,
                        "committed_revision": None,
                        "committed_at": None,
                        "commit_job_id": None,
                        "build_job_id": None,
                        "commit_error_code": None,
                        "commit_error_message": None,
                        "commit_conflict_details": None,
                        "delivery_summary": None,
                        "delivery": None,
                        "updated_at": _format_utc(proposal.created_at),
                        "revisions": _build_initial_revisions(initial_rev),
                        "decisions": [],
                    }
                )
        else:
            clustering.ensure_current(session, project_id, actor)
            if payload.evidence_release_id:
                payload = payload.model_copy(
                    update={
                        "files": approved_evidence.release_files(session, project, actor, payload)
                    }
                )
            if payload.unassigned_metric:
                session.refresh(project, with_for_update=True)
                result = _unassigned(session, project, actor, payload, request_id, ts)
            elif payload.files:
                result = _register_draft(
                    session,
                    project,
                    actor,
                    payload,
                    request_id,
                    ts,
                    grain_permission=permission,
                    required_perms=required_perms,
                )
            else:
                raise AppError.invalid("DISTILL_EMPTY_FILES", "请选择文件或待归属指标")
            if receipt_id:
                session.add(
                    AuthAuditLog(
                        audit_id=receipt_id,
                        legacy_key=",".join(sorted(required_perms)),
                        action="distillation_proposal_receipt",
                        outcome="success",
                        project_id=project_id,
                        target_id=result.proposal_id,
                        reason_code=digest,
                        actor_user_id=actor.user.user_id,
                        actor_username=actor.user.username,
                        request_id=request_id,
                        created_at=ts,
                    )
                )
        if not can_manage and "topic_evidence" in result.impact_summary:
            # A writer can submit a topic without access to the restricted review ledger.
            result.impact_summary.pop("topic_evidence")
        return result


def _build_initial_revisions(initial_rev: DistillationRevision) -> list[ProposalRevisionSummary]:
    return [_history_record(ProposalRevisionSummary, initial_rev)]


def _pending_definition(metric):
    data = metric.model_dump(exclude_none=True)
    if not data["knowledge_refs"]:
        del data["knowledge_refs"]
    return data


def _merge_unassigned_items(ref, saved, incoming):
    """Preserve historical anchors and append only the first copy of each new source."""

    def identity(item):
        return json.dumps({k: v for k, v in item.items() if k != "evidence_id"}, sort_keys=True)

    additions = {}
    for anchor in incoming:
        item = dict(anchor.model_dump(), target_ref=ref)
        additions.setdefault(identity(item), item)
    for item in saved:
        if not additions:
            break
        additions.pop(identity(item), None)
    return [*saved, *additions.values()]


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
        raise AppError.invalid("INVALID_PENDING_METRIC", "待归属本体提案须单独提交指标及证据")
    try:
        check_scalars(metric)
    except Invalid as exc:
        raise AppError.invalid("INVALID_PENDING_METRIC", str(exc)) from exc
    _require_free_ref(session, project, ref)
    old_refs, old_items = [], []
    proposal = None
    active = list(_active_metric_proposals(session, project.project_id, ref))
    if len(active) > 1:
        raise AppError.conflict("METRIC_REF_CONFLICT", "多个活跃提案使用同一指标标识，请人工复核")
    if active:
        proposal, rev, saved = active[0]
        if saved != metric:
            raise AppError.conflict("METRIC_REF_CONFLICT", "拟用标识已有不同口径，请人工复核")
        if json.loads(rev.files_json) or proposal.status == "approved":
            # A file-backed or approved revision is frozen. Never replace it with a fileless draft.
            return _build_proposal_detail(session, proposal, rev, viewer=actor)
        old_refs = json.loads(rev.evidence_refs_json)
        old_items = json.loads(rev.evidence_items_json)
    refs = list(dict.fromkeys(old_refs + payload.evidence_refs))
    items = _merge_unassigned_items(ref, old_items, payload.evidence_items)
    if proposal is not None and refs == old_refs and items == old_items:
        return _build_proposal_detail(session, proposal, rev, viewer=actor)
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
        previous=proposal,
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
        raise AppError.conflict("METRIC_REF_CONFLICT", "指标标识已被占用，请人工消解")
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
                raise AppError.conflict(
                    "METRIC_REF_CONFLICT", "指标标识已被活跃提案占用，请人工消解"
                )


def _expansion_requirements(impact):
    for candidate in impact.get("pending_expansions", []):
        item = PendingVerificationItemInput(
            target_ref=candidate["ref"], description=candidate["reason"]
        )
        yield dict(item.model_dump(), depends_on_metrics=candidate["depends_on_metrics"])


def _register_draft(
    session,
    project,
    actor,
    payload,
    request_id,
    ts,
    *,
    grain_permission: str = "distill:manage",
    required_perms: set[str] | None = None,
):
    """Register a validated draft in the caller's existing transaction."""
    if (
        not payload.files
        and payload.source in EVIDENCE_REQUIRED_SOURCES
        and any(p.description.startswith("unassigned:") for p in payload.pending_items)
    ):
        return _create_frozen_proposal_record(
            session,
            project=project,
            actor=actor,
            request_id=request_id,
            ts=ts,
            source=payload.source,
            title=payload.title,
            summary=payload.summary,
            prepared_files=[],
            base_commits={},
            manifest_sha256=manifest_digest([]),
            impact_summary={"review_only_blocker": True, "changed_keys": []},
            evidence_refs=payload.evidence_refs,
            evidence_items=[e.model_dump() for e in payload.evidence_items],
            pending_items=[p.model_dump() for p in payload.pending_items],
            conflicts=[c.model_dump() for c in payload.conflicts],
            field_pairs=[],
            ambiguities=[],
            clarifications={},
            decision_rationale="",
        )
    if payload.source == "b_zone_alignment" and project.project_type == "knowledge_only":
        raise AppError.invalid(
            "PROJECT_NO_WAREHOUSE_ZONE",
            "Pure knowledge projects cannot submit b_zone_alignment proposals",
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
            if required_perms is not None:
                required_perms.add("knowledge:assets")
            session.refresh(project)
            _require_zone_c_project(session, project.project_id, require_writable=True)
            if project.git_head != head:
                raise approved_evidence.stale()
            if payload.evidence_release_id:
                approved_evidence.check_release(session, project, payload)
            if payload.topic_bindings or payload.evidence_release_id:
                require_permission(actor, "distill:manage", project_id=project.project_id)
                if required_perms is not None:
                    required_perms.add("distill:manage")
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
    if duplicate or impact_summary.get("evidence_only"):
        if required_perms is not None:
            required_perms.update({"distill:manage", "knowledge:assets"})
    if duplicate:
        return _build_proposal_detail(
            session, duplicate, viewer=actor, grain_permission=grain_permission
        )
    if payload.evidence_release_id and not impact_summary.get("evidence_only"):
        raise approved_evidence.stale()
    if (
        payload.preview_manifest_sha256 is not None
        and payload.preview_manifest_sha256 != manifest_sha256
    ):
        raise AppError.conflict("SEMANTIC_BASE_COMMIT_CONFLICT", "预览基准已变化，请核对后重新预览")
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
        grain_permission=grain_permission,
    )


def _require_reconciled(engine, project, proposal, git_root):
    if proposal.commit_status == "evidence_only":
        raise approved_evidence.stale()
    if proposal.status != "approved" or proposal.committed_at:
        return
    repo = _resolve_git_adapter(engine, project, zone_c_git_root=git_root)
    if repo.get_head_sha() != (project.git_head or None):
        raise AppError.conflict(
            "COMMIT_RECONCILE_REQUIRED", "请先核对 Git 提交并完成补记，再重提修订"
        )


def _commit_run(session, project_id, proposal_id, revision):
    return session.scalar(
        select(ZoneCCommitRun).filter_by(
            project_id=project_id, proposal_id=proposal_id, revision=revision
        )
    )


def _active_commits(project_id, dedupe_key):
    return select(BackgroundJob).where(
        BackgroundJob.project_id == project_id,
        BackgroundJob.kind == "zone_c_commit",
        BackgroundJob.dedupe_key == dedupe_key,
        BackgroundJob.state.in_(ACTIVE_STATES),
    )


def _supersede_commit(session, project_id, proposal_id, prior_rev_num, ts):
    prior_run = _commit_run(session, project_id, proposal_id, prior_rev_num)
    if prior_run is not None and prior_run.status != "committed":
        prior_run.status = "superseded"
        prior_run.error_code = "PROPOSAL_REOPENED"
        prior_run.error_message = "Revision superseded before commit execution"
        prior_run.updated_at = ts

    reopen_dedupe = f"zone_c_commit:{proposal_id}:rev{prior_rev_num}"
    for pjob in session.scalars(_active_commits(project_id, reopen_dedupe)):
        pjob.state = "failed"
        pjob.lease_token = None
        pjob.lease_until = None
        pjob.error_code = "PROPOSAL_REOPENED"
        pjob.error_message = "Revision superseded before commit execution"
        pjob.updated_at = ts


def _require_proposal(session, project_id, proposal_id, *, lock=False) -> DistillationProposal:
    query = select(DistillationProposal).where(
        DistillationProposal.proposal_id == proposal_id,
        DistillationProposal.project_id == project_id,
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    proposal = session.scalar(query)
    if proposal is None:
        raise AppError.not_found("DISTILL_PROPOSAL_NOT_FOUND", "Distillation proposal not found")
    return proposal


def _expect_revision(proposal, expected):
    if proposal.current_revision != expected:
        raise AppError.conflict(
            "REVISION_CONFLICT",
            f"Expected revision {expected}, but current revision is {proposal.current_revision}",
        )


def _current_revision(session, proposal) -> DistillationRevision:
    rev = session.scalar(
        select(DistillationRevision).where(
            DistillationRevision.proposal_id == proposal.proposal_id,
            DistillationRevision.revision == proposal.current_revision,
        )
    )
    if rev is None:
        raise AppError.not_found(
            "DISTILL_REVISION_NOT_FOUND", "Current proposal revision not found"
        )
    return rev


def _reset_for_review(proposal: DistillationProposal) -> None:
    """A new revision inherits no approval, rejection or delivery state."""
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


def _rebase_review(session, refresh_run, settings, actor):
    if refresh_run:
        from .synthesis_preview import rebase_preview

        session.flush()
        rebase_preview(session, refresh_run, settings, actor.user.user_id)


def _file_commits(session, project_id, paths):
    rows = session.execute(
        select(ZoneCFile.file_path, ZoneCFile.commit_sha).where(
            ZoneCFile.project_id == project_id, ZoneCFile.file_path.in_(paths)
        )
    )
    return dict(rows.all())


def _saved_file_inputs(files):
    return [
        FileChangeInput(
            file_path=f["file_path"],
            operation=f.get("operation", "update"),
            yaml_content=f["yaml_content"],
        )
        for f in files
    ]


def _manual_source_ids(merged):
    return {s["source_id"] for s in merged if s["source"] == "manual" and s.get("source_id")}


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
    clustering.sync_before_review(engine, project_id, actor)
    with database_session(engine) as session, session.begin():
        from .synthesis_locks import prepare

        prep_docs = set()
        if payload.evidence_refs or payload.evidence_items or payload.conflicts:
            prep_docs = {
                doc
                for doc, _ in _zone_a_anchors(
                    payload.evidence_refs or [],
                    [item.model_dump() for item in (payload.evidence_items or [])],
                    [cf.model_dump() for cf in (payload.conflicts or [])],
                )
            }
        prep_docs.update(
            span.doc_id
            for binding in payload.topic_bindings
            for span in binding.source_evidence_refs
        )
        prepare(
            session,
            project_id,
            {proposal_id},
            preview=bool(payload.preview_id),
            documents=prep_docs,
        )
        actor = lock_revision_actor(session, project_id, actor, "distill:manage")
        clustering.ensure_current(session, project_id, actor)
        project = _require_zone_c_project(session, project_id, require_writable=True)
        cases = clustering.proposal_cases(session, project_id, proposal_id, actor)
        proposal = _require_proposal(session, project_id, proposal_id, lock=True)
        from semantica_agent.modules.semantics.commit_groups import reject_held

        reject_held(session, project_id, proposal_id, actor, permission="distill:manage")
        _expect_revision(proposal, payload.expected_revision)
        current_rev = _current_revision(session, proposal)
        current_impact = verify_review_evidence(current_rev)
        originals, bases = reviewed_files(current_rev)
        ontology_bases = {path: sha for path, sha in bases.items() if path.startswith("ontology/")}
        if ontology_bases:
            live = _file_commits(session, project_id, ontology_bases)
            for path, expected in ontology_bases.items():
                if live.get(path) != expected:
                    raise AppError.conflict(
                        "BASE_COMMIT_STALE",
                        "所属本体已变化，请重载复核",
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
            raise AppError.conflict("DISTILL_PROPOSAL_NOT_PENDING", "请先重开审校")
        preview_id = payload.preview_id
        if preview_id or reset:
            if proposal.status != "pending_review":
                raise AppError.conflict("DISTILL_PROPOSAL_NOT_PENDING", "仅可修改待审稿")
            if preview_id:
                from .regeneration import validate_preview

                if payload.model_fields_set - {"preview_id", "expected_revision"}:
                    raise AppError.invalid("INVALID_PREVIEW", "采纳时不能另附改动")
                require_permission(actor, "ask:chat", project_id=project_id)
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
                raise AppError.invalid("ONTOLOGY_REQUIRED", "请选择归属本体，保留原提案口径与证据")
            docs = _require_free_ref(
                session, project, unassigned["ref"], binding_proposal=proposal_id
            )
            if path not in docs:
                raise AppError.invalid("ONTOLOGY_REQUIRED", "归属本体不存在")
            doc = docs[path]
            doc.setdefault("annotations", {}).setdefault(
                "semantica", {"schema_version": 1}
            ).setdefault("pending_metrics", []).append(unassigned)
            payload.files = [FileChangeInput(file_path=path, structured_doc=doc)]
        if (
            current_impact.get("review_only_blocker")
            and payload.files
            and not originals
            and any(
                p.get("description", "").startswith("unassigned:")
                for p in _json_objects(current_rev.pending_items_json)
            )
        ):
            require_permission(actor, "knowledge:assets", project_id=project_id)
            domains = {c.domain_key for c in cases if c.owner_user_id and c.domain_key}
            paths = set(
                session.scalars(
                    select(clustering.DomainAssignment.ontology_file_path)
                    .filter_by(project_id=project_id)
                    .where(clustering.DomainAssignment.domain_key.in_(domains))
                )
            )
            if not paths or any(f.file_path not in paths for f in payload.files):
                raise AppError.conflict("DOMAIN_REQUIRED", "请先指定业务域负责人并使用所属本体")
            current_impact.pop("review_only_blocker")
        if current_impact.get("review_only_blocker"):
            if payload.files is not None:
                raise AppError.conflict(
                    "DISTILL_REVIEW_ONLY_BLOCKED",
                    "只审阻断提案不支持直接附加提交文件，请补齐依据或驳回后重建",
                )
            prepared_files, base_commits = [], {}
            manifest_sha256, impact_summary = manifest_digest([]), dict(current_impact)
        else:
            if payload.files is not None:
                if proposal.source == "manual":
                    require_permission(actor, "knowledge:assets", project_id=project_id)
                if not payload.files:
                    raise AppError.invalid(
                        "DISTILL_EMPTY_FILES", "Revision must include at least one file change"
                    )
            prepared_files, base_commits, manifest_sha256, impact_summary = (
                _validate_and_prepare_files(
                    session=session,
                    project=project,
                    manual=proposal.source == "manual",
                    draft=True,
                    actor=actor,
                    file_inputs=payload.files
                    if payload.files is not None
                    else _saved_file_inputs(originals),
                )
            )
            if payload.files is not None:
                _check_active_metric_conflicts(
                    session, project.project_id, impact_summary, exclude_proposal=proposal_id
                )

        if (
            payload.preview_manifest_sha256 is not None
            and manifest_sha256 != payload.preview_manifest_sha256
        ):
            raise AppError.conflict("BASE_COMMIT_STALE", "预览所用文件已变化，请重新核对")
        for original in originals:
            if scenario_ref := original.get("scenario_ref"):
                from semantica_agent.modules.semantics.scenario_drafts import require_local_edit

                path = original["file_path"]
                target = next((f for f in prepared_files if f["file_path"] == path), None)
                if not target or target["base_commit"] != original["base_commit"]:
                    raise AppError.conflict(
                        "BASE_COMMIT_STALE",
                        "所属本体已变化，请重载复核",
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
        if merged := json.loads(current_rev.impact_summary_json).get("merged_sources"):
            impact_summary["merged_sources"] = merged
        old_refs = _revision_evidence_refs(current_rev, proposal)
        old_items = _json_objects(current_rev.evidence_items_json)
        old_conflicts = _json_objects(current_rev.conflicts_json)
        ev_refs = list(payload.evidence_refs) if payload.evidence_refs is not None else old_refs
        ev_items = (
            [ev.model_dump() for ev in payload.evidence_items]
            if payload.evidence_items is not None
            else old_items
        )
        if merged and payload.evidence_items is not None:
            manual_ids = _manual_source_ids(merged)
            preserved = {
                item["evidence_id"]
                for item in ev_items
                if item["evidence_id"] in manual_ids
                and item["source_type"] == "manual"
                and item in old_items
            }
            if not manual_ids.issubset(preserved):
                raise AppError.conflict("INVALID_SOURCE", "合并修订必须保留手工提案来源")
        pending_items = (
            [pi.model_dump() for pi in payload.pending_items]
            if payload.pending_items is not None
            else _json_objects(current_rev.pending_items_json)
        )
        conflicts = (
            [cf.model_dump() for cf in payload.conflicts]
            if payload.conflicts is not None
            else old_conflicts
        )
        from .batch import preserve_requirements
        from .regeneration_sources import verified_inputs

        verify_zone_a = not (preview_id or payload.evidence_items is not None)
        if cases:
            base_sources = clustering.revision_sources(
                session, current_rev, actor.user.user_id, verify=True
            )
            extended = clustering.extend_sources(
                session, project_id, proposal_id, base_sources, cases=cases
            )
            sources, _ = verified_inputs(
                session,
                proposal,
                current_rev,
                actor.user.user_id,
                require_current=False,
                sources=extended,
                verify_zone_a=verify_zone_a,
            )
        else:
            sources, _ = verified_inputs(
                session,
                proposal,
                current_rev,
                actor.user.user_id,
                require_current=False,
                verify_zone_a=verify_zone_a,
            )
        if payload.evidence_items is not None:
            sources = clustering.replace_anchors(sources, old_items, ev_items)
        decisions = {}
        if payload.resolution_ops:
            check_origin(session, project, proposal, actor, sources=sources)
            _require_fresh_zone_a_evidence(
                session, project_id, current_rev, old_refs, old_items, old_conflicts
            )
            decisions = _resolve_ops(payload, current_rev, pending_items, conflicts, sources)
            if project.project_type == "warehouse":
                from semantica_agent.modules.semantics.join_proofs import require_join_reports

                require_join_reports(
                    session,
                    project,
                    prepared_files,
                    current_rev.b_snapshot_ref,
                    actor_user_id=actor.user.user_id,
                    grain_permission="distill:manage",
                )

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
        before = (project.git_head, proposal.status, proposal.committed_at)
        session.refresh(project)
        session.refresh(proposal)
        if (
            (proposal.source == "manual" and payload.files is not None)
            or payload.topic_bindings
            or payload.evidence_items is not None
            or current_impact.get("evidence_only")
        ):
            require_permission(actor, "knowledge:assets", project_id=project_id)
        if current_impact.get("evidence_only"):
            orig_bases = {f["file_path"]: f.get("base_commit") for f in originals}
            live_bases = _file_commits(session, project_id, orig_bases)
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
            raise AppError.conflict("REVISION_CONFLICT", "审校状态已变化，请刷新修订")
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
        _require_reconciled(engine, project, proposal, zone_c_git_root)
        ctx = _resolve_frozen_project_context(session, project, source=proposal.source)
        # Editing a rationale or re-sending the same anchors must not refresh their snapshot.
        anchors = _zone_a_anchors(ev_refs, ev_items, conflicts)
        synthesis = bool(preview_id and preview_id.startswith("synth_"))
        if (
            not synthesis
            and anchors
            and anchors == _zone_a_anchors(old_refs, old_items, old_conflicts)
        ):
            ctx["a_snapshot_ref"] = current_rev.a_snapshot_ref
        _freeze_contracts(session, project_id, ctx, prepared_files, impact_summary)
        freeze_diff(session, project_id, prepared_files, impact_summary)
        frozen = _freeze_evidence(
            ctx,
            impact_summary=impact_summary,
            evidence_refs=ev_refs,
            evidence_items=ev_items,
            pending_items=pending_items,
            conflicts=conflicts,
            field_pairs=field_pairs,
            ambiguous_candidates=ambiguities,
            clarifications=clean_clarifications,
            decision_rationale=rationale,
        )

        from types import SimpleNamespace

        prior = SimpleNamespace(
            project_id=project_id,
            proposal_id=proposal_id,
            source=proposal.source,
            current_revision=proposal.current_revision,
        )
        had_commit = bool(proposal.commit_job_id)
        refresh_run = None
        next_revision = proposal.current_revision + 1
        affected_metrics = list(impact_summary.get("affected_metrics") or [])

        note = payload.summary_note.strip() or f"Draft edited at rev {next_revision}"
        new_rev = _new_revision(
            proposal,
            actor,
            ts,
            prepared_files,
            base_commits,
            manifest_sha256,
            frozen,
            note,
            revision=next_revision,
        )
        session.add(new_rev)
        if sources:
            session.flush()
            clustering.freeze_revision_sources(
                session,
                project_id=project_id,
                actor_user_id=actor.user.user_id,
                proposal_id=proposal_id,
                revision=next_revision,
                sources=sources,
            )
            if decisions:
                clustering.stage_verification(session, new_rev, decisions, sources)
        session.flush()
        if preview_id:
            # Lock #120 SynthesisRun strictly after #100 Proposal and #110 Revision while
            # proposal.current_revision still matches expected_revision for preview lookup.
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
                raise AppError.conflict("INVALID_PREVIEW", "预览来源已变化")

        # Claim the revision only after revision persistence & preview adoption succeed.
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
            raise AppError.conflict(
                "REVISION_CONFLICT",
                f"Revision {payload.expected_revision} was superseded while saving",
            )

        clustering.snapshot_adopted_releases(session, proposal, current_rev, actor.user.user_id)
        _reset_for_review(proposal)
        proposal.current_revision = next_revision
        if payload.title is not None:
            proposal.title = payload.title.strip()
        if payload.summary is not None:
            proposal.summary = payload.summary.strip()
        proposal.evidence_refs_json = frozen["evidence_refs_json"]
        proposal.affected_metrics_json = json.dumps(affected_metrics, ensure_ascii=False)
        proposal.field_pairs_json = frozen["field_pairs_json"]
        proposal.ambiguous_candidates_json = frozen["ambiguous_candidates_json"]
        proposal.clarifications_json = frozen["clarifications_json"]
        proposal.evidence_fingerprint = _compute_evidence_fingerprint(
            source=proposal.source,
            evidence_refs=ev_refs,
            field_pairs=[x for x in field_pairs if isinstance(x, dict)],
            manifest_sha256=manifest_sha256,
            evidence_sha256=frozen["evidence_sha256"],
        )
        proposal.updated_at = ts
        clustering.reset_cases(cases, ts)
        if not synthesis:
            refresh_run = advance_review(session, prior, payload.expected_revision)
        if had_commit:
            _supersede_commit(session, project_id, proposal_id, payload.expected_revision, ts)
        _rebase_review(session, refresh_run, settings, actor)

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
                    # The scenario editor keeps the original YAML separately from the signed file.
                    if not f0.get("scenario_ref") or payload.files is not None:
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
            actor,
            action="distillation_draft_saved",
            outcome="success",
            request_id=request_id,
            now=ts,
            reason_code=f"{project_id}:{proposal_id}:rev{next_revision}",
        )
        session.flush()
        return _build_proposal_detail(session, proposal, new_rev, viewer=actor)


def check_origin(session, project, proposal, actor, *, sources=None):
    project_id = project.project_id
    proposal_id = proposal.proposal_id
    if proposal.source in {"conversation", "coldstart"}:
        from .feedback import PREFIXES, Feedback

        initial_refs = session.scalar(
            select(DistillationRevision.evidence_refs_json).where(
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == 1,
            )
        )
        primary = [
            ref
            for ref in _parse_json_list(initial_refs)
            if isinstance(ref, str) and ref.startswith(PREFIXES[proposal.source])
        ]
        if not primary or any(
            not (origin := session.get(Feedback, ref))
            or origin.channel != proposal.source
            or origin.project_id != project_id
            for ref in primary
        ):
            raise AppError.conflict("FEEDBACK_CHANGED", "无法确认扫描来源，请重新核对")
    if clustering.can_manage(actor, project_id):
        from .regeneration_sources import verified_inputs

        frozen, inputs = verified_inputs(
            session,
            proposal,
            _current_revision(session, proposal),
            actor.user.user_id,
            require_current=False,
            sources=sources,
        )
        if frozen and inputs and proposal.source != "b_zone_alignment":
            from semantica_agent.modules.builds.usecases import current_id

            from .feedback import check_scan_sources
            from .synthesis_preview import current_runs

            runs = current_runs(session, proposal, lock=False)
            refreshed = bool(
                runs
                and all(
                    r.previous_id and r.frozen.get("release_id") == current_id(session, project_id)
                    for r in runs
                )
            )
            for item in inputs:
                check_scan_sources(session, item, require_current=not refreshed)
            return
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
            primary = [
                ref
                for ref in refs
                if isinstance(ref, str) and ref.startswith(PREFIXES[proposal.source])
            ]
            if not primary or any(
                not (origin := session.get(Feedback, ref))
                or origin.channel != proposal.source
                or origin.project_id != project_id
                for ref in primary
            ):
                raise AppError.conflict("FEEDBACK_CHANGED", "无法确认扫描来源，请重新核对")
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
                if source and source.project_id != project_id:
                    raise AppError.conflict("FEEDBACK_CHANGED", "无法确认反馈归属")
                if source:
                    check_scan_sources(session, source, require_current=not reanalyzed)
                if source and source.details["proposal_id"] != proposal_id:
                    raise AppError.conflict("FEEDBACK_CHANGED", "已收到新反馈，请审阅最新候选")


def _recheck_dependencies(session, project, proposal, actor, current_rev, reviewed, raw_files):
    project_id = project.project_id
    live_ctx = _resolve_frozen_project_context(session, project, source=proposal.source)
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
        raise AppError.conflict("MAPPING_VERSION_STALE", "B1 快照已变化，请更新关联依据后再审批")
    _, _, manifest, live_impact = _validate_and_prepare_files(
        session=session,
        project=project,
        manual=proposal.source == "manual",
        actor=actor,
        file_inputs=_saved_file_inputs(raw_files),
    )

    contracts = json.loads(current_rev.impact_summary_json).get("dataset_contracts")
    if contracts is not None and contracts != _dataset_contracts(
        session, project_id, current_rev.b_snapshot_ref, raw_files
    ):
        raise AppError.conflict("MAPPING_VERSION_STALE", "数据集物理契约已变化，请重新审校")
    approved_evidence.check_parents(session, project, raw_files, reviewed)
    if reviewed.get("evidence_only"):
        approved_evidence.check_base(project, actor, current_rev, reviewed)
        reviewed = {
            k: v
            for k, v in reviewed.items()
            if k not in {"evidence_only", "evidence_changes", "evidence_parents"}
        }
    if manifest != current_rev.manifest_sha256 or not matches_review(reviewed, live_impact):
        raise AppError.conflict("BASE_COMMIT_STALE", "文件、关联依赖或影响范围已变化，请重新审校")
    from semantica_agent.modules.semantics.join_proofs import require_join_reports
    from semantica_agent.modules.semantics.ledger import require_promotions

    require_promotions(
        session,
        project,
        raw_files,
        current_rev.b_snapshot_ref,
        reviewed,
        revision=current_rev,
        actor_user_id=actor.user.user_id,
        grain_permission="distill:manage",
    )
    require_join_reports(
        session,
        project,
        raw_files,
        current_rev.b_snapshot_ref,
        actor_user_id=actor.user.user_id,
        grain_permission="distill:manage",
    )


def _review_decision(proposal, rev, actor, ts, action, comment) -> DistillationDecision:
    return DistillationDecision(
        decision_id=f"ddec_{uuid4().hex[:12]}",
        proposal_id=proposal.proposal_id,
        project_id=proposal.project_id,
        revision=rev.revision,
        action=action,
        reviewer_user_id=actor.user.user_id,
        reviewer_username=actor.user.username,
        comment=comment,
        manifest_sha256=rev.manifest_sha256,
        manifest_version=rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
        evidence_sha256=rev.evidence_sha256,
        base_c_commit=rev.base_c_commit,
        base_commits_json=rev.base_commits_json,
        created_at=ts,
    )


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
) -> tuple[DistillationProposal, DistillationRevision]:
    project_id = project.project_id
    cases = clustering.proposal_cases(session, project_id, proposal_id, actor)
    proposal = _require_proposal(session, project_id, proposal_id, lock=True)
    from semantica_agent.modules.semantics.commit_groups import reject_held

    reject_held(session, project_id, proposal_id, actor, permission="distill:manage")
    _expect_revision(proposal, payload.expected_revision)
    if proposal.status != "pending_review":
        raise AppError.conflict(
            "DISTILL_PROPOSAL_NOT_PENDING",
            f"Proposal is currently '{proposal.status}' and must be pending_review",
        )

    current_rev = _current_revision(session, proposal)

    if payload.action == "reject" and not payload.comment.strip():
        raise AppError.invalid("REJECTION_REASON_REQUIRED", "请填写驳回理由")
    if payload.action == "approve" and not payload.expected_manifest_sha256:
        raise AppError.invalid(
            "DISTILL_MANIFEST_REQUIRED", "Approval requires expected_manifest_sha256"
        )
    if (
        payload.expected_manifest_sha256 is not None
        and payload.expected_manifest_sha256 != current_rev.manifest_sha256
    ):
        raise AppError.conflict(
            "MANIFEST_HASH_MISMATCH",
            "Manifest hash mismatch: draft files or format differ from current rev",
        )
    if (
        (payload.action == "approve" and not payload.expected_evidence_sha256)
        or (
            payload.expected_evidence_sha256 is not None
            and payload.expected_evidence_sha256 != current_rev.evidence_sha256
        )
    ):
        raise AppError.conflict(
            "EVIDENCE_HASH_MISMATCH",
            "Evidence hash mismatch: frozen evidence changed since review loaded",
        )

    if payload.action == "approve":
        from .evidence_ledger import require_reviewed

        if not current_rev.base_c_commit or not current_rev.evidence_sha256:
            raise AppError.conflict(
                "BASELINE_REAPPROVAL_REQUIRED",
                "Historical revision lacks verifiable frozen baseline; "
                "save a new revision and re-review",
            )

        try:
            reviewed = verify_review_evidence(current_rev)
        except AppError:
            # A missing scan binding is more specific than a stale evidence digest.
            check_origin(session, project, proposal, actor)
            raise
        raw_files, recorded_base_commits = reviewed_files(current_rev)
        require_reviewed(session, proposal, actor.user.user_id, settings)
        if reviewed.get("review_only_blocker") or (
            not raw_files and not reviewed.get("evidence_only")
        ):
            raise AppError.conflict(
                "DISTILL_REVIEW_ONLY_BLOCKED", "只审阻断提案不含可执行文件，禁止直接批准或提交"
            )
        if any(f["file_path"].endswith(".md") for f in raw_files):
            if not auto_policy and payload.disclosure != "confirmed":
                raise AppError.conflict(
                    "TOPIC_DISCLOSURE_REQUIRED", "须确认专题可向项目知识读者披露，无法脱敏时请驳回"
                )
            verify_topics(session, current_rev, raw_files, reviewed, fresh=True)
            if not reviewed.get("changed_keys") and not reviewed.get("evidence_only"):
                raise AppError.conflict("TOPIC_NO_CHANGE", "无正文变更，无需提交")
        if recorded_base_commits:
            current_files = _file_commits(session, project_id, recorded_base_commits)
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

        _, open_conf, unresolved_pend, unresolved_ambs, missing_ev = _review_counts(
            proposal, _review_requirements(current_rev, proposal)
        )
        if open_conf > 0:
            raise AppError.conflict(
                "DISTILL_CONFLICT_UNRESOLVED",
                "Open evidence conflicts must be resolved with rationale before approve",
            )
        if unresolved_pend > 0:
            raise AppError.conflict(
                "DISTILL_BLOCKING_ITEMS_UNRESOLVED",
                "Unresolved required verification items block approval until RESOLVED",
            )
        if unresolved_ambs > 0:
            raise AppError.conflict(
                "CLARIFICATION_REQUIRED",
                "Ambiguous alignment candidates must be clarified before approving this proposal",
            )
        if missing_ev > 0:
            raise AppError.conflict(
                "DISTILL_EVIDENCE_REQUIRED",
                "Generated proposals require traceable evidence before approval",
            )

        check_origin(session, project, proposal, actor)
        _recheck_dependencies(session, project, proposal, actor, current_rev, reviewed, raw_files)
        proposal.status = "approved"
        proposal.approved_revision = proposal.current_revision
        proposal.approved_by_user_id = actor.user.user_id
        proposal.approved_by_username = actor.user.username
        proposal.approved_at = ts

    clustering.apply_decision(
        session,
        proposal,
        current_rev,
        cases,
        actor.user.user_id,
        payload.action == "approve",
        payload.comment,
        ts,
    )
    if payload.action == "approve" and reviewed.get("evidence_only"):
        approved_evidence.enqueue(session, proposal, current_rev, ts)
        audit_action = "distillation_proposal_approved"
    elif payload.action == "approve":
        commit = dict(
            project_id=project_id,
            proposal_id=proposal_id,
            revision=proposal.current_revision,
            manifest_sha256=current_rev.manifest_sha256,
            evidence_sha256=current_rev.evidence_sha256,
            base_c_commit=current_rev.base_c_commit,
        )
        commit_dedupe = f"zone_c_commit:{proposal_id}:rev{proposal.current_revision}"
        existing_job = session.scalar(_active_commits(project_id, commit_dedupe))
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
                    user_id=actor.user.user_id,
                    input_version=current_rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
                    payload_json=json.dumps(commit, sort_keys=True, separators=(",", ":")),
                    created_at=ts,
                    updated_at=ts,
                )
            )
            from semantica_agent.modules.jobs.dispatch import register

            register(session, job_id, project_id, "zone_c_commit")
        else:
            job_id = existing_job.job_id

        existing_run = _commit_run(session, project_id, proposal_id, proposal.current_revision)
        file_paths_json = json.dumps([f["file_path"] for f in raw_files], ensure_ascii=False)
        commit_msg = (payload.comment.strip() or proposal.title)[:240]
        if existing_run is None:
            session.add(
                ZoneCCommitRun(
                    commit_run_id=f"zcr_{uuid4().hex[:12]}",
                    **commit,
                    status="queued",
                    manifest_version=current_rev.manifest_version or MANIFEST_ALGORITHM_VERSION,
                    file_paths_json=file_paths_json,
                    commit_message=commit_msg,
                    commit_job_id=job_id,
                    recovered_from_git=False,
                    created_at=ts,
                    updated_at=ts,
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
        proposal.status = "rejected"
        proposal.rejected_revision = proposal.current_revision
        proposal.rejected_by_user_id = actor.user.user_id
        proposal.rejected_by_username = actor.user.username
        proposal.rejected_reason = payload.comment.strip()
        proposal.rejected_at = ts
        audit_action = "distillation_proposal_rejected"

    proposal.updated_at = ts
    comment = payload.comment.strip()
    if payload.action == "approve":
        if auto_policy:
            comment = (
                "按配置策略自动确认项目知识读者可见并自动通过。"
                if any(f["file_path"].endswith(".md") for f in raw_files)
                else "按配置策略自动通过。"
            ) + comment
        elif payload.disclosure == "confirmed":
            comment = "已确认项目知识读者可见。" + comment
    session.add(_review_decision(proposal, current_rev, actor, ts, payload.action, comment))

    if proposal.linked_draft_id:
        linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
        if linked_draft is not None and linked_draft.status != "superseded_by_multifile":
            linked_draft.status = proposal.status
            linked_draft.updated_at = ts

    _record_audit(
        session,
        actor,
        action=audit_action,
        outcome="success",
        request_id=request_id,
        now=ts,
        reason_code=f"{project_id}:{proposal_id}:rev{proposal.current_revision}"
        + (":auto" if auto_policy and payload.action == "approve" else ""),
    )
    return proposal, current_rev


def strict_revision_paths(
    raw: DistillationRevision | str | None, *, commit_run: bool = False
) -> set[str]:
    """Only a verified revision may have an empty path set."""
    try:
        if not commit_run:
            if not isinstance(raw, DistillationRevision):
                raise ValueError("Missing revision")
            files, _ = reviewed_files(raw)
            return {file["file_path"] for file in files}
        entries = json.loads(raw) if isinstance(raw, str) else None
        if not isinstance(entries, list) or not entries:
            raise ValueError("Missing path list")
        return {require_writable_zone_c_path(entry) for entry in entries}
    except (ValueError, TypeError, KeyError, AppError, RecursionError) as exc:
        raise AppError.conflict("OVERLAP_CHECK_UNAVAILABLE", "无法核验待提交文件路径") from exc


def _has_uncommitted_path_overlap(session, *, project_id, exclude_proposal_id, candidate_paths):
    paths = set()
    for _, pending in _uncommitted_paths(session, project_id, exclude_proposal_id):
        paths.update(pending)
    return bool(paths & candidate_paths)


def _uncommitted_paths(session, project_id, exclude_proposal_id=None):
    revisions = session.execute(
        select(DistillationProposal.proposal_id, DistillationRevision)
        .options(
            load_only(
                DistillationRevision.files_json,
                DistillationRevision.base_commits_json,
                DistillationRevision.manifest_version,
                DistillationRevision.manifest_sha256,
            )
        )
        .execution_options(populate_existing=True)
        .select_from(DistillationProposal)
        .outerjoin(
            DistillationRevision,
            (DistillationProposal.proposal_id == DistillationRevision.proposal_id)
            & (DistillationProposal.project_id == DistillationRevision.project_id)
            & (DistillationRevision.revision == DistillationProposal.current_revision),
        )
        .where(
            DistillationProposal.project_id == project_id,
            DistillationProposal.proposal_id != exclude_proposal_id,
            DistillationProposal.status.in_(("pending_review", "approved")),
            (
                DistillationProposal.commit_status.is_(None)
                | (DistillationProposal.commit_status != "evidence_only")
            ),
            (
                DistillationProposal.committed_sha.is_(None)
                | DistillationProposal.commit_status.in_(("queued", "running", "needs_reconcile"))
            ),
        )
    )
    for pid, revision in revisions:
        yield pid, strict_revision_paths(revision)
    runs = session.scalars(
        select(ZoneCCommitRun).where(
            ZoneCCommitRun.project_id == project_id,
            ZoneCCommitRun.proposal_id != exclude_proposal_id,
            ZoneCCommitRun.status.in_(("queued", "running", "needs_reconcile")),
        )
    )
    for run in runs:
        yield run.proposal_id, strict_revision_paths(run.file_paths_json, commit_run=True)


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
        or proposal.source != "migration"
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
    from . import evolution_policy

    try:
        with session.begin_nested():
            clustering.authorize(session, project.project_id, actor.user.user_id)
            changes = {item["ref"] for item in reviewed.get("changed_keys", [])}
            if (
                not changes
                or reviewed.get("retirements")
                or any(f.get("operation") == "delete" for f in raw_files)
                or reviewed.get("requires_manual_review")
                or reviewed.get("is_user_correction_claim")
                or reviewed.get("source_kind") in ("mcp_correction", "mcp_supplement")
                or evolution_policy.requires_manual_review(session, current_rev)
                or not evolution_policy.verified_migration(session, current_rev, changes)
                or _has_uncommitted_path_overlap(
                    session,
                    project_id=project.project_id,
                    exclude_proposal_id=proposal_id,
                    candidate_paths={file["file_path"] for file in raw_files},
                )
            ):
                return False
    except Exception:
        # Scope failures and unreadable history must leave the draft pending.
        return False
    if (
        not raw_files
        or reviewed.get("review_only_blocker")
        or reviewed.get("unassigned_metric")
        or reviewed.get("evidence_only")
    ):
        return False
    pending_items = _json_objects(current_rev.pending_items_json)
    fields = _review_requirements(current_rev, proposal, pending=pending_items)
    total, *_ = _review_counts(proposal, fields)
    if (
        fields["conflicts"]
        or fields["ambiguous_candidates"]
        or fields["clarifications"]
        or current_rev.decision_rationale
        or pending_items
        or total != 0
    ):
        return False
    try:
        with session.begin_nested():
            from semantica_agent.modules.iam.usecases import resolve_job_actor

            fresh_actor = resolve_job_actor(
                session,
                user_id=actor.user.user_id,
                job_id=actor.session_id,
                project_id=project.project_id,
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
    clustering.sync_before_review(engine, project_id, actor)
    with database_session(engine) as session, session.begin():
        from .synthesis_locks import prepare

        if payload.action == "approve":
            prepare(session, project_id, {proposal_id})
        actor = lock_revision_actor(session, project_id, actor, "distill:manage")
        project = _require_zone_c_project(session, project_id, require_writable=True)
        clustering.ensure_current(session, project_id, actor)
        proposal, current_rev = _decide_in_session(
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
        session.flush()
        return _build_proposal_detail(session, proposal, current_rev, viewer=actor)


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
    clustering.sync_before_review(engine, project_id, actor)
    with database_session(engine) as session, session.begin():
        from .synthesis_locks import prepare

        prepare(session, project_id, {proposal_id})
        actor = lock_revision_actor(session, project_id, actor, "distill:manage")
        clustering.ensure_current(session, project_id, actor)
        project = _require_zone_c_project(session, project_id, require_writable=True)
        cases = clustering.proposal_cases(session, project_id, proposal_id, actor)
        proposal = _require_proposal(session, project_id, proposal_id, lock=True)
        from semantica_agent.modules.semantics.commit_groups import reject_held

        reject_held(session, project_id, proposal_id, actor, permission="distill:manage")
        _require_reconciled(engine, project, proposal, zone_c_git_root)
        if payload.expected_revision is not None:
            _expect_revision(proposal, payload.expected_revision)
        if proposal.status == "pending_review":
            raise AppError.conflict(
                "DISTILL_ALREADY_PENDING", "Proposal is already in pending_review state"
            )

        current_rev = _current_revision(session, proposal)

        reviewed = verify_review_evidence(current_rev)
        raw_files, _ = reviewed_files(current_rev)
        check_origin(session, project, proposal, actor)
        _recheck_dependencies(session, project, proposal, actor, current_rev, reviewed, raw_files)
        from types import SimpleNamespace

        from .synthesis_preview import advance_review

        prior = SimpleNamespace(
            project_id=project_id,
            proposal_id=proposal_id,
            source=proposal.source,
            current_revision=proposal.current_revision,
        )
        clustering.snapshot_adopted_releases(session, proposal, current_rev, actor.user.user_id)
        clustering.reset_cases(cases, ts)
        prior_rev_num = proposal.current_revision
        next_revision = prior_rev_num + 1
        proposal.current_revision = next_revision
        _reset_for_review(proposal)
        proposal.updated_at = ts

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
        reviewed = json.loads(current_rev.impact_summary_json)
        if "semantic_diff_facts" not in reviewed:
            freeze_diff(session, project_id, raw_files, reviewed)
        new_rev.impact_summary_json = json.dumps(reviewed, ensure_ascii=False)
        new_rev.evidence_sha256 = _revision_digest(new_rev, reviewed)
        if reviewed.get("topic_evidence"):
            for row in reviewed["topic_evidence"]:
                row["review_revision"] = next_revision
            new_rev.impact_summary_json = json.dumps(reviewed, ensure_ascii=False)
            new_rev.evidence_sha256 = _revision_digest(new_rev, reviewed)
        decision = _review_decision(
            proposal, current_rev, actor, ts, "reopen", payload.comment.strip()
        )
        sources = clustering.revision_sources(session, current_rev, actor.user.user_id, verify=True)
        session.add(new_rev)
        if sources:
            session.flush()
            clustering.freeze_revision_sources(
                session,
                project_id=project_id,
                actor_user_id=actor.user.user_id,
                proposal_id=proposal_id,
                revision=next_revision,
                sources=sources,
            )
        session.add(decision)
        session.flush()
        refresh_run = advance_review(session, prior, prior_rev_num)
        _supersede_commit(session, project_id, proposal_id, prior_rev_num, ts)
        _rebase_review(session, refresh_run, settings, actor)

        if proposal.linked_draft_id:
            linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
            if linked_draft is not None and linked_draft.status != "superseded_by_multifile":
                linked_draft.revision = next_revision
                linked_draft.status = "pending_review"
                linked_draft.updated_at = ts

        _record_audit(
            session,
            actor,
            action="distillation_proposal_reopened",
            outcome="success",
            request_id=request_id,
            now=ts,
            reason_code=f"{project_id}:{proposal_id}:rev{next_revision}",
        )
        session.flush()
        return _build_proposal_detail(session, proposal, new_rev, viewer=actor)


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
        actor = resolve_job_actor(
            session, user_id=actor.user.user_id, job_id=actor.session_id, project_id=project_id
        )
        require_permission(actor, "distill:manage", project_id=project_id)
        if _require_project(session, project_id).status != "active":
            raise AppError.conflict("PROJECT_INACTIVE", "仅活跃项目可撤销关联证明")
        row = session.scalar(
            select(DistillationRevision).where(
                DistillationRevision.project_id == project_id,
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == payload.revision,
            )
        )
        if not row:
            raise AppError.not_found("DISTILL_REVISION_NOT_FOUND", "审批修订不可用")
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
            raise AppError.conflict("JOIN_REPORT_MISMATCH", "与已批关联证明不符")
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
        _record_audit(
            session,
            actor,
            action="join_proof_revoked",
            outcome="success",
            request_id=request_id,
            now=ts,
            reason_code=payload.report_sha256,
        )
