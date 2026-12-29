"""Project-serialized admission, claim aggregation and immutable source attribution."""

import json
from collections import defaultdict
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import case as sql_case
from sqlalchemy import func, or_, select, update

from semantica_agent.core.errors import AppError
from semantica_agent.modules.iam.authz import get_project_effective_permissions, require_permission
from semantica_agent.modules.iam.usecases import _utc_now, record_actor_audit, resolve_job_actor
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope

from ..evolution_models import (
    CliEvolutionClue,
    DomainAssignment,
)
from ..evolution_models import EvolutionCase as Case
from ..evolution_models import EvolutionCaseSignal as Link
from ..evolution_models import EvolutionRejection as Rejection
from ..evolution_models import EvolutionRevisionSource as Source
from ..evolution_models import EvolutionSignal as Signal
from ..feedback_receipts import (
    is_personal_claim_feedback,
    mention_source_kind,
    snapshot_adopted_release,
)
from ..models import DistillationProposal, DistillationRevision
from .resolution import normalize

ROLES = {
    "BUSINESS_DEFINITION",
    "BUSINESS_EXCEPTION",
    "USAGE_HINT",
    "PHYSICAL_EXISTENCE",
    "LINEAGE_SUPPORT",
    "GRAIN_PROOF",
    "JOIN_PROOF",
    "HUMAN_CONFIRMATION",
}
CLI_CHANNEL = "cli_evolution_clue"
CLOSED = ("CLOSED", "VERIFIED_RESOLVED")


def role_allowed(channel, role):
    hints = {
        "correction",
        "gaps",
        "coldstart",
        "conversation",
        "cli",
        "cli_clue",
        "cli_evolution_clue",
        "sql_log",
    }
    if channel in hints:
        return role == "USAGE_HINT"
    if channel == "zone_a":
        return role in {"BUSINESS_DEFINITION", "BUSINESS_EXCEPTION"}
    if channel == "zone_b":
        return role in {"PHYSICAL_EXISTENCE", "LINEAGE_SUPPORT"}
    return role in ROLES


def can_manage(actor, pid):
    return bool(
        {"distill:manage", "admin:platform"} & set(get_project_effective_permissions(actor, pid))
    )


def authorize(db, pid, uid, *, write=False):
    if write:
        db.get(Project, pid, with_for_update=True, populate_existing=True)
    authorize_evolution_scope(
        db, project_id=pid, actor_user_id=uid, action="write" if write else "read"
    )


def assignments_for_actor(db, pid, uid):
    actor = resolve_job_actor(db, user_id=uid, job_id="resolution", project_id=pid)
    if not can_manage(actor, pid):
        return None
    authorize(db, pid, uid)
    return list(db.scalars(select(DomainAssignment).filter_by(project_id=pid)))


def locked(stmt):
    return stmt.with_for_update().execution_options(populate_existing=True)


def case_signals(db, pid, case_id):
    return list(
        db.scalars(
            select(Signal)
            .join(Link)
            .where(Link.project_id == pid, Link.case_id == case_id, Signal.project_id == pid)
            .order_by(Signal.created_at, Signal.signal_id)
        )
    )


def claim_groups(signals):
    groups = defaultdict(list)
    for signal in signals:
        claim = json.loads(signal.payload_json).get("expected_definition")
        if claim:
            claim = " ".join(claim.split())
            groups[claim].append(signal)
    result = []
    for claim, rows in groups.items():
        authoritative = [
            r.signal_id
            for r in rows
            if r.evidence_role in ("BUSINESS_DEFINITION", "BUSINESS_EXCEPTION")
        ]
        opinions = [r for r in rows if r.evidence_role == "USAGE_HINT"]
        result.append(
            dict(
                claim=claim,
                signal_ids=[r.signal_id for r in rows],
                unique_reporters=len({r.actor_user_id for r in opinions if r.actor_user_id}),
                trigger_count=len(opinions),
                authority_signal_ids=authoritative,
            )
        )
    return result


def aggregate(db, case, now):
    signals = case_signals(db, case.project_id, case.case_id)
    case.signal_count = len(signals)
    case.distinct_user_count = len(
        {s.actor_user_id for s in signals if s.actor_user_id and s.evidence_role == "USAGE_HINT"}
    )
    case.conflict_flag = len(claim_groups(signals)) > 1
    if case.conflict_flag:
        case.state = "CONFLICTED"
        case.priority = min(case.priority, "P1")
    case.updated_at = case.last_signal_at = now


def register_signal(
    db, *, project_id, actor_user_id, channel, source_id, target_ref=None, domain_key=None, **kwargs
):
    """Trusted producer API. The authenticated actor and the reporter may differ."""
    authorize(db, project_id, actor_user_id, write=True)
    assignment = (
        db.get(
            DomainAssignment, (project_id, domain_key), with_for_update=True, populate_existing=True
        )
        if domain_key
        else None
    )
    return _admit(
        db,
        project_id,
        channel=channel,
        source_id=source_id,
        target_ref=target_ref,
        domain_key=domain_key,
        owner=assignment.owner_user_id if assignment else None,
        **kwargs,
    )


