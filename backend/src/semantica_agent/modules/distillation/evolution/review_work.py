"""Index unresolved domain work in place. Source owners still validate every decision."""

import json
from collections import defaultdict
from typing import Literal

from sqlalchemy import and_, or_, select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.iam.usecases import _as_utc
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.projects.models import Project

from ..evidence_ledger import Run as Migration
from ..feedback import Feedback, Mention
from ..models import DistillationProposal as Proposal
from ..models import DistillationRevision as Revision
from ..synthesis_review import migration_review_kind, pending_migration_review
from . import clustering as c

Stage = Literal["evidence", "conflict", "approval", "delivery", "waiting", "published"]
WorkKind = Literal["migration", "alignment", "feedback"]


def feedback_links(db, pid):
    """Only send the stable item ID. Feedback text is read from its authorized route."""
    links = defaultdict(list)
    labels = defaultdict(set)
    reporters = defaultdict(set)
    query = (
        select(
            c.Link.case_id,
            c.Signal.channel.label("source_channel"),
            c.Signal.actor_user_id,
            c.Signal.evidence_role,
            Feedback.item_id,
            Feedback.channel,
            Feedback.status,
            Feedback.details["source_kind"].as_string().label("kind"),
        )
        .select_from(c.Link)
        .join(c.Signal, (c.Signal.project_id == pid) & (c.Signal.signal_id == c.Link.signal_id))
        .join(c.Case, (c.Case.project_id == pid) & (c.Case.case_id == c.Link.case_id))
        .outerjoin(
            Mention,
            and_(
                c.Signal.channel.in_(("gaps", "correction")),
                or_(
                    Mention.receipt_id == c.Signal.source_ref,
                    and_(Mention.receipt_id.is_(None), Mention.fingerprint == c.Signal.source_ref),
                ),
            ),
        )
        .outerjoin(
            Feedback,
            (Feedback.item_id == Mention.item_id)
            & (Feedback.project_id == pid)
            & (Feedback.channel == c.Signal.channel),
        )
        .where(c.Link.project_id == pid, c.Case.state != "CLOSED")
        .distinct()
        .order_by(Feedback.item_id)
    )
    for record in db.execute(query):
        labels[record.case_id].add(record.source_channel)
        if record.actor_user_id and record.evidence_role == "USAGE_HINT":
            reporters[record.case_id].add(record.actor_user_id)
        if record.item_id:
            links[record.case_id].append(record)
    return labels, links, reporters


def link_feedback(row, links):
    if not links:
        return
    if any(item.kind == "mcp_supplement" for item in links):
        channels = set(row["source_channels"])
        if not any(item.channel == "gaps" and item.kind != "mcp_supplement" for item in links):
            channels.discard("gaps")
        row["source_channels"] = sorted(channels | {"mcp_supplement"})
    if row["proposal_id"] or row["status"] == "VERIFIED_RESOLVED":
        return
    active = [item for item in links if item.status != "closed"]
    if active:
        item = next((i for i in active if i.status == "pending_triage"), active[0])
        row.update(work_kind="feedback", work_id=item.item_id, feedback_channel=item.channel)
        if item.status == "pending_triage" and row["next_action"] != "wait_owner":
            row.update(requires_action=True, next_action="triage")
        elif item.status == "open" and row["next_action"] == "triage":
            row.update(requires_action=False, next_action="wait_system")


