"""Approval decisions and daily call accounting within the caller's transaction."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import select

from semantica_agent.db.engine import begin_sqlite_write
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import (
    authorize_evolution_scope,
    authorize_job_budget_scope,
)
from semantica_agent.modules.semantics.models import ZoneCFile
from semantica_agent.modules.semantics.validator import load_strict_yaml

from . import approved_evidence
from .evolution_models import EvolutionRevisionSource, EvolutionSignal
from .evolution_models import ProjectDailyBudget as Budget
from .evolution_models import ProjectEvolutionPolicy as Policy
from .feedback import PREFIXES, Feedback, Mention
from .models import DistillationProposal, DistillationRevision
from .usecases import (
    EvidenceAnchorInput,
    PendingVerificationItemInput,
    reviewed_files,
    verify_review_evidence,
)

_MANUAL = (False, "manual_all")


def _manual_marker(data):
    return data.get("requires_manual_review") is True or data.get("source_kind") in (
        "mcp_correction",
        "mcp_supplement",
    )


def requires_manual_review(db, rev):
    """Follow frozen receipts and signals, including earlier revisions of a reused proposal."""
    frozen = db.execute(
        select(EvolutionRevisionSource, EvolutionSignal)
        .outerjoin(EvolutionSignal, EvolutionSignal.signal_id == EvolutionRevisionSource.signal_id)
        .where(
            EvolutionRevisionSource.project_id == rev.project_id,
            EvolutionRevisionSource.proposal_id == rev.proposal_id,
        )
    )
    ids = set(json.loads(rev.evidence_refs_json))
    for source, signal in frozen:
        if source.source_type in ("correction", "mcp_correction", "mcp_supplement"):
            return True
        if source.source_type in PREFIXES:
            ids.add(source.source_id)
        if signal:
            payload = json.loads(signal.payload_json)
            if signal.project_id != rev.project_id or _manual_marker(payload):
                return True
            ids.update((signal.source_ref, payload.get("item_id")))
    # A second feedback item can reuse a draft before its sources are extended.
    rows = db.execute(
        select(Feedback.details, Mention.fields, Mention.source_ref)
        .outerjoin(Mention)
        .where(
            Feedback.project_id == rev.project_id,
            (Feedback.details["proposal_id"].as_string() == rev.proposal_id)
            | Feedback.item_id.in_(ids)
            | Mention.receipt_id.in_(ids)
            | Mention.fingerprint.in_(ids),
        )
    )
    return any(
        _manual_marker(details)
        or _manual_marker(fields or {})
        or (ref or "").startswith(("mcp_corr:", "mcp_supp:"))
        for details, fields, ref in rows
    )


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
        or _manual_marker(origin.details)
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
    if impact.get("risk_level") not in (None, "L0"):
        return False
    if set(impact) - {
        "risk_level",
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
        or risk_level not in (None, "L0")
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
            mode = db.scalar(
                select(Policy.approval_mode).where(
                    Policy.project_id == project_id, Policy.tier0_auto_enabled.is_(True)
                )
            )
            if mode == "tiered_auto":
                rev = db.scalar(
                    select(DistillationRevision).filter_by(
                        project_id=project_id, revision_id=revision_id
                    )
                )
                if not rev or requires_manual_review(db, rev):
                    return _MANUAL
                if _tier_zero(db, project_id, revision_id, proposal_source):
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


def _lock_project(db, project_id, actor_user_id, job_lease, *, settle_only=False):
    if (actor_user_id is None) == (job_lease is None):
        raise ValueError("Supply exactly one budget authority")
    begin_sqlite_write(db)
    if job_lease is None:
        authorize_evolution_scope(
            db, project_id=project_id, actor_user_id=actor_user_id, action="budget"
        )
    # Serialize first ledger creation and recheck the worker lease after any wait.
    parent = select(Project.project_id).where(Project.project_id == project_id)
    if job_lease is None:
        parent = parent.where(Project.status == "active")
    db.execute(parent.with_for_update()).scalar_one()
    if job_lease is not None:
        job_id, token, attempt = job_lease
        job = authorize_job_budget_scope(
            db,
            project_id=project_id,
            job_id=job_id,
            lease_token=token,
            attempt=attempt,
            settle_only=settle_only,
        )
        token_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
        return [job.job_id, job.user_id, attempt, token_digest]
    return []


def _daily_limit(db, project_id, *, lock_policy):
    query = select(Policy.daily_llm_call_budget, Policy.budget_timezone).where(
        Policy.project_id == project_id
    )
    # PostgreSQL applies UPDATE policies to SELECT FOR SHARE. A job has SELECT only.
    if lock_policy:
        query = query.with_for_update(read=True)
    limit, timezone = db.execute(query).one_or_none() or (200, "Asia/Shanghai")
    return limit, datetime.now(ZoneInfo(timezone)).date().isoformat()


def _available(row, limit, is_p0):
    used = row.reserved_calls + row.settled_calls + row.unknown_calls if row else 0
    floor = row.p0_reserved_floor if row else 10
    return limit - used - (0 if is_p0 is True else floor)


def has_available_project_budget(db, project_id, *, job_lease, is_p0=False):
    """Read-only hint before retrieval. Admission still requires an atomic reservation."""
    job_id, token, attempt = job_lease
    authorize_job_budget_scope(
        db, project_id=project_id, job_id=job_id, lease_token=token, attempt=attempt
    )
    limit, day = _daily_limit(db, project_id, lock_policy=False)
    row = db.get(Budget, (project_id, day), populate_existing=True)
    return _available(row, limit, is_p0) > 0


def reserve_project_budget(
    db, project_id, *, actor_user_id=None, job_lease=None, is_p0=False, calls=1
) -> BudgetReservation | None:
    if type(calls) is not int or not 1 <= calls <= 2**31 - 1:
        raise ValueError("calls must be a positive SQL integer")
    audit = _lock_project(db, project_id, actor_user_id, job_lease)
    limit, day = _daily_limit(db, project_id, lock_policy=job_lease is None)
    row = db.get(Budget, (project_id, day), with_for_update=True, populate_existing=True)
    if _available(row, limit, is_p0) < calls:
        return None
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
    ticket = BudgetReservation(project_id, day, uuid4().hex, calls)
    row.reservations = {**row.reservations, ticket.reservation_id: ["reserved", calls, *audit]}
    row.reserved_calls += calls
    row.updated_at = datetime.now(UTC)
    db.add(row)
    db.flush()
    return ticket


def _move(db, project_id, actor_user_id, job_lease, reservation, *, mode):
    if not isinstance(reservation, BudgetReservation) or reservation.project_id != project_id:
        raise ValueError("Invalid project reservation")
    audit = _lock_project(db, project_id, actor_user_id, job_lease, settle_only=True)
    row = db.get(
        Budget, (project_id, reservation.budget_date), with_for_update=True, populate_existing=True
    )
    if not row or reservation.reservation_id not in row.reservations:
        return False
    outstanding = dict(row.reservations)
    state, calls, *origin = outstanding.pop(reservation.reservation_id)
    if audit and audit != origin:
        return False
    if calls != reservation.calls or calls <= 0:
        return False
    if state == "reserved" and row.reserved_calls >= calls:
        row.reserved_calls -= calls
    elif state == "unknown" and mode == "settle" and row.unknown_calls >= calls:
        row.unknown_calls -= calls
    else:
        return False
    if mode == "unknown":
        outstanding[reservation.reservation_id] = ["unknown", calls, *origin]
        row.unknown_calls += calls
    elif mode == "settle":
        row.settled_calls += calls
    # mode == "void" releases an unsent reservation without adding settled or unknown calls.
    row.reservations = outstanding
    row.updated_at = datetime.now(UTC)
    db.flush()
    return True


def settle_project_budget(
    db, project_id, *, actor_user_id=None, job_lease=None, reservation: BudgetReservation
) -> bool:
    """Consume the original reservation or reconcile it once after an uncertain response."""
    return _move(db, project_id, actor_user_id, job_lease, reservation, mode="settle")


def mark_budget_unknown(
    db, project_id, *, actor_user_id=None, job_lease=None, reservation: BudgetReservation
) -> bool:
    return _move(db, project_id, actor_user_id, job_lease, reservation, mode="unknown")


def void_project_budget(
    db, project_id, *, actor_user_id=None, job_lease=None, reservation: BudgetReservation
) -> bool:
    """Release an unsent reservation before any model call was dispatched."""
    return _move(db, project_id, actor_user_id, job_lease, reservation, mode="void")


def reconcile_reclaimed_job_budget(
    db,
    project_id,
    *,
    job_id: str,
    attempt: int,
    budget_date: str | None = None,
    actor_user_id: str | None = None,
) -> int:
    """Move stale reserved tickets from a reclaimed or non-running attempt into unknown."""
    from semantica_agent.modules.jobs.models import BackgroundJob

    if type(attempt) is not int or attempt <= 0:
        raise ValueError("attempt must be a positive integer")
    begin_sqlite_write(db)
    if actor_user_id is not None:
        authorize_evolution_scope(
            db, project_id=project_id, actor_user_id=actor_user_id, action="budget"
        )
    parent = select(Project.project_id).where(Project.project_id == project_id)
    if actor_user_id is not None:
        parent = parent.where(Project.status == "active")
    if db.execute(parent.with_for_update()).scalar_one_or_none() is None:
        return 0
    job = db.get(BackgroundJob, job_id, populate_existing=True)
    if (
        not job
        or job.project_id != project_id
        or job.kind not in ("feedback.draft", "distillation.regenerate")
    ):
        return 0
    if job.state == "running" and job.attempt == attempt and job.lease_token is not None:
        return 0
    if actor_user_id is None:
        authorize_job_budget_scope(
            db,
            project_id=project_id,
            job_id=job_id,
            lease_token=None,
            attempt=attempt,
            settle_only=True,
            recovery=True,
        )
    if budget_date is not None:
        row = db.get(
            Budget, (project_id, budget_date), with_for_update=True, populate_existing=True
        )
        rows = [row] if row and row.reservations else []
    else:
        rows = db.scalars(
            select(Budget)
            .where(Budget.project_id == project_id, Budget.reserved_calls > 0)
            .order_by(Budget.budget_date)
            .with_for_update()
            .execution_options(populate_existing=True)
        ).all()
    moved = 0
    now = datetime.now(UTC)
    for row in rows:
        if not row.reservations:
            continue
        outstanding = dict(row.reservations)
        row_moved = 0
        for key, entry in list(outstanding.items()):
            if not isinstance(entry, list) or len(entry) < 6:
                continue
            state, calls, entry_job_id, _, entry_attempt, _ = entry[:6]
            if (
                state == "reserved"
                and entry_job_id == job_id
                and entry_attempt == attempt
                and calls > 0
                and row.reserved_calls >= calls
            ):
                row.reserved_calls -= calls
                row.unknown_calls += calls
                outstanding[key] = ["unknown", calls, *entry[2:]]
                row_moved += 1
        if row_moved:
            row.reservations = outstanding
            row.updated_at = now
            moved += row_moved
    if moved:
        db.flush()
    return moved