def _admit(
    db,
    pid,
    *,
    channel,
    source_id,
    target_ref=None,
    domain_key=None,
    owner=None,
    reporter=None,
    expected_definition="",
    scope=None,
    effective_from=None,
    effective_to=None,
    subject=None,
    source_version="1",
    consent_version=1,
    evidence_role="USAGE_HINT",
    priority="P2",
    item_id=None,
    mention_key=None,
    source_kind="",
    requires_manual_review=False,
    batch=None,
):
    from ..feedback import checked, digest

    if not role_allowed(channel, evidence_role):
        raise AppError.invalid("INVALID_EVIDENCE_ROLE", "线索不能替代正式证明")
    if target_ref:
        checked(target_ref, 160, identifier="ref")
    claim = checked(expected_definition, multiline=True) if expected_definition else ""
    source_key = digest(channel, source_id, str(source_version))
    # Existing signal rows are immutable. A replay needs no additional row lock.
    existing = db.scalar(select(Signal).filter_by(project_id=pid, source_key=source_key))
    if existing:
        return db.scalar(
            select(Case)
            .join(Link)
            .where(Link.signal_id == existing.signal_id, Case.project_id == pid)
            .order_by(Link.linked_at.desc())
        )
    # Unknown targets remain isolated until explicitly merged by a reviewer.
    from ..feedback import PREFIXES

    fallback = item_id or source_id
    for prefix in PREFIXES.values():
        fallback = fallback.removeprefix(prefix)
    key = digest(
        target_ref or normalize(subject) or fallback,
        normalize(domain_key),
        scope or {},
        effective_from,
        effective_to,
    )
    normalized_claim = " ".join(claim.split())
    operation = digest(key, normalized_claim)
    rejection_key = digest("definition", key, normalized_claim)
    now = _utc_now()
    rejected = db.scalar(
        select(Rejection).where(
            Rejection.project_id == pid,
            Rejection.rejection_key == rejection_key,
            or_(Rejection.expires_at.is_(None), Rejection.expires_at > now),
        )
    )
    payload = dict(
        expected_definition=claim,
        source_version=str(source_version),
        consent_version=consent_version,
        operation_digest=operation,
        rejection_key=rejection_key,
        item_id=item_id,
    )
    if source_kind:
        payload["source_kind"] = source_kind
    if requires_manual_review:
        payload["requires_manual_review"] = True
    if mention_key is not None:
        payload["mention_key"] = mention_key
    signal = Signal(
        project_id=pid,
        signal_id=uuid4().hex,
        channel=channel,
        source_ref=source_id,
        source_key=source_key,
        actor_user_id=reporter,
        evidence_role=evidence_role,
        subject_key=key,
        target_ref=target_ref or None,
        redacted_summary=claim,
        payload_json=json.dumps(payload, ensure_ascii=False),
        created_at=now,
    )
    db.add(signal)
    if batch is not None:
        batch[key].append(
            (signal, domain_key, effective_from, effective_to, owner, priority, rejected)
        )
        return None
    db.flush()
    case = db.scalar(
        locked(
            select(Case).filter_by(project_id=pid, subject_key=key).where(Case.state.not_in(CLOSED))
        )
    )
    if not case:
        case = Case(
            case_id=uuid4().hex,
            project_id=pid,
            subject_key=key,
            target_ref=target_ref or None,
            target_kind=target_ref.partition(":")[0] if target_ref else None,
            domain_key=domain_key,
            owner_user_id=owner,
            effective_from=effective_from,
            effective_to=effective_to,
            state="OPEN",
            priority=priority,
            created_at=now,
            updated_at=now,
            generation=1,
        )
        db.add(case)
        db.flush()
    else:
        generation = case.generation
        changed = db.execute(
            update(Case)
            .where(
                Case.project_id == pid, Case.case_id == case.case_id, Case.generation == generation
            )
            .values(generation=generation + 1)
        )
        if not changed.rowcount:
            raise AppError.conflict("CASE_CHANGED", "事项已更新")
        case.priority = min(priority, case.priority)
    db.add(Link(project_id=pid, case_id=case.case_id, signal_id=signal.signal_id, linked_at=now))
    db.flush()
    aggregate(db, case, now)
    if rejected and not case.active_proposal_id and not case.conflict_flag:
        case.state = "DEFERRED"
        case.disposition = "previously_rejected"
        case.disposition_reason = "同一业务建议已被驳回，请补充新依据"
    elif case.disposition in ("previously_rejected", "SOURCE_REVOKED") and not rejected:
        case.disposition = case.disposition_reason = None
        if case.active_proposal_id:
            active_status = db.scalar(
                select(DistillationProposal.status).filter_by(
                    project_id=pid, proposal_id=case.active_proposal_id
                )
            )
            if active_status == "rejected":
                case.active_proposal_id = None
        if not case.conflict_flag:
            case.state = "OPEN"
    db.flush()
    return case


def dimensions(fields, details):
    return {
        key: fields.get(key) or details.get(key)
        for key in ("domain_key", "scope", "effective_from", "effective_to")
    }


def admit_mention(db, row, mention, *, batch=None, owners=None, clues=None):
    from ..conversations import decode_cli_ref

    fields = mention.fields
    key = mention.receipt_id or mention.fingerprint
    source = dict(
        channel=row.channel,
        source_id=key,
        source_version=row.content_version or 1,
        reporter=mention.user_id,
    )
    if mention.source_ref.startswith("cli_clue:"):
        decoded = decode_cli_ref(mention.source_ref)
        if not decoded or row.channel != "conversation":
            mention.fields = dict(fields, cli_clue_skipped="true")
            return None
        clue_id, version = decoded
        clue = (
            clues.get(clue_id)
            if clues is not None
            else db.scalar(
                select(CliEvolutionClue)
                .filter_by(project_id=row.project_id, clue_id=clue_id)
                .execution_options(populate_existing=True)
            )
        )
        if (
            not clue
            or clue.project_id != row.project_id
            or clue.release_id != row.release_id
            or clue.state != "ACTIVE"
            or clue.revoked_at is not None
            or clue.consent_version != version
        ):
            mention.fields = dict(fields, cli_clue_skipped="true")
            return None
        # Withdrawal replaces the entire signal payload. Keep the SQL join key on
        # the mention as well so a withdrawn signal never re-enters the inbox.
        mention.fields = dict(fields, cli_clue_id=clue_id)
        source = dict(
            channel=CLI_CHANNEL,
            source_id=clue_id,
            source_version=str(version),
            consent_version=version,
            reporter=clue.user_id,
            mention_key=key,
        )
    dims = dimensions(fields, row.details)
    terms = fields.get("missing_concepts") or []
    return _admit(
        db,
        row.project_id,
        **source,
        item_id=row.item_id,
        source_kind=mention_source_kind(mention, row),
        requires_manual_review=fields.get("requires_manual_review")
        or row.details.get("requires_manual_review"),
        expected_definition=fields.get("expected_definition", ""),
        target_ref=fields.get("target_entity_ref"),
        subject=terms[0] if len(terms) == 1 else None,
        **dims,
        batch=batch,
        owner=(owners or {}).get(dims["domain_key"]),
    )


def active_operation_job(db, row):
    """Reuse only the in-flight operation for an identical business claim."""
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import ACTIVE_STATES

    from ..feedback import Feedback

    target = row.details.get("target_entity_ref")
    if not target or not is_personal_claim_feedback(
        row.channel, row.details.get("source_kind", "")
    ):
        return None
    candidates = db.scalars(
        select(Feedback)
        .join(BackgroundJob)
        .where(
            Feedback.project_id == row.project_id,
            Feedback.channel == row.channel,
            Feedback.release_id == row.release_id,
            Feedback.status == "open",
            Feedback.details["target_entity_ref"].as_string() == target,
            BackgroundJob.project_id == row.project_id,
            BackgroundJob.kind == "feedback.draft",
            BackgroundJob.state.in_(ACTIVE_STATES),
        )
        .order_by(Feedback.item_id)
    )
    for other in candidates:
        if (
            is_personal_claim_feedback(other.channel, other.details.get("source_kind", ""))
            and dimensions({}, other.details) == dimensions({}, row.details)
            and " ".join(other.details["expected_definition"].split())
            == " ".join(row.details["expected_definition"].split())
            and not other.details.get("alternatives")
        ):
            return other.job_id
    return None


def _mention_signal():
    from ..feedback import Mention

    cli = Mention.source_ref.startswith("cli_clue:", autoescape=True)
    key = sql_case(
        (cli, Mention.fields["cli_clue_id"].as_string()),
        else_=func.coalesce(Mention.receipt_id, Mention.fingerprint),
    )
    return (Signal.source_ref == key) & (~cli | (Signal.channel == CLI_CHANNEL))


def _missing(pid):
    from ..feedback import Feedback, Mention

    # ask:chat alone cannot bind governance RLS. Mentions form the durable intake queue.
    # Include historical mentions with NULL receipt_id via coalesce(receipt_id, fingerprint).
    stmt = (
        select(Feedback, Mention)
        .join(Mention)
        .where(
            Feedback.project_id == pid,
            func.coalesce(Mention.fields["cli_clue_skipped"].as_string(), "") != "true",
            ~select(Signal.signal_id).where(Signal.project_id == pid, _mention_signal()).exists(),
        )
        .order_by(Mention.created_at, Mention.fingerprint)
    )
    return stmt


