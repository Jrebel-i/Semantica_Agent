"""Approval decisions and daily call accounting within the caller's transaction."""

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select

from semantica_agent.db.engine import begin_sqlite_write
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope
from semantica_agent.modules.semantics.models import ZoneCFile
from semantica_agent.modules.semantics.validator import load_strict_yaml

from . import approved_evidence
from .evolution_models import ProjectDailyBudget as Budget
from .evolution_models import ProjectEvolutionPolicy as Policy
from .feedback import PREFIXES, Feedback
from .models import DistillationProposal, DistillationRevision
from .usecases import (
    EvidenceAnchorInput,
    PendingVerificationItemInput,
    reviewed_files,
    verify_review_evidence,
)

_MANUAL = (False, "manual_all")


def _verified_feedback(db, rev, source, *, target_ref, target_path):
    refs = json.loads(rev.evidence_refs_json)
    if (
        not isinstance(refs, list)
        or len(refs) != 1
        or not isinstance(refs[0], str)
        or not refs[0].startswith(PREFIXES[source])
    ):
        return False
    origin = db.get(Feedback, refs[0], populate_existing=True)
    if (
        not origin
        or origin.project_id != rev.project_id
        or origin.channel != source
        or origin.status != "RESOLVED"
        or origin.details.get("proposal_id") != rev.proposal_id
        or origin.details.get("target_entity_ref") not in ("", None, target_ref)
        or origin.details.get("expected_definition")
        or origin.details.get("alternatives")
        or origin.details.get("is_user_correction_claim")
        or origin.details.get("user_correction_claim")
        or any(ref.startswith("COR-") for ref in origin.details.get("evidence_refs", []))
    ):
        return False
    initial = db.scalar(
        select(DistillationRevision)
        .where(
            DistillationRevision.project_id == rev.project_id,
            DistillationRevision.proposal_id == rev.proposal_id,
            DistillationRevision.revision == 1,
        )
        .execution_options(populate_existing=True)
    )
    if not initial or json.loads(initial.evidence_refs_json) != refs:
        return False
    initial_impact = verify_review_evidence(initial)
    initial_files, _ = reviewed_files(initial)
    if (
        initial_impact.get("changed_keys")
        != [dict(kind="concept", change="modified", ref=target_ref, file_path=target_path)]
        or len(initial_files) != 1
        or initial_files[0]["file_path"] != target_path
        or initial_files[0]["operation"] != "update"
    ):
        return False
    anchors = json.loads(rev.evidence_items_json)
    attempt = origin.details["attempts"][-1]
    if (
        not isinstance(anchors, list)
        or not anchors
        or anchors != json.loads(initial.evidence_items_json)
        or attempt["status"] != "RESOLVED"
        or attempt["job"] != origin.job_id
        or attempt["evidence"] != anchors
    ):
        return False
    for raw in anchors:
        anchor = EvidenceAnchorInput.model_validate(raw, strict=True)
        if (
            not raw.get("evidence_id")
            or raw.get("source_type") not in ("zone_a", "zone_b", "zone_c")
            or anchor.authority in ("correction", "user_correction", "user_correction_claim")
            or not anchor.version_id
            or not (anchor.target_ref or anchor.doc_id)
            or any(isinstance(v, str) and v.startswith("COR-") for v in raw.values())
            or raw.keys() - EvidenceAnchorInput.model_fields.keys()
        ):
            return False
    return True


def _tier_zero(db, project_id, revision_id, source):
    """Only spacing edits to one existing, otherwise unchanged concept description."""
    current = db.execute(
        select(DistillationRevision, DistillationProposal.evidence_refs_json)
        .join(
            DistillationProposal,
            DistillationProposal.proposal_id == DistillationRevision.proposal_id,
        )
        .where(
            DistillationProposal.project_id == project_id,
            DistillationProposal.source == source,
            DistillationProposal.status == "pending_review",
            DistillationProposal.current_revision == DistillationRevision.revision,
            DistillationRevision.project_id == project_id,
            DistillationRevision.revision_id == revision_id,
        )
        .execution_options(populate_existing=True)
    ).one_or_none()
    if current is None:
        return False
    rev, proposal_refs = current
    if (
        json.loads(proposal_refs) != json.loads(rev.evidence_refs_json)
        or not rev.base_c_commit
        or any(
            json.loads(value) != []
            for value in (
                rev.conflicts_json,
                rev.field_pairs_json,
                rev.ambiguous_candidates_json,
            )
        )
        or json.loads(rev.clarifications_json) != {}
    ):
        return False
    pending = json.loads(rev.pending_items_json)
    if not isinstance(pending, list) or any(
        PendingVerificationItemInput.model_validate(item, strict=True).status != "RESOLVED"
        for item in pending
    ):
        return False
    impact = verify_review_evidence(rev)
    if set(impact) - {
        "changed_keys",
        "affected_metrics",
        "affected_entities",
        "scoped_assets",
        "review_dependencies",
        "reverse_dependencies",
        "unedited_checked_files",
        "evidence_parents",
    }:
        return False
    if any(
        impact.get(key) != []
        for key in ("affected_metrics", "scoped_assets", "reverse_dependencies")
    ):
        return False
    dependencies = impact["review_dependencies"]
    if len(dependencies) != 2 or any(d["physical"] is not False for d in dependencies):
        return False
    (change,) = impact["changed_keys"]
    (file,), _ = reviewed_files(rev)
    approved_evidence.check_parents(db, db.get(Project, project_id), [file], impact)
    path = file["file_path"]
    ref = change["ref"]
    if (
        change != dict(kind="concept", change="modified", ref=ref, file_path=path)
        or not ref.startswith("concept:")
        or impact["affected_entities"] != [ref]
        or file["operation"] != "update"
        or not path.startswith("ontology/")
        or not path.endswith(".ontology.yaml")
        or not file["base_commit"]
        or not _verified_feedback(db, rev, source, target_ref=ref, target_path=path)
    ):
        return False
    original = db.scalar(
        select(ZoneCFile.yaml_content).where(
            ZoneCFile.project_id == project_id,
            ZoneCFile.file_path == path,
            ZoneCFile.commit_sha == file["base_commit"],
        )
    )
    if not original:
        return False
    before, after = map(load_strict_yaml, (original, file["yaml_content"]))

    def description(document):
        (concept,) = [
            c for c in document["ontology"] if c["annotations"]["semantica"]["ref"] == ref
        ]
        return concept.pop("description")

    old, new = description(before), description(after)
    return (
        old != new
        and bool(old.split())
        and old.split() == new.split()
        and json.dumps(before, sort_keys=True) == json.dumps(after, sort_keys=True)
    )


