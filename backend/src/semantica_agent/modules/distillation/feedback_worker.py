"""Run inference outside locks. Publish only a reviewed-queue draft under a live lease."""

import http.client

from sqlalchemy import select
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.snapshots import preload_evidence
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import JobExecutionOutcome, complete_in_session
from semantica_agent.modules.projects.models import Project

from . import investigation
from .evolution import clustering
from .feedback import (
    Feedback,
    _comparable_details,
    check_scan_sources,
    feedback_reasons,
    invalid,
    redact_contacts,
    requires_manual_review,
)
from .models import DistillationProposal
from .usecases import (
    _maybe_auto_approve_in_session,
    _register_draft,
    _resolve_frozen_project_context,
    _zone_a_anchors,
)


def _investigate(engine, settings, job, row):
    d = redact_contacts(row.details)
    if "reasons" not in d:
        with Session(engine) as db:
            d["reasons"] = feedback_reasons(db, row)
    frozen = d["frozen"]
    return investigation.investigate(
        engine,
        settings,
        project_id=row.project_id,
        user_id=job.user_id,
        release_id=row.release_id,
        backend=frozen["backend"],
        project_type=frozen["project_type"],
        frozen=frozen,
        source=row.channel,
        source_kind=d.get("source_kind", ""),
        contribution_kind=d.get("contribution_kind"),
        domain_key=d.get("domain_key"),
        scope_context=d.get("scope"),
        effective_from=d.get("effective_from"),
        effective_to=d.get("effective_to"),
        source_id=row.item_id,
        job_id=job.job_id,
        job_lease=(job.job_id, job.lease_token, job.attempt),
        is_p0=row.details.get("priority") == "P0",
        require_management=bool(
            job.payload.get("retry")
            or row.channel in {"conversation", "coldstart"}
            or job.kind == "distillation.regenerate"
        ),
        question=d["question"],
        target=d["target_entity_ref"] or (d["missing_concepts"] or [d["question"]])[0],
        missing=d["missing_concepts"],
        searched=d["searched_scope"],
        expert_hint=d["expert_hint"],
        reason="\n".join(d.get("reasons") or [d["reason"]]),
        expected_definition=d["expected_definition"],
        tables=d["candidate_b_tables"],
        alternatives=d.get("alternatives", []),
    )


def _check_access(db, job, row):
    actor = resolve_job_actor(db, user_id=job.user_id, job_id=job.job_id, project_id=job.project_id)
    require_permission(actor, "ask:chat", project_id=job.project_id)
    check_scan_sources(db, row)
    if job.payload.get("retry") or row.channel in {"conversation", "coldstart"}:
        require_permission(actor, "distill:manage", project_id=job.project_id)
    return actor


def _draft(db, project, job, row, result, shared):
    if not project or project.status != "active":
        raise invalid()
    actor = _check_access(db, job, row)
    current = _resolve_frozen_project_context(db, project)
    frozen = row.details["frozen"]
    if any(
        current[key] != frozen[key] for key in ("base_c_commit", "a_snapshot_ref", "b_snapshot_ref")
    ):
        raise invalid()
    draft = result.proposal
    if not draft or draft.source != row.channel or not draft.evidence_items:
        raise invalid()
    if result.status != "RESOLVED" and not any(
        p.required and p.status != "RESOLVED" for p in draft.pending_items
    ):
        raise invalid()
    refs = list(dict.fromkeys([*draft.evidence_refs, *(r.item_id for r in shared)]))
    draft = draft.model_copy(update={"evidence_refs": refs})
    # Under Project, the public feedback binding also serializes chat-only workers.
    for candidate_row in (row, *shared):
        prior_pid = candidate_row.details.get("prior_proposal_id")
        if prior_pid:
            existing_prop = db.get(DistillationProposal, prior_pid)
            if (
                existing_prop
                and existing_prop.project_id == job.project_id
                and existing_prop.status in ("pending_review", "approved")
            ):
                return existing_prop.proposal_id
    target = row.details.get("target_entity_ref")
    candidates = (
        select(Feedback, DistillationProposal)
        .join(
            DistillationProposal,
            Feedback.details["proposal_id"].as_string() == DistillationProposal.proposal_id,
        )
        .where(
            Feedback.project_id == job.project_id,
            DistillationProposal.project_id == job.project_id,
            DistillationProposal.status.in_(["pending_review", "approved"]),
            Feedback.details["target_entity_ref"].as_string() == target,
        )
        .order_by(DistillationProposal.created_at)
    )
    if target:
        for prior, proposal in db.execute(candidates):
            if clustering.dimensions({}, prior.details) == clustering.dimensions({}, row.details):
                return proposal.proposal_id
    return _register_draft(db, project, actor, draft, job.job_id, _utc_now()).proposal_id