def _unbound(pid):
    from ..feedback import Feedback, Mention

    return (
        select(DistillationProposal.proposal_id)
        .join(
            Feedback,
            Feedback.details["proposal_id"].as_string() == DistillationProposal.proposal_id,
        )
        .join(Mention, Mention.item_id == Feedback.item_id)
        .where(
            Feedback.project_id == pid,
            DistillationProposal.project_id == pid,
            DistillationProposal.current_revision == 1,
            DistillationProposal.status == "pending_review",
            ~select(Source.id)
            .where(Source.project_id == pid, Source.proposal_id == DistillationProposal.proposal_id)
            .exists(),
        )
        .distinct()
    )


def _admit_batch(db, pid, rows):
    owners = dict(
        db.execute(
            select(DomainAssignment.domain_key, DomainAssignment.owner_user_id).filter_by(
                project_id=pid
            )
        ).all()
    )
    from ..conversations import decode_cli_ref

    ids = {ref[0] for _, mention in rows if (ref := decode_cli_ref(mention.source_ref))}
    clues = (
        {
            clue.clue_id: clue
            for clue in db.scalars(
                select(CliEvolutionClue)
                .where(CliEvolutionClue.project_id == pid, CliEvolutionClue.clue_id.in_(ids))
                .execution_options(populate_existing=True)
            )
        }
        if ids
        else {}
    )
    grouped = defaultdict(list)
    with db.no_autoflush:
        for row, mention in rows:
            admit_mention(db, row, mention, batch=grouped, owners=owners, clues=clues)
    if not grouped:
        return
    db.flush()
    existing = {
        case.subject_key: case
        for case in db.scalars(
            locked(
                select(Case)
                .where(
                    Case.project_id == pid,
                    Case.subject_key.in_(sorted(grouped)),
                    Case.state.not_in(CLOSED),
                )
                .order_by(Case.case_id)
            )
        )
    }
    now = _utc_now()
    for subject, signals in sorted(grouped.items()):
        first, domain, start, end, owner, priority, _ = signals[0]
        case = existing.get(subject)
        if not case:
            case = Case(
                case_id=uuid4().hex,
                project_id=pid,
                subject_key=subject,
                target_ref=first.target_ref,
                target_kind=first.target_ref.partition(":")[0] if first.target_ref else None,
                domain_key=domain,
                effective_from=start,
                effective_to=end,
                owner_user_id=owner,
                state="OPEN",
                priority=priority,
                created_at=now,
                updated_at=now,
                generation=len(signals),
            )
            db.add(case)
            existing[subject] = case
        else:
            case.generation += len(signals)
    db.flush()
    for subject, signals in sorted(grouped.items()):
        case = existing[subject]
        for signal, *_ in signals:
            db.add(
                Link(
                    project_id=pid, case_id=case.case_id, signal_id=signal.signal_id, linked_at=now
                )
            )
        if not case.active_proposal_id and all(s[-1] for s in signals):
            case.state = "DEFERRED"
            case.disposition = "previously_rejected"
            case.disposition_reason = "同一业务建议已被驳回，请补充新依据"
        elif case.disposition == "SOURCE_REVOKED" and not all(s[-1] for s in signals):
            case.disposition = case.disposition_reason = None
            if case.active_proposal_id:
                active_status = db.scalar(
                    select(DistillationProposal.status).filter_by(
                        project_id=pid, proposal_id=case.active_proposal_id
                    )
                )
                if active_status == "rejected":
                    case.active_proposal_id = None
            if not case.conflict_flag:
                case.state = "OPEN"
    db.flush()
    for case in sorted(existing.values(), key=lambda c: c.case_id):
        aggregate(db, case, now)
    db.flush()


def _has_pending_sync(db, pid):
    from ..feedback import Feedback

    missing = _missing(pid).with_only_columns(Feedback.item_id).order_by(None)
    return bool(db.scalar(select(missing.exists() | _unbound(pid).exists())))


def synchronize(db, pid, uid, *, project_locked=False):
    authorize(db, pid, uid)
    if not _has_pending_sync(db, pid):
        return
    if not project_locked:
        from semantica_agent.modules.warehouse.publication import lock_project

        lock_project(db, pid)
    authorize(db, pid, uid)
    _admit_batch(db, pid, db.execute(_missing(pid)).all())
    linked = db.scalars(_unbound(pid)).all()
    # A worker with chat-only credentials cannot write governance tables. Recover
    # only the inputs that existed when it sealed revision 1, before any editing.
    # Never let one rejected/duplicate proposal poison unrelated proposals in the project.
    batches = []
    reject_duplicates: list[tuple[str, str]] = []
    now = _utc_now()
    for proposal_id in sorted(linked):
        rev = db.scalar(
            select(DistillationRevision)
            .join(
                DistillationProposal,
                DistillationRevision.proposal_id == DistillationProposal.proposal_id,
            )
            .where(
                DistillationRevision.project_id == pid,
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == 1,
                DistillationProposal.current_revision == 1,
                DistillationProposal.status == "pending_review",
            )
        )
        if not rev or revision_sources(db, rev, uid):
            continue
        cases, sources = collect_sources(
            db,
            pid,
            uid,
            json.loads(rev.evidence_refs_json),
            json.loads(rev.evidence_items_json),
            cutoff=rev.created_at,
            allow_inactive=True,
        )
        if not cases:
            continue
        rejected_case = next(
            (case for case in cases if case.disposition in ("previously_rejected", "defer")),
            None,
        )
        conflict_case = next(
            (
                case
                for case in cases
                if case.active_proposal_id
                and case.active_proposal_id != proposal_id
                and db.scalar(
                    select(DistillationProposal.status).filter_by(
                        project_id=pid, proposal_id=case.active_proposal_id
                    )
                )
                != "rejected"
            ),
            None,
        )
        if rejected_case or conflict_case:
            reason = (
                "同一业务建议已被驳回，请补充新依据"
                if rejected_case
                else f"同一事项已有活动提案 {conflict_case.active_proposal_id}，已归并至原事项"
            )
            reject_duplicates.append((proposal_id, reason))
            batches.append((proposal_id, sources))
            continue
        for case in cases:
            case.active_proposal_id = proposal_id
            case.generation += 1
            case.state = "CONFLICTED" if case.conflict_flag else "NEEDS_REVIEW"
        batches.append((proposal_id, sources))
    # Finish all case mutations before locking proposals / first revisions (#80 -> #100 -> #110).
    for proposal_id, reason in reject_duplicates:
        prop = db.scalar(
            locked(
                select(DistillationProposal).filter_by(
                    project_id=pid, proposal_id=proposal_id, status="pending_review"
                )
            )
        )
        if prop:
            prop.status = "rejected"
            prop.rejected_revision = prop.current_revision
            prop.rejected_by_user_id = uid
            prop.rejected_reason = reason
            prop.rejected_at = prop.updated_at = now
    for proposal_id, sources in batches:
        freeze_revision_sources(
            db,
            project_id=pid,
            actor_user_id=uid,
            proposal_id=proposal_id,
            revision=1,
            sources=sources,
        )


