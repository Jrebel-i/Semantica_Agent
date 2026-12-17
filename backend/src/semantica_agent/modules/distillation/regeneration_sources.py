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
    # require_current_evidence reads immutable payloads before taking the
    # project lock. A second check in this transaction can reuse that proof.
    key = (db.get_transaction(), pid, rev.revision_id, rev.evidence_sha256)
    if db.info.get("regeneration_documents") == key:
        return
    verify_review_evidence(rev)
    _require_fresh_zone_a_evidence(
        db,
        pid,
        rev,
        json.loads(rev.evidence_refs_json),
        json.loads(rev.evidence_items_json),
        json.loads(rev.conflicts_json),
    )
    db.info["regeneration_documents"] = key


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
    feedback = db.get(Feedback, refs[0])
    if (
        not feedback
        or feedback.project_id != pid
        or feedback.channel != proposal.source
        or feedback.details.get("proposal_id") != proposal.proposal_id
        or feedback.release_id != current_id(db, pid)
    ):
        raise stale()
    check_scan_sources(db, feedback)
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
