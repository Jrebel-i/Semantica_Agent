"""Run inference outside locks. Publish only a reviewed-queue draft under a live lease."""

from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.snapshots import preload_evidence
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import JobExecutionOutcome, complete_in_session

from . import investigation
from .feedback import (
    Feedback,
    check_scan_sources,
    feedback_reasons,
    invalid,
    project_lock,
    redact_contacts,
)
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
        source_id=row.item_id,
        job_id=job.job_id,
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


def _draft(db, job, row, result):
    project = project_lock(db, job.project_id, job.user_id, "ask:chat")
    actor = resolve_job_actor(db, user_id=job.user_id, job_id=job.job_id, project_id=job.project_id)
    check_scan_sources(db, row)
    if job.payload.get("retry") or row.channel in {"conversation", "coldstart"}:
        require_permission(actor, "distill:manage", project_id=job.project_id)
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
            actor = resolve_job_actor(
                db, user_id=job.user_id, job_id=job.job_id, project_id=job.project_id
            )
            require_permission(actor, "ask:chat", project_id=job.project_id)
            check_scan_sources(db, initial)
            if job.payload.get("retry") or initial.channel in {"conversation", "coldstart"}:
                require_permission(actor, "distill:manage", project_id=job.project_id)
        result = _investigate(engine, settings, job, initial)
    except (AppError, TimeoutError, OSError):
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
        lease = db.get(BackgroundJob, job.job_id, with_for_update=True)
        if (
            lease.state != "running"
            or lease.lease_token != job.lease_token
            or _as_utc(lease.lease_until) <= _utc_now()
        ):
            return stale
        from semantica_agent.modules.projects.models import Project

        db.get(Project, job.project_id, with_for_update=True)
        row = db.get(Feedback, key, with_for_update=True)
        if row.job_id != job.job_id or row.status != "open":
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
        if initial.details != row.details:
            row.status = "UNRESOLVED"
            details["remaining"] = ["补证期间收到新反馈，请重新核对。"]
        elif result.proposal:
            try:
                with db.begin_nested():
                    created_proposal_id = _draft(db, job, row, result)
                    details["proposal_id"] = created_proposal_id
            except (AppError, ValueError):
                row.status = "SOURCE_UNAVAILABLE"
                details["remaining"] = ["证据基准或候选校验未通过，请复核。"]
        row.details = details
        db.flush()
        if result.status == "RESOLVED" and created_proposal_id and preload_ok:
            project = db.get(Project, job.project_id)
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
        db.expunge(lease)  # The conditional SQL update owns the final lease check.
        outcome = {"item_id": key, "status": row.status}
        if not complete_in_session(
            db, job.job_id, job.lease_token, job.attempt, outcome, _utc_now()
        ):
            db.rollback()
            return stale
        return JobExecutionOutcome(status="succeeded", result=outcome)