def sync_pending_mentions(db, pid, uid):
    """Ingest unclustered Feedback/Mention rows inside a #20-locked tx before locking #80/#95+."""
    authorize(db, pid, uid)
    rows = db.execute(_missing(pid)).all()
    if rows:
        _admit_batch(db, pid, rows)


def sync_before_review(engine, pid, actor):
    # Finish intake in its own transaction, so even a refused approval leaves a
    # durable, inspectable R1. The writer rechecks after acquiring Project.
    from semantica_agent.db.engine import create_session_factory, database_session

    from ..feedback import Feedback

    if not can_manage(actor, pid):
        return
    with database_session(engine) as db:
        if not db.scalar(select(Feedback.item_id).where(Feedback.project_id == pid).limit(1)):
            return
        authorize(db, pid, actor.user.user_id)
        if not _has_pending_sync(db, pid):
            return
    with create_session_factory(engine).begin() as db:
        synchronize(db, pid, actor.user.user_id)


def ensure_current(db, pid, actor):
    from ..feedback import Feedback

    if can_manage(actor, pid):
        if not db.scalar(select(Feedback.item_id).where(Feedback.project_id == pid).limit(1)):
            return
        authorize(db, pid, actor.user.user_id)
        if _has_pending_sync(db, pid):
            raise AppError.conflict("FEEDBACK_CHANGED", "等待项目锁期间收到新反馈，请刷新重试")


def revision_sources(db, revision, uid, *, verify=False):
    authorize(db, revision.project_id, uid)
    sources = db.scalars(
        select(Source)
        .filter_by(
            project_id=revision.project_id,
            proposal_id=revision.proposal_id,
            revision_id=revision.revision_id,
        )
        .order_by(Source.source_type, Source.source_id)
    )
    cli_types = ("cli", "cli_clue", "cli_evolution_clue")
    result = []
    for row in sources:
        if verify:
            st = (row.source_type or "").lower()
            direct = (
                db.get(CliEvolutionClue, row.source_id, populate_existing=True)
                if row.source_id
                else None
            )
            sig = db.get(Signal, row.signal_id, populate_existing=True) if row.signal_id else None
            sig_clue = (
                db.get(CliEvolutionClue, sig.source_ref, populate_existing=True)
                if sig and sig.project_id == revision.project_id and sig.source_ref
                else None
            )
            if st in cli_types:
                clue = direct if (direct and direct.project_id == revision.project_id) else sig_clue
                if (
                    not clue
                    or clue.project_id != revision.project_id
                    or clue.state != "ACTIVE"
                    or clue.consent_version != row.consent_version
                ):
                    raise AppError.conflict("SOURCE_REVOKED", "来源授权已失效，请重新核对")
            elif direct and direct.project_id == revision.project_id:
                if direct.state != "ACTIVE" or direct.consent_version != row.consent_version:
                    raise AppError.conflict("SOURCE_REVOKED", "来源授权已失效，请重新核对")
            if sig and sig.project_id == revision.project_id:
                payload = json.loads(sig.payload_json or "{}")
                if payload.get("revoked") is True:
                    raise AppError.conflict("SOURCE_REVOKED", "来源授权已失效，请重新核对")
                if sig_clue and sig_clue.project_id == revision.project_id:
                    if (
                        sig_clue.state != "ACTIVE"
                        or sig_clue.consent_version != row.consent_version
                    ):
                        raise AppError.conflict("SOURCE_REVOKED", "来源授权已失效，请重新核对")
                elif (sig.channel or "").lower() in cli_types:
                    raise AppError.conflict("SOURCE_REVOKED", "来源授权已失效，请重新核对")
        result.append(
            dict(
                proposal_id=row.proposal_id,
                revision=revision.revision,
                source_channel=row.source_type,
                source_id=row.source_id,
                source_version=row.source_version,
                consent_version=row.consent_version,
                required=row.required,
                evidence_role=row.evidence_role,
                signal_id=row.signal_id,
            )
        )
    _mark_personal_sources(db, revision.project_id, result, revision=revision)
    return result


def freeze_revision_sources(db, *, project_id, actor_user_id, proposal_id, revision, sources):
    authorize(db, project_id, actor_user_id)
    rev = db.scalar(
        locked(
            select(DistillationRevision).filter_by(
                project_id=project_id, proposal_id=proposal_id, revision=revision
            )
        )
    )
    if not rev or revision_sources(db, rev, actor_user_id):
        raise AppError.conflict("REVISION_SOURCES_FROZEN", "修订不存在或来源已冻结")
    for source in sources:
        role = source["evidence_role"]
        sid = source.get("signal_id")
        channel = source["source_channel"]
        if not role_allowed(channel, role):
            raise AppError.invalid("INVALID_EVIDENCE_ROLE", "证据角色无效")
        if sid:
            signal = db.get(Signal, sid)
            if (
                not signal
                or signal.project_id != project_id
                or (signal.channel, signal.source_ref, signal.evidence_role)
                != (channel, source["source_id"], role)
            ):
                raise AppError.invalid("INVALID_SOURCE", "来源不匹配")
        db.add(
            Source(
                id=uuid4().hex,
                project_id=project_id,
                proposal_id=proposal_id,
                revision_id=rev.revision_id,
                source_type=channel,
                source_id=source["source_id"],
                signal_id=sid,
                source_version=str(source["source_version"]),
                consent_version=source["consent_version"],
                required=source["required"],
                evidence_role=role,
                frozen_at=_utc_now(),
            )
        )
    db.flush()
    return revision_sources(db, rev, actor_user_id, verify=True)


def collect_sources(db, pid, uid, refs, items, *, cutoff=None, allow_inactive=False):
    """Only consume feedback identified by this revision, never every signal on its case."""
    from ..feedback import PREFIXES, Feedback, Mention

    feedback = [r for r in refs if r.startswith(tuple(PREFIXES.values()))]
    sources = {}
    cases = []
    if feedback:
        authorize(db, pid, uid)
        missing = _missing(pid).where(Feedback.item_id.in_(feedback))
        _admit_batch(db, pid, db.execute(missing).all())
        rows = db.execute(
            select(Signal, Feedback)
            .join(Mention, _mention_signal())
            .join(Feedback, Feedback.item_id == Mention.item_id)
            .where(
                Signal.project_id == pid,
                Feedback.project_id == pid,
                Feedback.item_id.in_(feedback),
                (Signal.channel == Feedback.channel)
                | ((Signal.channel == CLI_CHANNEL) & (Feedback.channel == "conversation")),
                Mention.created_at <= cutoff if cutoff else True,
            )
        )
        for signal, row in rows:
            payload = json.loads(signal.payload_json or "{}")
            consent = payload.get("consent_version", 1)
            if signal.channel == CLI_CHANNEL and payload.get("revoked"):
                raise AppError.conflict("SOURCE_REVOKED", "来源授权已失效，请重新核对")
            sources[signal.channel, signal.source_ref] = dict(
                source_channel=signal.channel,
                source_id=signal.source_ref,
                source_version=str(
                    consent if signal.channel == CLI_CHANNEL else row.content_version
                ),
                signal_id=signal.signal_id,
                evidence_role=signal.evidence_role,
                required=True,
                consent_version=consent if type(consent) is int and consent > 0 else 1,
            )
        if sources:
            stmt = (
                select(Case)
                .where(
                    Case.project_id == pid,
                    Case.state.not_in(CLOSED),
                    Case.case_id.in_(
                        select(Link.case_id).where(
                            Link.project_id == pid,
                            Link.signal_id.in_([s["signal_id"] for s in sources.values()]),
                        )
                    ),
                )
                .order_by(Case.case_id)
            )
            cases = list(db.scalars(locked(stmt)))
            if not cases or (
                not allow_inactive
                and any(case.disposition in ("previously_rejected", "defer") for case in cases)
            ):
                raise AppError.conflict("CASE_NOT_ACTIVE", "事项已处置，请重新核对")
    return cases, replace_anchors(list(sources.values()), [], items)