def execute_feedback(engine, settings, job):
    stale = JobExecutionOutcome(status="failed", error_code="STALE_FEEDBACK")
    key = job.payload["item_id"]
    with Session(engine) as db:
        initial = db.get(Feedback, key)
        if not initial or initial.project_id != job.project_id or initial.job_id != job.job_id:
            return stale
        db.expunge(initial)
    try:
        with Session(engine) as db:
            _check_access(db, job, initial)
        result = _investigate(engine, settings, job, initial)
    except (AppError, OSError, http.client.HTTPException):
        result = investigation.InvestigationResult("SOURCE_UNAVAILABLE")
    with Session(engine) as db, db.begin():
        preload_ok = True
        if (
            result.status == "RESOLVED"
            and result.proposal is not None
            and settings
            and not settings.distillation_require_manual_approval
        ):
            docs = {
                doc_id
                for doc_id, _ in _zone_a_anchors(
                    result.proposal.evidence_refs,
                    [item.model_dump() for item in result.proposal.evidence_items],
                    [conflict.model_dump() for conflict in result.proposal.conflicts],
                )
            }
            docs.update(anchor.doc_id for anchor in result.evidence if anchor.doc_id)
            docs.update(
                span.doc_id
                for binding in result.proposal.topic_bindings
                for span in binding.source_evidence_refs
                if span.doc_id
            )
            try:
                preload_evidence(db, job.project_id, docs)
            except AppError:
                preload_ok = False
        project = db.get(Project, job.project_id, with_for_update=True, populate_existing=True)
        shared = list(
            db.scalars(
                clustering.locked(
                    select(Feedback)
                    .where(Feedback.project_id == job.project_id, Feedback.job_id == job.job_id)
                    .order_by(Feedback.item_id)
                )
            )
        )
        row = next((r for r in shared if r.item_id == key), None)
        if (
            not row
            or row.project_id != job.project_id
            or row.job_id != job.job_id
            or row.status != "open"
        ):
            return stale
        details = dict(row.details)
        history = details.get("attempts", [])
        anchors = [a.model_dump() for a in result.evidence]
        details["attempts"] = [
            *history,
            dict(
                job=job.job_id,
                status=result.status,
                evidence=anchors,
                expert_hint=details["expert_hint"],
            ),
        ]
        refs = [a.target_ref or a.evidence_id for a in result.evidence]
        details.update(
            evidence_refs=sorted(set(details["evidence_refs"] + refs)),
            remaining=result.remaining,
            rounds=result.rounds,
            calls=result.calls,
            elapsed_ms=result.elapsed_ms,
            budget=result.budget,
        )
        row.status = result.status
        created_proposal_id = None
        if _comparable_details(initial.channel, initial.details) != _comparable_details(
            row.channel, row.details
        ):
            row.status = "UNRESOLVED"
            details["remaining"] = ["补证期间收到新反馈，请重新核对。"]
        elif result.proposal:
            try:
                with db.begin_nested():
                    created_proposal_id = _draft(db, project, job, row, result, shared)
                    details["proposal_id"] = created_proposal_id
            except (AppError, ValueError):
                row.status = "SOURCE_UNAVAILABLE"
                details["remaining"] = ["证据基准或候选校验未通过，请复核。"]
        row.details = details
        for sibling in shared:
            if sibling is row:
                continue
            sibling.status = row.status
            sibling.details = dict(
                sibling.details,
                proposal_id=created_proposal_id,
                remaining=details["remaining"],
                evidence_refs=details["evidence_refs"],
                attempts=details["attempts"],
            )
        db.flush()
        if (
            result.status == "RESOLVED"
            and created_proposal_id
            and preload_ok
            and row.channel != "correction"
            # shared includes the primary row, all reloaded under lock after investigation.
            and not any(requires_manual_review(s.channel, s.details) for s in shared)
        ):
            actor = resolve_job_actor(
                db, user_id=job.user_id, job_id=job.job_id, project_id=job.project_id
            )
            _maybe_auto_approve_in_session(
                db,
                project=project,
                actor=actor,
                proposal_id=created_proposal_id,
                request_id=job.job_id,
                settings=settings,
                ts=_utc_now(),
            )
        # The lease is last, after all proposal/revision locks. A lost lease rolls
        # back even the draft and approval savepoints released above.
        lease = db.get(BackgroundJob, job.job_id, with_for_update=True, populate_existing=True)
        if (
            not lease
            or lease.state != "running"
            or lease.project_id != job.project_id
            or lease.lease_token != job.lease_token
            or lease.attempt != job.attempt
            or not lease.lease_until
            or _as_utc(lease.lease_until) <= _utc_now()
        ):
            db.rollback()
            return stale
        db.expunge(lease)  # The conditional SQL update owns the final lease check.
        outcome = {"item_id": key, "status": row.status}
        if not complete_in_session(
            db, job.job_id, job.lease_token, job.attempt, outcome, _utc_now()
        ):
            db.rollback()
            return stale
        return JobExecutionOutcome(status="succeeded", result=outcome)
