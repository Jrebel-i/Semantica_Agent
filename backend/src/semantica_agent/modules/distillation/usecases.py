"""Use cases for S11 human review queue, cross-file manifests, and alignment gating."""

from __future__ import annotations

import difflib
import hashlib
import json
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, Field
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.models import (
    DistillationDecision,
    DistillationProposal,
    DistillationRevision,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData, _format_utc, _record_audit, _utc_now
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.models import ZoneCDraft, ZoneCFile
from semantica_agent.modules.semantics.usecases import _load_peer_docs
from semantica_agent.modules.semantics.validator import (
    StrictYamlError,
    load_strict_yaml,
    render_canonical_yaml,
    validate_zone_c_document,
    validate_zone_c_path,
)

ALLOWED_PROPOSAL_SOURCES = frozenset(
    {"conversation", "coldstart", "correction", "gaps", "manual", "b_zone_alignment"}
)


class FileChangeInput(BaseModel):
    """Single file change submitted via Form (`structured_doc`) or YAML (`yaml_content`)."""

    file_path: str = Field(min_length=1, max_length=255)
    operation: Literal["create", "update"] = "update"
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


class CreateProposalRequest(BaseModel):
    """Payload to register a manual or b_zone_alignment review proposal."""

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
    files: list[FileChangeInput] = Field(min_length=1)
    evidence_refs: list[str] = Field(default_factory=list)
    field_pairs: list[FieldPairInput] = Field(default_factory=list)
    ambiguous_candidates: list[AmbiguousCandidateInput] = Field(default_factory=list)
    clarifications: dict[str, str] = Field(default_factory=dict)


class PatchDraftRequest(BaseModel):
    """Save an edited draft revision via Form or YAML with optimistic revision concurrency."""

    expected_revision: int = Field(ge=1)
    title: str | None = Field(default=None, min_length=1, max_length=256)
    summary: str | None = None
    summary_note: str = ""
    files: list[FileChangeInput] | None = None
    clarifications: dict[str, str] | None = None
    field_pairs: list[FieldPairInput] | None = None


class DecideProposalRequest(BaseModel):
    """Approve or reject the current revision without performing any Zone C Git writes."""

    action: Literal["approve", "reject"]
    expected_revision: int = Field(ge=1)
    expected_manifest_sha256: str | None = None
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
    base_commits: dict[str, str | None]
    created_at: str


class ProposalRevisionSummary(BaseModel):
    """Summary of one historical revision."""

    revision_id: str
    revision: int
    manifest_sha256: str
    base_commits: dict[str, str | None]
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
    manifest_sha256: str
    base_commits: dict[str, str | None]
    file_count: int
    file_paths: list[str]
    affected_metrics: list[str]
    unresolved_ambiguities_count: int
    created_by_user_id: str
    created_by_username: str
    approved_revision: int | None
    approved_by_username: str | None
    approved_at: str | None
    rejected_revision: int | None
    rejected_by_username: str | None
    rejected_reason: str | None
    rejected_at: str | None
    created_at: str
    updated_at: str


class DistillationProposalDetail(DistillationProposalSummary):
    """Full inspection view for S11 human review workbench."""

    evidence_refs: list[str]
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


def _parse_json_list(raw: str) -> list[Any]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except Exception:
        return []


def _parse_json_dict(raw: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _compute_manifest_sha256(files: list[dict[str, Any]]) -> str:
    manifest_entries = [
        {
            "file_path": f["file_path"],
            "operation": f["operation"],
            "content_sha256": f["content_sha256"],
            "base_commit": f["base_commit"],
        }
        for f in sorted(files, key=lambda item: item["file_path"])
    ]
    encoded = json.dumps(manifest_entries, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compute_evidence_fingerprint(
    *,
    source: str,
    evidence_refs: list[str],
    field_pairs: list[dict[str, Any]],
    manifest_sha256: str,
) -> str:
    payload = {
        "source": source,
        "evidence_refs": sorted(set(evidence_refs)),
        "field_pairs": field_pairs,
        "manifest_sha256": manifest_sha256,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _compute_affected_metrics(
    *,
    files: list[dict[str, Any]],
    combined_peers: dict[str, dict[str, Any]],
) -> list[str]:
    direct_metrics: set[str] = set()
    touched_datasets: set[str] = set()
    touched_concepts: set[str] = set()

    for item in files:
        doc = item.get("structured_doc") or {}
        layer = item.get("layer")
        if layer == "semantic":
            for m in doc.get("metrics") or []:
                if isinstance(m, dict) and isinstance(m.get("ref"), str):
                    direct_metrics.add(m["ref"])
        elif layer == "mapping":
            for ds in doc.get("datasets") or []:
                if isinstance(ds, dict) and isinstance(ds.get("name"), str):
                    touched_datasets.add(ds["name"])
        elif layer == "ontology":
            for c in doc.get("concepts") or []:
                if isinstance(c, dict) and isinstance(c.get("ref"), str):
                    touched_concepts.add(c["ref"])

    for doc in combined_peers.values():
        if not isinstance(doc, dict) or doc.get("layer") != "semantic":
            continue
        for m in doc.get("metrics") or []:
            if not isinstance(m, dict) or not isinstance(m.get("ref"), str):
                continue
            if m.get("dataset") in touched_datasets:
                direct_metrics.add(m["ref"])
            dims = m.get("supported_dimensions") or []
            if isinstance(dims, list) and any(d in touched_concepts for d in dims):
                direct_metrics.add(m["ref"])

    return sorted(direct_metrics)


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


def _validate_and_prepare_files(
    *,
    session: Session,
    project: Project,
    file_inputs: list[FileChangeInput],
) -> tuple[list[dict[str, Any]], dict[str, str | None], str, list[str]]:
    """Atomically validate multi-file Zone C edits across Form and YAML inputs."""
    existing_files = {
        row.file_path: row
        for row in session.scalars(
            select(ZoneCFile).where(ZoneCFile.project_id == project.project_id)
        ).all()
    }

    parsed_entries: list[tuple[str, str, str | None, dict[str, Any] | None, dict[str, Any]]] = []
    seen_paths: set[str] = set()
    incoming_docs: dict[str, dict[str, Any]] = {}

    for item in file_inputs:
        norm_path = validate_zone_c_path(item.file_path)
        if norm_path in seen_paths:
            raise AppError(
                status_code=422,
                code="DISTILL_DUPLICATE_FILE_PATH",
                message=f"Duplicate file_path '{norm_path}' in proposal revision",
            )
        seen_paths.add(norm_path)

        if item.yaml_content is None and item.structured_doc is None:
            raise AppError(
                status_code=422,
                code="SEMANTIC_INVALID_YAML",
                message=f"File '{norm_path}' must provide yaml_content or structured_doc",
            )

        yaml_doc: dict[str, Any] | None = None
        if item.yaml_content is not None:
            try:
                yaml_doc = load_strict_yaml(item.yaml_content)
            except StrictYamlError as exc:
                raise AppError(
                    status_code=422,
                    code=exc.code,
                    message=exc.message,
                    data={"file_path": norm_path, "path": exc.path},
                ) from exc

        if yaml_doc is not None and item.structured_doc is not None:
            if render_canonical_yaml(yaml_doc) != render_canonical_yaml(item.structured_doc):
                raise AppError(
                    status_code=422,
                    code="DISTILL_CONFLICTING_FILE_FORMATS",
                    message=f"yaml_content and structured_doc differ for '{norm_path}'",
                )

        raw_doc = yaml_doc if yaml_doc is not None else (item.structured_doc or {})
        incoming_docs[norm_path] = raw_doc
        parsed_entries.append(
            (norm_path, item.operation, item.yaml_content, item.structured_doc, raw_doc)
        )

    db_peers = _load_peer_docs(session, project.project_id)
    combined_peers = {**db_peers, **incoming_docs}

    prepared_files: list[dict[str, Any]] = []
    all_issues: list[dict[str, Any]] = []

    for norm_path, operation, yaml_content, structured_doc, _raw_doc in parsed_entries:
        val = validate_zone_c_document(
            file_path=norm_path,
            yaml_content=yaml_content,
            structured_doc=structured_doc,
            project_type=project.project_type,
            peer_docs=combined_peers,
        )
        if (
            not val.valid
            or val.normalized_yaml is None
            or val.structured_doc is None
            or val.layer is None
            or val.template_version is None
        ):
            for issue in val.issues:
                d = issue.to_dict()
                d["file_path"] = norm_path
                all_issues.append(d)
            continue

        existing = existing_files.get(norm_path)
        old_yaml = existing.yaml_content if existing else ""
        base_commit = existing.commit_sha if existing else None
        canonical_yaml = val.normalized_yaml
        content_sha = hashlib.sha256(canonical_yaml.encode("utf-8")).hexdigest()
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
        prepared_files.append(
            {
                "file_path": norm_path,
                "operation": operation,
                "layer": val.layer,
                "template_version": val.template_version,
                "base_commit": base_commit,
                "yaml_content": canonical_yaml,
                "structured_doc": val.structured_doc,
                "content_sha256": content_sha,
                "diff_text": diff_text,
            }
        )

    if all_issues:
        first = all_issues[0]
        raise AppError(
            status_code=422,
            code=str(first.get("code", "SEMANTIC_SCHEMA_VIOLATION")),
            message=str(first.get("message", "Cross-file validation failed")),
            data={"issues": all_issues},
        )

    prepared_files.sort(key=lambda item: item["file_path"])
    base_commits = {f["file_path"]: f["base_commit"] for f in prepared_files}
    manifest_sha256 = _compute_manifest_sha256(prepared_files)
    affected_metrics = _compute_affected_metrics(
        files=prepared_files,
        combined_peers=combined_peers,
    )
    return prepared_files, base_commits, manifest_sha256, affected_metrics


def _count_unresolved(proposal: DistillationProposal) -> int:
    ambs = _parse_json_list(proposal.ambiguous_candidates_json)
    clarifications = _parse_json_dict(proposal.clarifications_json)
    unresolved = 0
    for item in ambs:
        if not isinstance(item, dict):
            continue
        item_id = str(item.get("item_id", ""))
        candidates = item.get("candidates") or []
        selected = clarifications.get(item_id) or item.get("selected_candidate")
        if len(candidates) > 1 and (not isinstance(selected, str) or selected not in candidates):
            unresolved += 1
    return unresolved


def _build_proposal_summary(
    proposal: DistillationProposal,
    latest_revision: DistillationRevision,
) -> DistillationProposalSummary:
    files = _parse_json_list(latest_revision.files_json)
    base_commits = _parse_json_dict(latest_revision.base_commits_json)
    affected_metrics = [str(m) for m in _parse_json_list(proposal.affected_metrics_json)]
    return DistillationProposalSummary(
        proposal_id=proposal.proposal_id,
        project_id=proposal.project_id,
        source=proposal.source,
        status=proposal.status,
        current_revision=proposal.current_revision,
        title=proposal.title,
        summary=proposal.summary,
        linked_draft_id=proposal.linked_draft_id,
        manifest_sha256=latest_revision.manifest_sha256,
        base_commits=base_commits,
        file_count=len(files),
        file_paths=[str(f.get("file_path", "")) for f in files if isinstance(f, dict)],
        affected_metrics=affected_metrics,
        unresolved_ambiguities_count=_count_unresolved(proposal),
        created_by_user_id=proposal.created_by_user_id,
        created_by_username=proposal.created_by_username,
        approved_revision=proposal.approved_revision,
        approved_by_username=proposal.approved_by_username,
        approved_at=_format_utc(proposal.approved_at) if proposal.approved_at else None,
        rejected_revision=proposal.rejected_revision,
        rejected_by_username=proposal.rejected_by_username,
        rejected_reason=proposal.rejected_reason,
        rejected_at=_format_utc(proposal.rejected_at) if proposal.rejected_at else None,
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
    return DistillationProposalDetail(
        **summary.model_dump(),
        evidence_refs=[str(x) for x in _parse_json_list(proposal.evidence_refs_json)],
        field_pairs=[x for x in _parse_json_list(proposal.field_pairs_json) if isinstance(x, dict)],
        ambiguous_candidates=[
            x for x in _parse_json_list(proposal.ambiguous_candidates_json) if isinstance(x, dict)
        ],
        clarifications={
            str(k): str(v) for k, v in _parse_json_dict(proposal.clarifications_json).items()
        },
        files=[ProposalFileSnapshot(**f) for f in raw_files if isinstance(f, dict)],
        revisions=[
            ProposalRevisionSummary(
                revision_id=r.revision_id,
                revision=r.revision,
                manifest_sha256=r.manifest_sha256,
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
) -> None:
    """Register an S11 manual review proposal inside S06 draft creation transaction."""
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
    base_commits = {file_path: base_commit}
    manifest_sha256 = _compute_manifest_sha256([file_entry])
    combined_peers = {**_load_peer_docs(session, project.project_id), file_path: structured_doc}
    affected_metrics = _compute_affected_metrics(
        files=[file_entry],
        combined_peers=combined_peers,
    )
    fingerprint = _compute_evidence_fingerprint(
        source="manual",
        evidence_refs=[],
        field_pairs=[],
        manifest_sha256=manifest_sha256,
    )
    title = commit_message.strip() if commit_message and commit_message.strip() else file_path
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
        revision=1,
        manifest_sha256=manifest_sha256,
        base_commits_json=json.dumps(base_commits, sort_keys=True),
        files_json=json.dumps([file_entry], ensure_ascii=False),
        summary_note="Initial manual draft from Zone C editor",
        edited_by_user_id=actor.user.user_id,
        edited_by_username=actor.user.username,
        created_at=now,
    )
    session.add(proposal)
    session.flush()
    session.add(revision)
    _record_audit(
        session,
        action="distillation_proposal_created",
        outcome="success",
        request_id=request_id,
        now=now,
        actor_user_id=actor.user.user_id,
        actor_username=actor.user.username,
        session_id=actor.session_id,
        reason_code=f"{project.project_id}:{proposal_id}:manual_draft",
    )


def list_distillation_items(
    engine: Engine,
    *,
    project_id: str,
    actor: SessionData,
    source: str | None = None,
    status: str | None = None,
    now: datetime | None = None,
) -> list[DistillationProposalSummary]:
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
        stmt = stmt.order_by(DistillationProposal.updated_at.desc())
        proposals = list(session.scalars(stmt).all())
        if not proposals:
            return []

        revs = list(
            session.scalars(
                select(DistillationRevision).where(
                    DistillationRevision.project_id == project_id,
                    DistillationRevision.proposal_id.in_([p.proposal_id for p in proposals]),
                )
            ).all()
        )
        rev_map = {(r.proposal_id, r.revision): r for r in revs}
        result: list[DistillationProposalSummary] = []
        for p in proposals:
            rev = rev_map.get((p.proposal_id, p.current_revision))
            if rev is not None:
                result.append(_build_proposal_summary(p, rev))
        return result


def get_distillation_item(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    actor: SessionData,
) -> DistillationProposalDetail:
    """Return full proposal details including diffs, manifest hash, base commits, and history."""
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


def create_distillation_proposal(
    engine: Engine,
    *,
    project_id: str,
    actor: SessionData,
    payload: CreateProposalRequest,
    request_id: str,
    now: datetime | None = None,
) -> DistillationProposalDetail:
    """Create a manual or b_zone_alignment review proposal without modifying Zone C files."""
    require_permission(actor, "distill:manage", project_id=project_id)
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        project = _require_project(session, project_id)
        if payload.source == "b_zone_alignment" and project.project_type == "knowledge_only":
            raise AppError(
                status_code=422,
                code="PROJECT_NO_WAREHOUSE_ZONE",
                message="Pure knowledge projects cannot submit b_zone_alignment proposals",
            )

        prepared_files, base_commits, manifest_sha256, affected_metrics = (
            _validate_and_prepare_files(
                session=session,
                project=project,
                file_inputs=payload.files,
            )
        )
        field_pairs = [fp.model_dump() for fp in payload.field_pairs]
        ambiguities, clarifications, _unresolved = _normalize_ambiguities_and_clarifications(
            raw_ambiguities=list(payload.ambiguous_candidates),
            raw_clarifications=payload.clarifications,
        )
        fingerprint = _compute_evidence_fingerprint(
            source=payload.source,
            evidence_refs=payload.evidence_refs,
            field_pairs=field_pairs,
            manifest_sha256=manifest_sha256,
        )
        rejected_dup = session.scalar(
            select(DistillationProposal).where(
                DistillationProposal.project_id == project_id,
                DistillationProposal.source == payload.source,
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

        proposal_id = f"prop_{uuid4().hex[:12]}"
        proposal = DistillationProposal(
            proposal_id=proposal_id,
            project_id=project_id,
            source=payload.source,
            status="pending_review",
            current_revision=1,
            title=payload.title.strip(),
            summary=payload.summary.strip(),
            linked_draft_id=None,
            evidence_fingerprint=fingerprint,
            evidence_refs_json=json.dumps(payload.evidence_refs, ensure_ascii=False),
            field_pairs_json=json.dumps(field_pairs, ensure_ascii=False),
            affected_metrics_json=json.dumps(affected_metrics, ensure_ascii=False),
            ambiguous_candidates_json=json.dumps(ambiguities, ensure_ascii=False),
            clarifications_json=json.dumps(clarifications, ensure_ascii=False),
            created_by_user_id=actor.user.user_id,
            created_by_username=actor.user.username,
            created_at=ts,
            updated_at=ts,
        )
        revision = DistillationRevision(
            revision_id=f"drev_{uuid4().hex[:12]}",
            proposal_id=proposal_id,
            project_id=project_id,
            revision=1,
            manifest_sha256=manifest_sha256,
            base_commits_json=json.dumps(base_commits, sort_keys=True),
            files_json=json.dumps(prepared_files, ensure_ascii=False),
            summary_note="Initial proposal revision",
            edited_by_user_id=actor.user.user_id,
            edited_by_username=actor.user.username,
            created_at=ts,
        )
        session.add(proposal)
        session.flush()
        session.add(revision)
        _record_audit(
            session,
            action="distillation_proposal_created",
            outcome="success",
            request_id=request_id,
            now=ts,
            actor_user_id=actor.user.user_id,
            actor_username=actor.user.username,
            session_id=actor.session_id,
            reason_code=f"{project_id}:{proposal_id}:{payload.source}",
        )
        session.commit()
        return _build_proposal_detail(session, proposal)


def patch_distillation_draft(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    actor: SessionData,
    payload: PatchDraftRequest,
    request_id: str,
    now: datetime | None = None,
) -> DistillationProposalDetail:
    """Edit files or clarifications in review workbench, bump revision, and clear approval."""
    require_permission(actor, "distill:manage", project_id=project_id)
    ts = _utc_now(now)
    with create_session_factory(engine)() as session:
        project = _require_project(session, project_id)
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

        if payload.files is not None:
            if not payload.files:
                raise AppError(
                    status_code=422,
                    code="DISTILL_EMPTY_FILES",
                    message="Revision must include at least one file change",
                )
            prepared_files, base_commits, manifest_sha256, affected_metrics = (
                _validate_and_prepare_files(
                    session=session,
                    project=project,
                    file_inputs=payload.files,
                )
            )
        else:
            existing_files_raw = _parse_json_list(current_rev.files_json)
            prepared_files, base_commits, manifest_sha256, affected_metrics = (
                _validate_and_prepare_files(
                    session=session,
                    project=project,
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

        merged_clarifications = _parse_json_dict(proposal.clarifications_json)
        if payload.clarifications is not None:
            merged_clarifications = {**merged_clarifications, **payload.clarifications}
        ambiguities, clean_clarifications, _unresolved = _normalize_ambiguities_and_clarifications(
            raw_ambiguities=_parse_json_list(proposal.ambiguous_candidates_json),
            raw_clarifications={str(k): str(v) for k, v in merged_clarifications.items()},
        )
        field_pairs = (
            [fp.model_dump() for fp in payload.field_pairs]
            if payload.field_pairs is not None
            else _parse_json_list(proposal.field_pairs_json)
        )

        next_revision = proposal.current_revision + 1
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
        if payload.title is not None:
            proposal.title = payload.title.strip()
        if payload.summary is not None:
            proposal.summary = payload.summary.strip()
        proposal.affected_metrics_json = json.dumps(affected_metrics, ensure_ascii=False)
        proposal.field_pairs_json = json.dumps(field_pairs, ensure_ascii=False)
        proposal.ambiguous_candidates_json = json.dumps(ambiguities, ensure_ascii=False)
        proposal.clarifications_json = json.dumps(clean_clarifications, ensure_ascii=False)
        proposal.evidence_fingerprint = _compute_evidence_fingerprint(
            source=proposal.source,
            evidence_refs=[str(x) for x in _parse_json_list(proposal.evidence_refs_json)],
            field_pairs=[x for x in field_pairs if isinstance(x, dict)],
            manifest_sha256=manifest_sha256,
        )
        proposal.updated_at = ts

        new_rev = DistillationRevision(
            revision_id=f"drev_{uuid4().hex[:12]}",
            proposal_id=proposal_id,
            project_id=project_id,
            revision=next_revision,
            manifest_sha256=manifest_sha256,
            base_commits_json=json.dumps(base_commits, sort_keys=True),
            files_json=json.dumps(prepared_files, ensure_ascii=False),
            summary_note=payload.summary_note.strip() or f"Draft edited at rev {next_revision}",
            edited_by_user_id=actor.user.user_id,
            edited_by_username=actor.user.username,
            created_at=ts,
        )
        session.add(new_rev)

        if proposal.linked_draft_id and len(prepared_files) == 1:
            linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
            if linked_draft is not None:
                f0 = prepared_files[0]
                linked_draft.revision = next_revision
                linked_draft.yaml_content = f0["yaml_content"]
                linked_draft.content_sha256 = f0["content_sha256"]
                linked_draft.diff_text = f0["diff_text"]
                linked_draft.status = "pending_review"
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


def decide_distillation_item(
    engine: Engine,
    *,
    project_id: str,
    proposal_id: str,
    actor: SessionData,
    payload: DecideProposalRequest,
    request_id: str,
    now: datetime | None = None,
) -> DistillationProposalDetail:
    """Record approval or rejection on the current revision (never mutating Zone C repo files)."""
    require_permission(actor, "distill:manage", project_id=project_id)
    ts = _utc_now(now)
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
                message="Manifest hash mismatch: draft files changed since review loaded",
            )

        if payload.action == "approve":
            if payload.expected_manifest_sha256 is None:
                raise AppError(
                    status_code=422,
                    code="DISTILL_MANIFEST_REQUIRED",
                    message="Approval requires expected_manifest_sha256",
                )
            recorded_base_commits = _parse_json_dict(current_rev.base_commits_json)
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
                            message=(
                                f"Base commit for '{path}' drifted from "
                                f"'{recorded_sha}' to '{live_sha}'"
                            ),
                        )

            if proposal.source == "b_zone_alignment" and _count_unresolved(proposal) > 0:
                raise AppError(
                    status_code=409,
                    code="CLARIFICATION_REQUIRED",
                    message=(
                        "Ambiguous alignment candidates must be clarified before "
                        "approving this proposal"
                    ),
                )

            proposal.status = "approved"
            proposal.approved_revision = proposal.current_revision
            proposal.approved_by_user_id = actor.user.user_id
            proposal.approved_by_username = actor.user.username
            proposal.approved_at = ts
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
        decision = DistillationDecision(
            decision_id=f"ddec_{uuid4().hex[:12]}",
            proposal_id=proposal_id,
            project_id=project_id,
            revision=proposal.current_revision,
            action=payload.action,
            reviewer_user_id=actor.user.user_id,
            reviewer_username=actor.user.username,
            comment=payload.comment.strip(),
            manifest_sha256=current_rev.manifest_sha256,
            base_commits_json=current_rev.base_commits_json,
            created_at=ts,
        )
        session.add(decision)

        if proposal.linked_draft_id:
            linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
            if linked_draft is not None:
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
            reason_code=f"{project_id}:{proposal_id}:rev{proposal.current_revision}",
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
    now: datetime | None = None,
) -> DistillationProposalDetail:
    """Reopen an approved/rejected proposal as revision + 1 in pending_review, keeping history."""
    require_permission(actor, "distill:manage", project_id=project_id)
    ts = _utc_now(now)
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
        proposal.updated_at = ts

        new_rev = DistillationRevision(
            revision_id=f"drev_{uuid4().hex[:12]}",
            proposal_id=proposal_id,
            project_id=project_id,
            revision=next_revision,
            manifest_sha256=current_rev.manifest_sha256,
            base_commits_json=current_rev.base_commits_json,
            files_json=current_rev.files_json,
            summary_note=payload.comment.strip() or f"Reopened from rev {prior_rev_num}",
            edited_by_user_id=actor.user.user_id,
            edited_by_username=actor.user.username,
            created_at=ts,
        )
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
            base_commits_json=current_rev.base_commits_json,
            created_at=ts,
        )
        session.add(new_rev)
        session.add(decision)

        if proposal.linked_draft_id:
            linked_draft = session.get(ZoneCDraft, proposal.linked_draft_id)
            if linked_draft is not None:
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