def replace_anchors(previous, old_items, items):
    anchors = {
        (item.get("source_type"), item.get("doc_id") or item.get("evidence_id"))
        for item in old_items
    }
    sources = {
        (s["source_channel"], s["source_id"]): s
        for s in previous
        if s.get("signal_id") or (s["source_channel"], s["source_id"]) not in anchors
    }
    for item in items:
        kind = item.get("source_type")
        key = item.get("doc_id") or item.get("evidence_id")
        if kind and key:
            role = {
                "zone_a": "BUSINESS_DEFINITION",
                "zone_b": "PHYSICAL_EXISTENCE",
                "manual": "HUMAN_CONFIRMATION",
            }.get(kind, "USAGE_HINT")
            sources[kind, key] = dict(
                source_channel=kind,
                source_id=key,
                source_version=item.get("version_id") or "1",
                evidence_role=role,
                required=True,
                consent_version=1,
            )
    return list(sources.values())


def proposals_cases(db, pid, proposal_ids, actor, *, lock=True, fail_on_reassigned=True):
    """Load (and optionally lock) EvolutionCases & sources for a batch in strict PK order."""
    ordered = sorted(set(proposal_ids))
    if not ordered or not can_manage(actor, pid):
        empty = {p: [] for p in ordered}
        return empty if fail_on_reassigned else (empty, set())
    authorize(db, pid, actor.user.user_id)
    from ..feedback import Feedback, Mention

    def maybe_lock(stmt):
        return locked(stmt) if lock else stmt

    source_ids = select(Source.source_id).where(
        Source.project_id == pid, Source.proposal_id.in_(ordered)
    )
    if lock:
        list(
            db.scalars(
                maybe_lock(
                    select(CliEvolutionClue)
                    .where(
                        CliEvolutionClue.project_id == pid,
                        CliEvolutionClue.clue_id.in_(source_ids),
                    )
                    .order_by(CliEvolutionClue.clue_id)
                )
            )
        )
        mention_key = func.coalesce(Mention.receipt_id, Mention.fingerprint)
        item_ids = select(Mention.item_id).where(mention_key.in_(source_ids))
        list(
            db.scalars(
                maybe_lock(
                    select(Feedback)
                    .where(Feedback.project_id == pid, Feedback.item_id.in_(item_ids))
                    .order_by(Feedback.item_id)
                )
            )
        )
        list(
            db.scalars(
                maybe_lock(
                    select(Mention)
                    .where(
                        Mention.item_id.in_(select(Feedback.item_id).filter_by(project_id=pid)),
                        mention_key.in_(source_ids),
                    )
                    .order_by(Mention.fingerprint)
                )
            )
        )
    assoc_rows = db.execute(
        select(Source.proposal_id, Link.case_id)
        .join(Link, (Link.signal_id == Source.signal_id) & (Link.project_id == Source.project_id))
        .where(Source.project_id == pid, Source.proposal_id.in_(ordered))
    ).all()
    assoc_by_case = defaultdict(set)
    for prop_id, cid in assoc_rows:
        assoc_by_case[cid].add(prop_id)
    cases = list(
        db.scalars(
            maybe_lock(
                select(Case)
                .where(
                    Case.project_id == pid,
                    or_(
                        Case.active_proposal_id.in_(ordered),
                        (Case.case_id.in_(list(assoc_by_case))) & Case.state.not_in(CLOSED),
                    ),
                )
                .order_by(Case.case_id)
            )
        )
    )
    by_proposal = {p: [] for p in ordered}
    reassigned: set[str] = set()
    for c in cases:
        owners = set(assoc_by_case.get(c.case_id, ()))
        if c.active_proposal_id in by_proposal:
            owners.add(c.active_proposal_id)
        for prop_id in owners:
            if c.active_proposal_id != prop_id:
                if fail_on_reassigned:
                    raise AppError.conflict("CASE_PROPOSAL_CHANGED", "事项已关联其他提案")
                reassigned.add(prop_id)
                continue
            by_proposal[prop_id].append(c)
    return by_proposal if fail_on_reassigned else (by_proposal, reassigned)


def proposal_cases(db, pid, proposal_id, actor):
    if not can_manage(actor, pid):
        return []
    authorize(db, pid, actor.user.user_id)
    # Lock the frozen inputs before the case and proposal. Never lock an unrelated
    # project's source even when an imported reference is invalid.
    from ..feedback import Feedback, Mention

    source_ids = select(Source.source_id).where(
        Source.project_id == pid, Source.proposal_id == proposal_id
    )
    list(
        db.scalars(
            locked(
                select(CliEvolutionClue)
                .where(CliEvolutionClue.project_id == pid, CliEvolutionClue.clue_id.in_(source_ids))
                .order_by(CliEvolutionClue.clue_id)
            )
        )
    )
    mention_key = func.coalesce(Mention.receipt_id, Mention.fingerprint)
    item_ids = select(Mention.item_id).where(mention_key.in_(source_ids))
    list(
        db.scalars(
            locked(
                select(Feedback)
                .where(Feedback.project_id == pid, Feedback.item_id.in_(item_ids))
                .order_by(Feedback.item_id)
            )
        )
    )
    list(
        db.scalars(
            locked(
                select(Mention)
                .where(
                    Mention.item_id.in_(select(Feedback.item_id).filter_by(project_id=pid)),
                    mention_key.in_(source_ids),
                )
                .order_by(Mention.fingerprint)
            )
        )
    )
    associated = (
        select(Link.case_id)
        .join(Source, (Link.signal_id == Source.signal_id) & (Source.project_id == Link.project_id))
        .where(Source.project_id == pid, Source.proposal_id == proposal_id)
    )
    cases = list(
        db.scalars(
            locked(
                select(Case)
                .where(
                    Case.project_id == pid,
                    or_(
                        Case.active_proposal_id == proposal_id,
                        (Case.case_id.in_(associated)) & Case.state.not_in(CLOSED),
                    ),
                )
                .order_by(Case.case_id)
            )
        )
    )
    if any(c.active_proposal_id != proposal_id for c in cases):
        raise AppError.conflict("CASE_PROPOSAL_CHANGED", "事项已关联其他提案")
    return cases


