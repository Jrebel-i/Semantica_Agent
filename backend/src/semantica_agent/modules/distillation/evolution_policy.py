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

from .evolution_models import EvolutionRevisionSource, EvolutionSignal
from .evolution_models import ProjectDailyBudget as Budget
from .evolution_models import ProjectEvolutionPolicy as Policy
from .feedback import PREFIXES, Feedback, Mention


def _verified_rules(links, status):
    return {
        (link["fingerprint"], tuple(sorted(link.get("mention_ids", []))))
        for link in links
        if link.get("status") == status and link.get("fingerprint")
    }


def verified_migration(db, rev, changed_refs):
    """Every merged source needs its own clean history, including reused runs."""
    from .evidence_ledger import Decision, Evidence, Run
    from .migration_verification import has_dual_verification
    from .synthesis_review import requires_migration_review

    runs = list(
        db.scalars(select(Run).filter_by(project_id=rev.project_id, proposal_id=rev.proposal_id))
    )
    if (
        not runs
        or any(
            run.source != "migration"
            or run.previous_id
            or run.revision != rev.revision
            or run.phase != "merged"
            or run.blocker
            for run in runs
        )
        or requires_migration_review(db, rev.project_id, rev.proposal_id)
    ):
        return False
    if db.scalar(
        select(EvolutionRevisionSource.id)
        .where(
            EvolutionRevisionSource.project_id == rev.project_id,
            EvolutionRevisionSource.proposal_id == rev.proposal_id,
            EvolutionRevisionSource.source_type.not_in(("zone_a", "zone_b", "zone_c")),
        )
        .limit(1)
    ):
        return False
    ids = {run.run_id for run in runs}
    decisions = db.execute(
        select(Decision.run_id, Decision.fingerprint, Decision.status, Decision.rules)
        .where(Decision.run_id.in_(ids))
        .order_by(Decision.version)
        .execution_options(yield_per=128)
    )
    evidence = db.execute(
        select(
            Evidence.run_id,
            Evidence.fingerprint,
            Evidence.status,
            Evidence.required,
            Evidence.rules,
        )
        .where(Evidence.run_id.in_(ids))
        .execution_options(yield_per=128)
    )
    verified = _verified_history(ids, decisions, evidence)
    if not verified or not has_dual_verification(db, runs, verified):
        return False
    # A supplement can precede its draft and has no target ref until the asset exists.
    targets = {run.target.strip().casefold() for run in runs}
    supplements = db.scalars(
        select(Feedback.details["missing_concepts"]).where(
            Feedback.project_id == rev.project_id,
            Feedback.channel == "gaps",
            Feedback.details["source_kind"].as_string() == "mcp_supplement",
            Feedback.status.not_in(("closed", "rejected")),
        )
    )
    if any(term.strip().casefold() in targets for terms in supplements for term in terms):
        return False
    # A correction can precede its generated draft. Do not bypass that review window.
    return not db.scalar(
        select(Feedback.item_id)
        .where(
            Feedback.project_id == rev.project_id,
            Feedback.channel == "correction",
            Feedback.details["target_entity_ref"].as_string().in_(changed_refs),
            Feedback.status.not_in(("closed", "rejected")),
        )
        .limit(1)
    )


def _verified_history(ids, decisions, evidence):
    verified = {}
    merged = set()
    for run_id, key, status, links in decisions:
        if status not in ("PENDING", "EXTRACTED", "VERIFIED", "MERGED", "EXCLUDED"):
            return False
        identity = run_id, key
        if status == "VERIFIED":
            rules = _verified_rules(links, status)
            if identity in merged or not rules or len(rules) != len(links):
                return False
            verified[identity] = rules
        elif status == "MERGED":
            rules = _verified_rules(links, status)
            if len(rules) != len(links) or verified.get(identity) != rules:
                return False
            merged.add(identity)
        elif identity in verified:
            return False
    for run_id, key, status, required, links in evidence:
        if status == "EXCLUDED" and not required:
            continue
        identity = run_id, key
        if (
            status != "MERGED"
            or identity not in merged
            or not links
            or len(links) != len(verified[identity])
            or _verified_rules(links, status) != verified[identity]
        ):
            return False
        ids.discard(run_id)
    return verified if not ids else False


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
