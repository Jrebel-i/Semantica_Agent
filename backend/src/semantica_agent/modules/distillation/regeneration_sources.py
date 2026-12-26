"""Reconstruct the real feedback link, including its frozen publication and evidence."""

import json

from sqlalchemy import select

from semantica_agent.modules.builds.impacts import active_blocks
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.policy import baseline
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.semantics.models import ZoneCFile

from .feedback import PREFIXES, Feedback, check_scan_sources, digest
from .models import DistillationRevision
from .regeneration import stale
from .usecases import (
    _require_fresh_zone_a_evidence,
    _resolve_frozen_project_context,
    reviewed_files,
    verify_review_evidence,
)


def verify_documents(db, pid, rev):
    # Recheck live metadata even when an earlier unlocked pass verified the same bytes.
    verify_review_evidence(rev)
    _require_fresh_zone_a_evidence(
        db,
        pid,
        rev,
        json.loads(rev.evidence_refs_json),
        json.loads(rev.evidence_items_json),
        json.loads(rev.conflicts_json),
    )


def verify_link(db, proposal, frozen, user_id, *, provenance_only=False, refreshed=False):
    """Only the original feedback or scan can authorize a linked synthesis."""
    from semantica_agent.modules.iam.usecases import resolve_job_actor
    from semantica_agent.modules.projects.models import Project

    from .alignment import Target, check_alignment

    pid = proposal.project_id
    project = db.get(Project, pid)
    rev = db.scalar(
        select(DistillationRevision).filter_by(
            project_id=pid, proposal_id=proposal.proposal_id, revision=proposal.current_revision
        )
    )
    if (
        not rev
        or proposal.status != "pending_review"
        or (
            not provenance_only
            and any(
                getattr(rev, k) != frozen[k]
                for k in ("a_snapshot_ref", "b_snapshot_ref", "base_c_commit")
            )
        )
    ):
        raise stale()
    if proposal.source == "b_zone_alignment":
        if not db.scalar(
            select(Target).filter_by(project_id=pid, proposal_id=proposal.proposal_id)
        ):
            raise stale()
        if provenance_only:
            return
        actor = resolve_job_actor(db, user_id=user_id, job_id="synthesis_evidence", project_id=pid)
        check_alignment(db, project, proposal.proposal_id, actor)
    elif provenance_only or refreshed:
        feedback_origin(db, proposal)
        if refreshed:
            verify_documents(db, pid, rev)
    else:
        feedback, _ = source(db, project, proposal, rev)
        if feedback.details["frozen"] != frozen:
            raise stale()


def source(db, project, proposal, rev):
    pid = project.project_id
    if (
        proposal.project_id != pid
        or rev.project_id != pid
        or rev.proposal_id != proposal.proposal_id
        or rev.revision != proposal.current_revision
        or proposal.status != "pending_review"
        or proposal.source not in PREFIXES
    ):
        raise stale()
    verify_review_evidence(rev)
    _, bases = reviewed_files(rev)
    paths = dict(
        db.execute(
            select(ZoneCFile.file_path, ZoneCFile.commit_sha).where(
                ZoneCFile.project_id == pid, ZoneCFile.file_path.in_(bases)
            )
        ).all()
    )
    if any(paths.get(path) != sha for path, sha in bases.items()):
        raise stale()
    feedback = feedback_origin(db, proposal)
    if feedback.release_id != current_id(db, pid):
        raise stale()
    frozen = feedback.details["frozen"]
    current = _resolve_frozen_project_context(db, project)
    build = db.scalar(
        select(Build).where(Build.project_id == pid, Build.release_id == feedback.release_id)
    )
    if (
        not build
        or build.published_digest != frozen["manifest_digest"]
        or build.storage_backend != frozen["backend"]
        or frozen["project_id"] != pid
        or frozen["project_type"] != project.project_type
        or frozen["release_id"] != feedback.release_id
        or any(
            frozen[k] != current[k] for k in ("base_c_commit", "a_snapshot_ref", "b_snapshot_ref")
        )
        or any(getattr(rev, k) != v for k, v in current.items())
    ):
        raise stale()
    verify_documents(db, pid, rev)
    disabled = sorted(active_blocks(db, baseline(db, pid, feedback.release_id)).items())
    return feedback, digest(
        feedback.item_id,
        feedback.trigger_count,
        feedback.details,
        rev.manifest_sha256,
        rev.evidence_sha256,
        disabled,
    )


def feedback_origin(db, proposal):
    pid = proposal.project_id
    if proposal.source not in PREFIXES:
        raise stale()
    initial = db.scalar(
        select(DistillationRevision).where(
            DistillationRevision.project_id == pid,
            DistillationRevision.proposal_id == proposal.proposal_id,
            DistillationRevision.revision == 1,
        )
    )
    if not initial:
        raise stale()
    verify_review_evidence(initial)
    refs = json.loads(initial.evidence_refs_json)
    if len(refs) != 1 or not refs[0].startswith(PREFIXES[proposal.source]):
        raise stale()
    feedback = db.get(Feedback, refs[0], populate_existing=True)
    if (
        not feedback
        or feedback.project_id != pid
        or feedback.channel != proposal.source
        or feedback.details.get("proposal_id") != proposal.proposal_id
    ):
        raise stale()
    check_scan_sources(db, feedback, require_current=False)
    return feedback