def extend_sources(db, pid, proposal_id, sources, *, cases=()):
    from ..feedback import Feedback, Mention, check_scan_sources

    by_sig = {s["signal_id"]: s for s in sources if s.get("signal_id")}
    case_ids = [c.case_id for c in cases]
    case_signals_subq = (
        select(Link.signal_id).where(Link.project_id == pid, Link.case_id.in_(case_ids))
        if case_ids
        else None
    )
    cond = or_(
        Feedback.details["proposal_id"].as_string() == proposal_id,
        Feedback.details["prior_proposal_id"].as_string() == proposal_id,
    )
    if case_signals_subq is not None:
        cond = or_(cond, Signal.signal_id.in_(case_signals_subq))
    rows = db.execute(
        select(Signal, Feedback)
        .join(Mention, _mention_signal())
        .join(Feedback, Mention.item_id == Feedback.item_id)
        .where(
            Signal.project_id == pid,
            Feedback.project_id == pid,
            (Feedback.channel == Signal.channel)
            | ((Signal.channel == CLI_CHANNEL) & (Feedback.channel == "conversation")),
            cond,
        )
        .order_by(Signal.signal_id)
    )
    checked_rows: set[str] = set()
    for signal, row in rows:
        if not role_allowed(signal.channel, signal.evidence_role):
            raise AppError.conflict("INVALID_EVIDENCE_ROLE", "新增来源证据角色无效")
        payload = json.loads(signal.payload_json or "{}")
        if signal.channel == CLI_CHANNEL and payload.get("revoked"):
            if signal.signal_id in by_sig:
                raise AppError.conflict("SOURCE_REVOKED", "来源授权已失效，请重新核对")
            continue
        consent = payload.get("consent_version")
        if payload.get("item_id") != row.item_id or type(consent) is not int or consent <= 0:
            raise AppError.conflict("FEEDBACK_CHANGED", "新增来源元数据不完整")
        owner = row.details.get("proposal_id")
        if owner not in (None, proposal_id):
            raise AppError.conflict("FEEDBACK_CHANGED", "新增来源已归属其他提案")
        if row.item_id not in checked_rows:
            check_scan_sources(db, row, require_current=False)
            checked_rows.add(row.item_id)
        # Re-link prior proposal_id (or unlinked case feedback) before verified_inputs().
        if owner is None:
            if row.details.get("prior_proposal_id") not in (None, proposal_id):
                raise AppError.conflict("FEEDBACK_CHANGED", "新增来源归属已变化")
            row.details = dict(row.details, proposal_id=proposal_id)
        version = str(consent if signal.channel == CLI_CHANNEL else row.content_version)
        if signal.signal_id in by_sig:
            by_sig[signal.signal_id]["source_version"] = version
            by_sig[signal.signal_id]["consent_version"] = consent
        else:
            entry = dict(
                source_channel=signal.channel,
                source_id=signal.source_ref,
                signal_id=signal.signal_id,
                source_version=version,
                consent_version=consent,
                required=True,
                evidence_role=signal.evidence_role,
            )
            sources.append(entry)
            by_sig[signal.signal_id] = entry
    _mark_personal_sources(db, pid, sources)
    return sources


def snapshot_adopted_releases(db, proposal, rev, uid):
    """Persist adopted_release_id before reopen or draft edit resets proposal delivery pointers."""
    if proposal.status != "approved" or (
        not proposal.committed_sha and proposal.commit_status != "evidence_only"
    ):
        return
    from semantica_agent.modules.builds.delivery import revision_delivery

    sources = revision_sources(db, rev, uid)
    mentions = _personal_mentions(db, proposal.project_id, sources)
    if not mentions:
        return
    commit_sha = (
        rev.base_c_commit if proposal.commit_status == "evidence_only" else proposal.committed_sha
    )
    delivery = revision_delivery(
        db,
        proposal.project_id,
        proposal.build_job_id or proposal.commit_job_id,
        commit_sha,
        affected=[],
    )
    release = delivery.published_release or (
        delivery.current_release if delivery.effective else None
    )
    if not release and delivery.current_release:
        from .verification import effective_proposals_in_release

        if proposal.proposal_id in effective_proposals_in_release(
            db, proposal.project_id, delivery.current_release, [proposal.proposal_id]
        ):
            release = delivery.current_release
    if not release:
        return
    for m in mentions:
        if (
            m.personal_disposition in ("accepted", "partially_accepted")
            and not m.adopted_release_id
            and m.fields.get("approved_proposal_id") == proposal.proposal_id
            and m.fields.get("approved_revision") == rev.revision
        ):
            snapshot_adopted_release(
                db, m, release, adoption=m.personal_disposition, approved_revision=rev.revision
            )


def reset_cases(cases, ts):
    for case in cases:
        case.generation += 1
        case.updated_at = ts
        case.state = "CONFLICTED" if case.conflict_flag else "NEEDS_REVIEW"


def _feedback_mentions(db, pid, sources):
    from ..feedback import Feedback, Mention

    keys = {
        (s["source_channel"], s["source_id"])
        for s in sources
        if s["source_channel"] in ("correction", "gaps")
    }
    if not keys:
        return []
    rows = db.execute(
        select(Mention, Feedback)
        .join(Feedback)
        .where(
            Feedback.project_id == pid,
            Feedback.channel.in_(("correction", "gaps")),
            func.coalesce(Mention.receipt_id, Mention.fingerprint).in_([key for _, key in keys]),
        )
    )
    return [
        (m, row.channel, mention_source_kind(m, row))
        for m, row in rows
        if (row.channel, m.receipt_id or m.fingerprint) in keys
    ]


def _personal_mentions(db, pid, sources):
    return [
        m
        for m, channel, kind in _feedback_mentions(db, pid, sources)
        if is_personal_claim_feedback(channel, kind)
    ]


def _mark_personal_sources(db, pid, sources, *, revision=None):
    mentions = {
        (channel, m.receipt_id or m.fingerprint): (m, kind)
        for m, channel, kind in _feedback_mentions(db, pid, sources)
    }
    for source in sources:
        channel = source["source_channel"]
        mention, kind = mentions.get((channel, source["source_id"]), (None, ""))
        if kind:
            source["source_kind"] = kind
        source["requires_personal_verification"] = is_personal_claim_feedback(channel, kind)
        if revision is None:
            continue
        source.update(verification_conclusion=None, verification_revision=None)
        saved = mention.fields.get("draft_verifications") if mention else None
        if not isinstance(saved, dict):
            continue
        prefix = f"{revision.proposal_id}:"
        key = f"{prefix}{revision.revision}"
        if key in saved:
            source.update(
                verification_conclusion=saved[key], verification_revision=revision.revision
            )
        else:
            source["verification_revision"] = max(
                (
                    number
                    for k in saved
                    if k.startswith(prefix)
                    and (n := k[len(prefix) :]).isdecimal()
                    and len(n) <= len(str(revision.revision))
                    and 0 < (number := int(n)) < revision.revision
                ),
                default=None,
            )


def _has_claim(signal):
    payload = json.loads(signal.payload_json)
    return payload.get("expected_definition") or is_personal_claim_feedback(
        signal.channel, payload.get("source_kind", "")
    )