def build_states(db, pid, proposals):
    """Resolve event pointers and file-commit retries in batches, as in proposal detail."""
    from semantica_agent.modules.builds.delivery import merged_build_covers

    from ..usecases import _page_builds, _parse_event_outcome, _parse_json_dict

    inputs = {
        p.build_job_id: {"commit": p.committed_sha}
        for p in proposals
        if p.build_job_id and p.status == "approved"
    }
    if not inputs:
        return {}
    job = BackgroundJob
    events = db.execute(
        select(job.job_id, job.state, job.error_code, job.payload_json, job.result_json).where(
            job.project_id == pid, job.kind == "s07_build", job.job_id.in_(inputs)
        )
    )
    states, targets, payloads, outcomes = {}, {}, {}, {}
    for key, state, error_code, raw, result in events:
        outcome = _parse_event_outcome(result)
        if outcome is None:
            continue
        payload = _parse_json_dict(raw)
        states[key] = "revoked" if state == "failed" and error_code == "SOURCE_REVOKED" else state
        payloads[key], outcomes[key] = payload, outcome
        targets[key] = outcome.get("merged_into") or (
            outcome.get("attempt_job_id") if "base_commit_sha" in payload else key
        )
    builds, latest = _page_builds(db, pid, inputs, targets, payloads, outcomes)
    for key, target in targets.items():
        payload = payloads[key]
        evidence = "base_commit_sha" in payload
        build = builds.get(target)
        commit = inputs[key]["commit"]
        if evidence or outcomes[key].get("merged_into"):
            if not build or not merged_build_covers(
                db,
                pid,
                payload,
                commit or payload.get("base_commit_sha"),
                build.c_commit,
                build.manifest,
                build.kind,
                target_digest=build.published_digest,
                target_stage=build.stage,
            ):
                continue
        if not evidence:
            build = latest.get((build and build.c_commit) or commit)
        if build and build.kind == "s07_build":
            states[key] = build.state
    return states


def proposal_rows(db, pid):
    """Read metadata within the evolution scope established by _read_synced."""
    from ..usecases import _json_objects, _parse_json_dict, explicit_review_counts

    query = (
        select(
            Proposal.proposal_id,
            Proposal.source,
            Proposal.updated_at,
            Proposal.title,
            Proposal.status,
            Proposal.commit_status,
            Proposal.build_job_id,
            Proposal.committed_sha,
            Revision.impact_summary_json,
            Revision.pending_items_json,
            Revision.conflicts_json,
            Revision.ambiguous_candidates_json,
            Revision.clarifications_json,
        )
        .outerjoin(
            Revision,
            (Revision.project_id == pid)
            & (Revision.proposal_id == Proposal.proposal_id)
            & (Revision.revision == Proposal.current_revision),
        )
        .where(Proposal.project_id == pid, Proposal.status.in_(("pending_review", "approved")))
    )
    origins = defaultdict(set)
    sources = (
        select(c.Source.proposal_id, c.Source.source_type)
        .join(
            Revision,
            (Revision.project_id == pid) & (Revision.revision_id == c.Source.revision_id),
        )
        .join(
            Proposal,
            (Proposal.project_id == pid)
            & (Proposal.proposal_id == c.Source.proposal_id)
            & (Proposal.current_revision == Revision.revision),
        )
        .where(
            c.Source.project_id == pid,
            Revision.proposal_id == c.Source.proposal_id,
            Proposal.status.in_(("pending_review", "approved")),
            c.Source.source_type.not_in(("zone_a", "zone_b", "zone_c")),
        )
        .distinct()
    )
    for key, channel in db.execute(sources):
        origins[key].add(channel)
    stages = {}
    proposals = {}
    for item in db.execute(query):
        proposals[item.proposal_id] = item
        if item.proposal_id not in origins:
            merged = _parse_json_dict(item.impact_summary_json).get("merged_sources")
            if isinstance(merged, list):
                origins[item.proposal_id].update(
                    entry["source"]
                    for entry in merged
                    if isinstance(entry, dict) and isinstance(entry.get("source"), str)
                )
        if item.status != "pending_review" or not item.pending_items_json:
            continue
        pending = _json_objects(item.pending_items_json)
        conflicts, unresolved, ambiguous = explicit_review_counts(
            pending,
            _json_objects(item.conflicts_json),
            _json_objects(item.ambiguous_candidates_json),
            _parse_json_dict(item.clarifications_json),
        )
        if conflicts or any(p.get("status") == "CONFLICTED" for p in pending):
            stages[item.proposal_id] = "conflict"
        elif unresolved or ambiguous:
            stages[item.proposal_id] = "evidence"
    return proposals, stages, origins


