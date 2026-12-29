"""Reconstruct the real feedback link, including its frozen publication and evidence."""

import json

from sqlalchemy import func, select

from semantica_agent.modules.builds.delivery_identity import matches_snapshot
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.policy import verified_release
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


def verified_inputs(
    db, proposal, rev, user_id, *, require_current=True, sources=None, verify_zone_a=True
):
    """Validate each frozen row independently, including secondary channels."""
    from semantica_agent.core.errors import AppError

    from .evolution import clustering
    from .feedback import Mention

    pid = proposal.project_id
    if (rev.project_id, rev.proposal_id, rev.revision) != (
        pid,
        proposal.proposal_id,
        proposal.current_revision,
    ):
        raise stale()
    if sources is None:
        sources = clustering.revision_sources(db, rev, user_id, verify=True)
    tracked = db.scalar(
        select(clustering.Case.case_id).filter_by(
            project_id=pid, active_proposal_id=proposal.proposal_id
        )
    )
    if tracked and not any(s["signal_id"] for s in sources):
        raise AppError.conflict("REVISION_SOURCES_MISSING", "修订缺少治理来源")
    if not sources:
        return [], []
    anchors = {
        (s["source_channel"], s["source_id"]): s
        for s in clustering.replace_anchors([], [], json.loads(rev.evidence_items_json))
    }
    rows = {}
    cli_types = ("cli", "cli_clue", "cli_evolution_clue")
    for entry in sources:
        channel, key = entry["source_channel"], entry["source_id"]
        if not clustering.role_allowed(channel, entry["evidence_role"]):
            raise stale()
        if entry["signal_id"]:
            signal = db.get(clustering.Signal, entry["signal_id"], populate_existing=True)
            is_cli_signal = bool(
                signal
                and (signal.channel or "").lower() in cli_types
                and channel.lower() in (*cli_types, "evolution_signal", "signal")
                and key in (signal.source_ref, signal.signal_id)
            )
            if (
                not signal
                or (
                    not is_cli_signal
                    and (
                        signal.project_id,
                        signal.channel,
                        signal.source_ref,
                        signal.evidence_role,
                    )
                    != (pid, channel, key, entry["evidence_role"])
                )
                or signal.project_id != pid
                or signal.evidence_role != entry["evidence_role"]
            ):
                raise stale()
            payload = json.loads(signal.payload_json or "{}")
            if not is_cli_signal:
                if payload.get("consent_version") != entry["consent_version"]:
                    raise stale()
                if (
                    channel not in PREFIXES
                    and str(payload.get("source_version")) != entry["source_version"]
                ):
                    raise stale()
        if channel in PREFIXES:
            feedback = db.scalar(
                select(Feedback)
                .join(Mention)
                .where(
                    Feedback.project_id == pid,
                    Feedback.channel == channel,
                    func.coalesce(Mention.receipt_id, Mention.fingerprint) == key,
                )
            )
            if (
                not feedback
                or not entry["signal_id"]
                or feedback.details.get("proposal_id") != proposal.proposal_id
                or str(feedback.content_version) != entry["source_version"]
                or payload.get("item_id") != feedback.item_id
            ):
                raise AppError.conflict("FEEDBACK_CHANGED", "反馈来源或版本已变化")
            if feedback.item_id not in rows:
                check_scan_sources(db, feedback, require_current=require_current)
            rows[feedback.item_id] = feedback
        elif channel in ("zone_a", "zone_b", "zone_c", "manual", "sql_log"):
            anchor = anchors.get((channel, key))
            if (
                not anchor
                or anchor["source_version"] != entry["source_version"]
                or anchor["evidence_role"] != entry["evidence_role"]
                or entry["consent_version"] != 1
            ):
                raise stale()
        elif channel not in ("cli", "cli_clue", "cli_evolution_clue") and not entry["signal_id"]:
            raise stale()
    if (
        rows
        and proposal.source in PREFIXES
        and not any(row.channel == proposal.source for row in rows.values())
    ):
        raise stale()
    if verify_zone_a and any(s["source_channel"] == "zone_a" for s in sources):
        verify_documents(db, pid, rev)
    return sources, list(rows.values())


def matches_review_base(db, revision, frozen):
    if (
        revision.project_id != frozen["project_id"]
        or revision.base_c_commit != frozen["base_c_commit"]
    ):
        return False
    if frozen["b_snapshot_ref"] is None:
        return revision.b_snapshot_ref is None
    # A draft can predate the latest delivery. Verify its own receipt against the release.
    return matches_snapshot(
        db,
        revision.project_id,
        frozen["b_snapshot_ref"],
        revision.b_snapshot_ref,
        release_id=frozen["release_id"],
        require_latest=False,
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
            and (
                rev.a_snapshot_ref != frozen["a_snapshot_ref"]
                or not matches_review_base(db, rev, frozen)
            )
        )
    ):
        raise stale()
    try:
        sources, inputs = verified_inputs(
            db, proposal, rev, user_id, require_current=not (provenance_only or refreshed)
        )
    except Exception as exc:
        from semantica_agent.core.errors import AppError

        if isinstance(exc, AppError) and exc.code == "FEEDBACK_CHANGED":
            raise stale() from exc
        raise
    if sources and inputs:
        if not (provenance_only or refreshed) and any(
            row.details["frozen"] != frozen for row in inputs
        ):
            raise stale()
        if refreshed:
            verify_documents(db, pid, rev)
        if proposal.source != "b_zone_alignment":
            return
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
        or any(frozen[k] != current[k] for k in ("base_c_commit", "a_snapshot_ref"))
        or any(getattr(rev, k) != v for k, v in current.items() if k != "b_snapshot_ref")
        or not matches_snapshot(
            db,
            pid,
            frozen["b_snapshot_ref"],
            current["b_snapshot_ref"],
            release_id=frozen.get("release_id"),
        )
        or not matches_review_base(db, rev, frozen)
    ):
        raise stale()
    verify_documents(db, pid, rev)
    verified_release(db, pid, feedback.release_id)
    return feedback, digest(
        feedback.item_id,
        feedback.trigger_count,
        feedback.details,
        rev.manifest_sha256,
        rev.evidence_sha256,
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
    matches = [
        ref for ref in refs if isinstance(ref, str) and ref.startswith(PREFIXES[proposal.source])
    ]
    if not matches:
        raise stale()
    for ref in refs:
        if isinstance(ref, str) and ref.startswith(tuple(PREFIXES.values())):
            other = db.get(Feedback, ref, populate_existing=True)
            if (
                not other
                or other.project_id != pid
                or other.details.get("proposal_id") != proposal.proposal_id
            ):
                raise stale()
            check_scan_sources(db, other, require_current=False)
    feedback = db.get(Feedback, matches[0], populate_existing=True)
    if (
        not feedback
        or feedback.project_id != pid
        or feedback.channel != proposal.source
        or feedback.details.get("proposal_id") != proposal.proposal_id
    ):
        raise stale()
    check_scan_sources(db, feedback, require_current=False)
    return feedback