def stage_verification(db, rev, decisions, sources):
    mentions = _personal_mentions(db, rev.project_id, sources)
    authorize(db, rev.project_id, rev.edited_by_user_id)
    subjects = dict(
        db.execute(
            select(Signal.source_ref, Signal.subject_key).where(
                Signal.project_id == rev.project_id,
                Signal.signal_id.in_([s.get("signal_id") for s in sources]),
            )
        ).all()
    )
    accepted = defaultdict(set)
    for m in mentions:
        m_key = m.receipt_id or m.fingerprint
        if m_key not in subjects:
            raise AppError.conflict("INVALID_SOURCE", "未找到核验信号")
        if decisions.get(m_key) in ("accepted", "partially_accepted"):
            accepted[subjects[m_key]].add(" ".join(m.fields["expected_definition"].split()))
    if any(len(claims) > 1 for claims in accepted.values()) or decisions.keys() - {
        m.receipt_id or m.fingerprint for m in mentions
    }:
        raise AppError.conflict("CONFLICTING_ADOPTION", "互斥建议不可同时采纳")
    kinds = {
        m.fingerprint: kind
        for m, channel, kind in _feedback_mentions(db, rev.project_id, sources)
        if is_personal_claim_feedback(channel, kind)
    }
    for m in mentions:
        m_key = m.receipt_id or m.fingerprint
        verdict = decisions.get(m_key)
        claims = accepted[subjects[m_key]]
        if (
            not verdict
            and kinds.get(m.fingerprint) not in ("mcp_correction", "mcp_supplement")
            and claims
            and " ".join(m.fields["expected_definition"].split()) not in claims
        ):
            verdict = "rejected"
        if verdict:
            key = f"{rev.proposal_id}:{rev.revision}"
            m.fields = dict(
                m.fields,
                draft_verifications={**m.fields.get("draft_verifications", {}), key: verdict},
            )


def stage_group_approval(db, proposal, rev, cases, uid, now):
    """Validate and hold EvolutionCases for a CommitGroup without premature receipt writes."""
    checked = check_decision(db, proposal, rev, cases, uid, True)
    if checked is None:
        return
    for case in cases:
        if case.state not in ("OPEN", "NEEDS_REVIEW", "CONFLICTED", "DRAFTING"):
            raise AppError.conflict("CASE_STATE_INVALID", "事项当前状态不允许提交")
        case.state = "APPROVED"
        case.conflict_flag = False
        case.generation += 1
        case.updated_at = now


def finalize_group_approval(db, proposal, rev, cases, executor_uid, approved_by_uid, reason, now):
    """Persist personal dispositions and declined rejections only when the CommitGroup commits."""
    if not cases:
        return
    sources = revision_sources(db, rev, executor_uid, verify=False)
    ids = {s["signal_id"] for s in sources if s["signal_id"]}
    if not ids:
        return
    key = f"{rev.proposal_id}:{rev.revision}"
    mentions = _personal_mentions(db, proposal.project_id, sources)
    declined = set()
    for m in mentions:
        verdict = m.fields.get("draft_verifications", {}).get(key)
        m_key = m.receipt_id or m.fingerprint
        if verdict:
            m.fields = dict(
                m.fields, approved_proposal_id=rev.proposal_id, approved_revision=rev.revision
            )
            m.adopted_release_id = None
            m.personal_disposition = verdict
            if verdict in ("rejected", "unrelated"):
                declined.add(m_key)
    for case in cases:
        signals = case_signals(db, case.project_id, case.case_id)
        if declined:
            reject_signals(
                db,
                case,
                [s for s in signals if s.signal_id in ids and s.source_ref in declined],
                approved_by_uid,
                reason or "未采纳本次建议",
                now,
            )
        post_seal = [s for s in signals if s.signal_id not in ids and _has_claim(s)]
        if post_seal:
            # Post-Git recovery must never erase newly arrived conflicting feedback.
            aggregate(db, case, now)
            if not case.conflict_flag:
                case.state = "NEEDS_REVIEW"
        else:
            case.state = "COMMITTED"
            case.conflict_flag = False
        case.generation += 1
        case.updated_at = now


def reopen_aborted_cases(db, cases, ts):
    """Restore EvolutionCases whose CommitGroup aborted back to pending review."""
    for case in cases:
        if case.state == "APPROVED":
            aggregate(db, case, ts)
            case.state = (
                "CONFLICTED"
                if case.conflict_flag
                else ("NEEDS_REVIEW" if case.active_proposal_id else "OPEN")
            )
            case.generation += 1
            case.updated_at = ts


def check_decision(db, proposal, rev, cases, uid, approved):
    from ..feedback import PREFIXES

    sources = revision_sources(db, rev, uid, verify=approved)
    ids = {s["signal_id"] for s in sources if s["signal_id"]}
    if not cases:
        if ids and (
            db.scalar(
                select(Link.case_id)
                .where(Link.project_id == proposal.project_id, Link.signal_id.in_(ids))
                .limit(1)
            )
            or any(s["source_channel"] in PREFIXES for s in sources if s["signal_id"])
        ):
            raise AppError.conflict("CASE_PROPOSAL_CHANGED", "修订已失去事项关联")
        return None
    if not ids:
        raise AppError.conflict("REVISION_SOURCES_MISSING", "受治理提案缺少冻结来源")
    key = f"{rev.proposal_id}:{rev.revision}"
    mentions = _personal_mentions(db, proposal.project_id, sources)
    if approved:
        for case in cases:
            unreviewed = [
                s
                for s in case_signals(db, case.project_id, case.case_id)
                if s.signal_id not in ids and _has_claim(s)
            ]
            if unreviewed:
                raise AppError.conflict(
                    "FEEDBACK_CHANGED", "存在未纳入本修订的相反意见，请重新核对"
                )
    if (
        approved
        and any(case.conflict_flag for case in cases)
        and len({m.fields.get("expected_definition") for m in mentions}) > 1
        and not all(key in m.fields.get("draft_verifications", {}) for m in mentions)
    ):
        raise AppError.conflict("DISTILL_CONFLICT_UNRESOLVED", "请逐项核验本修订的相反意见")
    if approved:
        verified = {
            m.receipt_id or m.fingerprint
            for m in mentions
            if key in m.fields.get("draft_verifications", {})
        }
        if any(
            s["requires_personal_verification"] and s["source_id"] not in verified for s in sources
        ):
            raise AppError.conflict("DISTILL_CONFLICT_UNRESOLVED", "请逐项核验本修订的个人主张")
    return sources, ids, key, mentions