def stage_for(row, stages):
    if row["status"] in ("PUBLISHED_UNVERIFIED", "VERIFIED_RESOLVED"):
        return "published"
    if row["status"] in ("APPROVED", "COMMITTED"):
        return "delivery"
    if not row["requires_action"]:
        return "waiting"
    if row["has_conflict"]:
        return "conflict"
    if row["proposal_id"]:
        return stages.get(row["proposal_id"], "approval")
    return "evidence"


def _unlinked(kind, key, channel, updated, stage, **extra):
    conflict = stage == "conflict"
    return dict(
        case_id=None,
        generation=None,
        proposal_id=None,
        work_key=f"{kind}:{key}",
        work_kind=kind,
        work_id=key,
        priority="P1" if conflict else "P2",
        next_action="resolve_conflict" if conflict else "triage",
        requires_action=True,
        source_channels=[channel],
        signal_count=1,
        unique_reporters=0,
        has_conflict=conflict,
        status="CONFLICTED" if conflict else "NEEDS_REVIEW",
        target_ref=None,
        title="",
        updated_at=_as_utc(updated),
        stage=stage,
        **extra,
    )


def _alignment_rows(db, pid, uid, ids):
    from ..alignment import Scan, Target, _check_inputs

    scans = db.execute(select(Scan.reconcile_side, Scan.inputs).where(Scan.project_id == pid))
    current = {}
    for side, inputs in scans:
        try:
            _check_inputs(db, db.get(Project, pid), inputs, uid)
        except AppError as exc:
            if exc.code != "ALIGNMENT_STALE":
                raise
            continue
        current[side] = inputs["scope_epoch"]
    if not current:
        return
    query = (
        select(
            Target.fingerprint,
            Target.reconcile_side,
            Target.target_ref,
            Target.scope_epoch,
            Target.diff_fingerprint,
            Target.state,
            Target.updated_at,
        )
        .where(
            Target.project_id == pid,
            Target.state.in_(("open", "in_review", "pending_publish")),
            Target.diff_fingerprint.is_not(None),
        )
        .order_by(Target.reconcile_side)
    )
    # A live impact and an identical HEAD repair have one owner, including across pages.
    seen = set()
    for target in db.execute(query):
        key = (target.target_ref, target.diff_fingerprint)
        if current.get(target.reconcile_side) != target.scope_epoch or key in seen:
            continue
        seen.add(key)
        if target.state != "open" or (ids is not None and target.fingerprint not in ids):
            continue
        yield (
            _unlinked(
                "alignment",
                target.fingerprint,
                "b_zone_alignment",
                target.updated_at,
                "evidence",
                alignment_side=target.reconcile_side,
            ),
            target.target_ref,
        )


def unlinked_rows(db, pid, uid, permissions, *, ids=None, settings=None):
    admin = "admin:platform" in permissions
    if not admin and "knowledge:assets" not in permissions:
        return
    if admin or "ask:chat" in permissions:
        from ..evidence_sources import reauthorize

        query = select(
            Migration.run_id,
            Migration.source,
            Migration.target,
            Migration.phase,
            Migration.blocker,
            Migration.blocker_kind,
            Migration.proposal_id,
            Migration.frozen,
            Migration.updated_at,
        ).where(Migration.project_id == pid, pending_migration_review())
        if ids is not None:
            query = query.where(Migration.run_id.in_(ids))
        checked: dict[str, bool] = {}
        for run in db.execute(query):
            kind = migration_review_kind(run)
            if not kind:
                continue
            frozen = run.frozen or {}
            if (
                settings is not None
                and frozen.get("project_id") == pid
                and frozen.get("release_id")
            ):
                cache_key = json.dumps(frozen, sort_keys=True)
                allowed = checked.get(cache_key)
                if allowed is None:
                    try:
                        reauthorize(
                            db, user_id=uid, frozen=frozen, settings=settings, metadata_only=True
                        )
                        allowed = True
                    except AppError:
                        allowed = False
                    checked[cache_key] = allowed
                if not allowed:
                    continue
            yield (
                _unlinked("migration", run.run_id, "migration", run.updated_at, kind),
                run.target,
            )
    yield from _alignment_rows(db, pid, uid, ids)