def resolve_effective_approval_mode(
    db,
    settings,
    project_id,
    *,
    proposal_source,
    has_topic_disclosure,
    is_user_correction_claim,
    is_evidence_only,
    risk_level=None,
    revision_id=None,
    actor_user_id=None,
) -> tuple[bool, str]:
    if (
        getattr(settings, "distillation_require_manual_approval", True) is not False
        or proposal_source not in ("gaps", "coldstart")
        or risk_level != "L0"
        or not revision_id
        or not actor_user_id
        or any(
            flag is not False
            for flag in (has_topic_disclosure, is_user_correction_claim, is_evidence_only)
        )
    ):
        return _MANUAL
    try:
        with db.begin_nested():
            authorize_evolution_scope(db, project_id=project_id, actor_user_id=actor_user_id)
            mode = db.scalar(select(Policy.approval_mode).where(Policy.project_id == project_id))
            if mode == "tiered_auto" and _tier_zero(db, project_id, revision_id, proposal_source):
                return True, mode
    except Exception:
        # Missing privileges, stale evidence and unrecognized revisions all require review.
        return _MANUAL
    return _MANUAL


@dataclass(frozen=True)
class BudgetReservation:
    project_id: str
    budget_date: str
    reservation_id: str
    calls: int


def _lock_project(db, project_id, actor_user_id):
    begin_sqlite_write(db)
    authorize_evolution_scope(
        db, project_id=project_id, actor_user_id=actor_user_id, action="budget"
    )
    # A first policy INSERT needs a foreign-key KEY SHARE lock on this same parent.
    # Serialize even when neither policy nor daily ledger exists yet.
    db.execute(
        select(Project.project_id)
        .where(Project.project_id == project_id, Project.status == "active")
        .with_for_update()
    ).scalar_one()


def reserve_project_budget(
    db, project_id, *, actor_user_id, is_p0=False, calls=1
) -> BudgetReservation | None:
    if type(calls) is not int or not 1 <= calls <= 2**31 - 1:
        raise ValueError("calls must be a positive SQL integer")
    _lock_project(db, project_id, actor_user_id)
    policy = db.execute(
        select(Policy.daily_llm_call_budget, Policy.budget_timezone)
        .where(Policy.project_id == project_id)
        .with_for_update(read=True)
    ).one_or_none()
    limit, timezone = policy or (200, "Asia/Shanghai")
    day = datetime.now(ZoneInfo(timezone)).date().isoformat()
    row = db.get(Budget, (project_id, day), with_for_update=True, populate_existing=True)
    if row is None:
        row = Budget(
            project_id=project_id,
            budget_date=day,
            reserved_calls=0,
            settled_calls=0,
            unknown_calls=0,
            p0_reserved_floor=10,
            reservations={},
        )
    used = row.reserved_calls + row.settled_calls + row.unknown_calls
    if used + calls + (0 if is_p0 is True else row.p0_reserved_floor) > limit:
        return None
    ticket = BudgetReservation(project_id, day, uuid4().hex, calls)
    row.reservations = {**row.reservations, ticket.reservation_id: ["reserved", calls]}
    row.reserved_calls += calls
    row.updated_at = datetime.now(UTC)
    db.add(row)
    db.flush()
    return ticket


def _move(db, project_id, actor_user_id, reservation, *, unknown):
    if not isinstance(reservation, BudgetReservation) or reservation.project_id != project_id:
        raise ValueError("Invalid project reservation")
    _lock_project(db, project_id, actor_user_id)
    row = db.get(
        Budget, (project_id, reservation.budget_date), with_for_update=True, populate_existing=True
    )
    if not row or reservation.reservation_id not in row.reservations:
        return False
    outstanding = dict(row.reservations)
    state, calls = outstanding.pop(reservation.reservation_id)
    if calls != reservation.calls or calls <= 0:
        return False
    if state == "reserved" and row.reserved_calls >= calls:
        row.reserved_calls -= calls
    elif state == "unknown" and not unknown and row.unknown_calls >= calls:
        row.unknown_calls -= calls
    else:
        return False
    if unknown:
        outstanding[reservation.reservation_id] = ["unknown", calls]
        row.unknown_calls += calls
    else:
        row.settled_calls += calls
    row.reservations = outstanding
    row.updated_at = datetime.now(UTC)
    db.flush()
    return True


def settle_project_budget(db, project_id, *, actor_user_id, reservation: BudgetReservation) -> bool:
    """Consume the original reservation or reconcile it once after an uncertain response."""
    return _move(db, project_id, actor_user_id, reservation, unknown=False)


def mark_budget_unknown(db, project_id, *, actor_user_id, reservation: BudgetReservation) -> bool:
    return _move(db, project_id, actor_user_id, reservation, unknown=True)