def apply_decision(db, proposal, rev, cases, uid, approved, reason, now):
    checked = check_decision(db, proposal, rev, cases, uid, approved)
    if checked is None:
        return
    sources, ids, key, mentions = checked
    declined = set()
    preserved = set()
    for m in mentions:
        verdict = m.fields.get("draft_verifications", {}).get(key) if approved else "rejected"
        m_key = m.receipt_id or m.fingerprint
        if (
            not approved
            and m.personal_disposition in ("accepted", "partially_accepted")
            and m.adopted_release_id
        ):
            # Never erase a published adoption when a later reopened draft is rejected.
            preserved.add(m_key)
            continue
        if verdict:
            m.fields = dict(
                m.fields, approved_proposal_id=rev.proposal_id, approved_revision=rev.revision
            )
            m.adopted_release_id = None
            m.personal_disposition = verdict
            if verdict in ("rejected", "unrelated"):
                declined.add(m_key)
    for case in cases:
        if not approved or declined:
            signals = case_signals(db, case.project_id, case.case_id)
            reject_signals(
                db,
                case,
                [
                    s
                    for s in signals
                    if s.signal_id in ids
                    and s.source_ref not in preserved
                    and (not approved or s.source_ref in declined)
                ],
                uid,
                reason or "未采纳本次建议",
                now,
            )
        case.state = "APPROVED" if approved else "CLOSED"
        if approved:
            case.conflict_flag = False
        case.generation += 1
        case.updated_at = now


def reject_signals(db, case, signals, uid, reason, now):
    for signal in signals:
        payload = json.loads(signal.payload_json)
        db.add(
            Rejection(
                rejection_id=uuid4().hex,
                project_id=case.project_id,
                case_id=case.case_id,
                proposal_id=case.active_proposal_id,
                rejection_key=payload["rejection_key"],
                operation_digest=payload["operation_digest"],
                reason=reason,
                rejected_by_user_id=uid,
                rejected_at=now,
                expires_at=now + timedelta(days=30),
            )
        )


def dispose(db, pid, case_id, actor, payload, request_id):
    from ..feedback import Feedback, Mention, checked

    uid = actor.user.user_id
    action = payload.action
    authorize(db, pid, uid, write=True)
    ensure_current(db, pid, actor)
    if action == "assign_domain_owner":
        if not payload.domain_key or not payload.owner_user_id:
            raise AppError.invalid("INVALID_OWNER", "请指定业务域和负责人")
        owner = resolve_job_actor(
            db, user_id=payload.owner_user_id, project_id=pid, job_id="assign"
        )
        require_permission(owner, "distill:manage", project_id=pid)
        domain = db.get(
            DomainAssignment,
            (pid, payload.domain_key),
            with_for_update=True,
            populate_existing=True,
        )
        if not domain:
            raise AppError.invalid("INVALID_DOMAIN", "业务域尚未登记")
    ids = {case_id}
    if action == "merge":
        if not payload.target_case_id or payload.target_case_id == case_id:
            raise AppError.invalid("INVALID_MERGE", "请选择另一事项")
        ids.add(payload.target_case_id)
    if action in ("close_duplicate", "answered_by_existing"):
        receipts = (
            select(Signal.source_ref)
            .join(Link)
            .where(
                Signal.project_id == pid,
                Link.case_id == case_id,
                Signal.channel.in_(("correction", "gaps")),
            )
        )
        list(
            db.scalars(
                locked(
                    select(Mention)
                    .where(
                        Mention.item_id.in_(select(Feedback.item_id).filter_by(project_id=pid)),
                        func.coalesce(Mention.receipt_id, Mention.fingerprint).in_(receipts),
                    )
                    .order_by(Mention.fingerprint)
                )
            )
        )
    cases = {
        c.case_id: c
        for c in db.scalars(
            locked(
                select(Case)
                .where(Case.project_id == pid, Case.case_id.in_(ids))
                .order_by(Case.case_id)
            )
        )
    }
    if cases.keys() != ids:
        raise AppError.not_found("CASE_NOT_FOUND", "事项不存在")
    case = cases[case_id]
    allow_assignment = False
    if case.active_proposal_id and action == "assign_domain_owner":
        proposal = db.scalar(
            locked(
                select(DistillationProposal).filter_by(
                    project_id=pid, proposal_id=case.active_proposal_id, status="pending_review"
                )
            )
        )
        if proposal:
            rev = db.scalar(
                locked(
                    select(DistillationRevision).filter_by(
                        project_id=pid,
                        proposal_id=proposal.proposal_id,
                        revision=proposal.current_revision,
                    )
                )
            )
            allow_assignment = bool(
                rev
                and not json.loads(rev.files_json)
                and json.loads(rev.impact_summary_json).get("review_only_blocker")
                and any(
                    p["description"].startswith("unassigned:")
                    for p in json.loads(rev.pending_items_json)
                )
            )
    if (
        any(
            (c.active_proposal_id and not allow_assignment) or c.state in CLOSED
            for c in cases.values()
        )
        or case.generation != payload.expected_generation
    ):
        raise AppError.conflict("CASE_CHANGED", "事项已更新或已有提案")
    now = _utc_now()
    reason = checked(payload.reason, multiline=True) if payload.reason else action
    signals = case_signals(db, pid, case_id)
    state = "CLOSED"
    if action == "merge":
        target = cases[payload.target_case_id]
        if (
            payload.target_expected_generation is not None
            and target.generation != payload.target_expected_generation
        ):
            raise AppError.conflict("CASE_CHANGED", "目标事项已更新")
        for signal in signals:
            db.add(
                Link(
                    project_id=pid,
                    case_id=target.case_id,
                    signal_id=signal.signal_id,
                    linked_at=now,
                )
            )
        db.flush()
        aggregate(db, target, now)
        target.generation += 1
    elif action == "assign_domain_owner":
        domain.owner_user_id = case.owner_user_id = payload.owner_user_id
        domain.updated_at = now
        domain.updated_by_user_id = uid
        case.domain_key = domain.domain_key
        state = (
            "CONFLICTED" if case.conflict_flag else ("NEEDS_REVIEW" if allow_assignment else "OPEN")
        )
    elif action == "defer":
        state = "DEFERRED"
    elif action == "supplement":
        state = "CONFLICTED" if case.conflict_flag else "INVESTIGATING"
    else:
        # Close the matching pre-draft intake in the same transaction as its case.
        db.execute(
            update(Feedback)
            .where(
                Feedback.project_id == pid,
                Feedback.status == "pending_triage",
                Feedback.item_id.in_(
                    select(Mention.item_id).where(
                        func.coalesce(Mention.receipt_id, Mention.fingerprint).in_(receipts)
                    )
                ),
            )
            .values(status="closed")
        )
        reject_signals(db, case, signals, uid, reason, now)
        sources = [dict(source_channel=s.channel, source_id=s.source_ref) for s in signals]
        for mention in _personal_mentions(db, pid, sources):
            if mention.personal_disposition in (None, "undecided"):
                mention.personal_disposition = (
                    "unrelated" if action == "answered_by_existing" else "rejected"
                )
    if action == "defer":
        reject_signals(db, case, signals, uid, reason, now)
    result = db.execute(
        update(Case)
        .where(
            Case.project_id == pid,
            Case.case_id == case_id,
            Case.generation == payload.expected_generation,
        )
        .values(
            generation=Case.generation + 1,
            state=state,
            disposition=action,
            disposition_reason=reason,
            updated_at=now,
        )
    )
    if not result.rowcount:
        raise AppError.conflict("CASE_CHANGED", "事项已更新")
    record_actor_audit(
        db,
        actor,
        action="case_" + action,
        outcome="success",
        request_id=request_id,
        now=now,
        project_id=pid,
        target_id=case_id,
        reason_code=reason,
    )
    return dict(case_id=case_id, status=state, generation=payload.expected_generation + 1)
