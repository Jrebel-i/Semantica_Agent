"""Investigate outside locks. Publish only a preview, under the original lease."""

import json

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import JobExecutionOutcome, complete_in_session

from .feedback import digest
from .feedback_worker import _investigate
from .regeneration import Regeneration, context, latest, stale
from .regeneration_sources import source
from .usecases import PatchDraftRequest, _validate_and_prepare_files


def _load(db, job, row):
    project, proposal, rev = context(db, job.project_id, row.proposal_id, job.user_id)
    if latest(db, proposal) is not row:
        raise stale()
    feedback, signature = source(db, project, proposal, rev)
    if signature != row.source_digest:
        raise stale()
    return project, feedback, rev


def _retain(previous, suggested, id_field):
    # Tool-generated IDs change across attempts. Preserve the human item when
    # the content matches rather than duplicating blockers on every adoption.
    retained = {}
    for item in [*previous, *(v.model_dump() for v in suggested)]:
        key = digest({k: v for k, v in item.items() if k != id_field})
        retained.setdefault(key, item)
    return list(retained.values())


def _draft(db, job, project, feedback, rev, result):
    draft = result.proposal
    if (
        not draft
        or draft.source != feedback.channel
        or draft.evidence_refs != [feedback.item_id]
        or not draft.evidence_items
        or (
            result.status != "RESOLVED"
            and not any(p.required and p.status != "RESOLVED" for p in draft.pending_items)
        )
    ):
        raise stale()
    actor = resolve_job_actor(db, user_id=job.user_id, job_id=job.job_id, project_id=job.project_id)
    prepared, _, manifest, _ = _validate_and_prepare_files(
        session=db, project=project, actor=actor, file_inputs=draft.files
    )
    unresolved = [
        p for p in json.loads(rev.pending_items_json) if p["required"] and p["status"] != "RESOLVED"
    ]
    conflicts = [
        c
        for c in json.loads(rev.conflicts_json)
        if c["status"] != "resolved" or not c.get("resolution_rationale", "").strip()
    ]
    return PatchDraftRequest(
        expected_revision=rev.revision,
        preview_manifest_sha256=manifest,
        title=draft.title,
        summary=draft.summary,
        summary_note="采纳重生成预览",
        files=[
            dict(file_path=f["file_path"], operation=f["operation"], yaml_content=f["yaml_content"])
            for f in prepared
        ],
        evidence_refs=draft.evidence_refs,
        evidence_items=draft.evidence_items,
        conflicts=_retain(conflicts, draft.conflicts, "conflict_id"),
        pending_items=_retain(unresolved, draft.pending_items, "item_id"),
    ).model_dump(mode="json")


def _leased(db, job):
    lease = db.get(BackgroundJob, job.job_id, populate_existing=True)
    return bool(
        lease
        and lease.state == "running"
        and lease.lease_token == job.lease_token
        and lease.attempt == job.attempt
        and lease.lease_until
        and _as_utc(lease.lease_until) > _utc_now()
    )


def _investigation(engine, settings, job, feedback):
    try:
        return _investigate(engine, settings, job, feedback)
    except (AppError, TimeoutError, OSError, ValueError, RuntimeError):
        return None


def run(engine, settings, job):
    factory = create_session_factory(engine)
    preview_id = job.payload["preview_id"]
    lost = JobExecutionOutcome(status="failed", error_code="REGENERATION_LEASE_LOST")
    with factory() as db:
        if not _leased(db, job):
            return lost
        row = db.scalar(
            select(Regeneration).where(
                Regeneration.preview_id == preview_id,
                Regeneration.job_id == job.job_id,
                Regeneration.project_id == job.project_id,
            )
        )
        if not row:
            return lost
        sequence = row.sequence
        try:
            _, feedback, _ = _load(db, job, row)
            db.expunge(feedback)
            feedback.details = dict(feedback.details, expert_hint=row.expert_hint)
        except AppError:
            feedback = None
    result = _investigation(engine, settings, job, feedback) if feedback else None
    with factory.begin() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        if not _leased(db, job):
            return lost
        row = db.get(Regeneration, sequence)
        try:
            project, feedback, rev = _load(db, job, row)
            db.get(BackgroundJob, job.job_id, with_for_update=True, populate_existing=True)
            if not _leased(db, job):
                return lost
            if not result or not result.proposal:
                raise stale()
            row.draft = _draft(db, job, project, feedback, rev, result)
            row.draft_digest = digest(row.source_digest, preview_id, row.draft)
        except (ValueError, AppError):
            db.get(BackgroundJob, job.job_id, with_for_update=True, populate_existing=True)
            if not _leased(db, job):
                return lost
            row.error_code = "REGENERATION_FAILED"
            return JobExecutionOutcome(status="failed", error_code=row.error_code)
        db.flush()
        outcome = {"preview_id": preview_id}
        if not complete_in_session(
            db, job.job_id, job.lease_token, job.attempt, outcome, _utc_now()
        ):
            db.rollback()
            return lost
        return JobExecutionOutcome(status="succeeded", result=outcome)
