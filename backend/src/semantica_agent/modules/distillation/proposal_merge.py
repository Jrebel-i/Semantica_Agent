"""Fold identical cross-source drafts into one new, human-reviewed revision."""

import json
from uuid import uuid4

from sqlalchemy import select

from semantica_agent.core.errors import AppError

from .evidence_ledger import Evidence, Run
from .evolution import clustering
from .evolution_models import EvolutionSignal
from .models import DistillationProposal as Proposal
from .models import DistillationRevision as Revision


def _normalized(value):
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        return {k.strip(): v.strip() for k, v in value.items()} or None
    return value


_DIMENSIONS = (
    ("scope", "applicable_scope"),
    ("domain_key", "business_domain"),
    ("effective_from", "effective_from"),
    ("effective_to", "effective_to"),
)


def _same_dimensions(dimensions, rule):
    return all(
        _normalized(dimensions[field]) == _normalized(rule.get(key))
        for field, key in _DIMENSIONS
    )


def _compatible_claims(db, project_id, refs, changes, migration_runs, other_source, anchors):
    from .feedback import PREFIXES, Feedback, Mention

    ids = {ref for ref in refs if ref.startswith(tuple(PREFIXES.values()))}
    if not ids and other_source != "manual":
        return False
    rules = [
        (link.get("target_ref"), link["rule"])
        for links in db.scalars(
            select(Evidence.rules).where(
                Evidence.run_id.in_([run.run_id for run in migration_runs]),
                Evidence.status == "MERGED",
            )
        )
        for link in links
    ]
    if other_source == "manual":
        # File content (including domain) already matches by manifest and changed keys.
        # Anchors can independently constrain scope and dates, but have no domain field.
        for anchor in anchors:
            dimensions = {
                key: value
                for field, key in _DIMENSIONS
                if (value := _normalized(anchor.get(field))) is not None
            }
            target = anchor.get("target_ref")
            if dimensions and not any(
                (not target or ref == target)
                and all(_normalized(rule.get(k)) == v for k, v in dimensions.items())
                for ref, rule in rules
            ):
                return False
        return not ids
    rows = db.execute(
        select(Feedback, Mention)
        .join(Mention)
        .where(Feedback.project_id == project_id, Feedback.item_id.in_(ids))
    ).all()
    if ids != {row.item_id for row, _ in rows}:
        return False
    targets = {c["ref"] for c in changes}
    for row, mention in rows:
        details = row.details
        target = details.get("target_entity_ref")
        if (
            row.channel != other_source
            or row.channel not in ("gaps", "correction")
            or details.get("alternatives")
            or (target and target not in targets)
            or any(details.get("frozen") != run.frozen for run in migration_runs)
        ):
            return False
        dimensions = clustering.dimensions(mention.fields, details)
        expected = mention.fields.get("expected_definition") or details.get("expected_definition")
        if not any(
            (target == ref if target else rule.get("target") in details.get("missing_concepts", []))
            and (not expected or expected in (rule.get("assertion"), rule.get("formula")))
            and _same_dimensions(dimensions, rule)
            for ref, rule in rules
        ):
            return False
    return True


def matching_migration(db, pid, source, request_id, ctx, manifest, impact, refs, evidence_items):
    """Caller owns the project lock. Never infer equivalence from a path or title."""
    from .usecases import _has_uncommitted_path_overlap, reviewed_files, verify_review_evidence

    candidates = db.execute(
        select(Proposal, Revision)
        .join(Revision, Revision.proposal_id == Proposal.proposal_id)
        .where(
            Proposal.project_id == pid,
            Proposal.status == "pending_review",
            Proposal.current_revision == 1,
            Proposal.linked_draft_id.is_(None),
            Proposal.source.in_(
                ("manual", "gaps", "correction") if source == "migration" else ("migration",)
            ),
            Revision.project_id == pid,
            Revision.revision == 1,
            Revision.manifest_sha256 == manifest,
        )
        .limit(2)
        .execution_options(populate_existing=True)
    ).all()
    if len(candidates) != 1:
        return None
    prior, rev = candidates[0]
    if any(getattr(rev, k) != value for k, value in ctx.items()):
        return None
    try:
        files, _ = reviewed_files(rev)
        if len(files) != 1 or _has_uncommitted_path_overlap(
            db,
            project_id=pid,
            exclude_proposal_id=prior.proposal_id,
            candidate_paths={files[0]["file_path"]},
        ):
            return None
        previous = verify_review_evidence(rev)
    except AppError:
        # Unverifiable peers must leave the incoming draft independent.
        return None
    if (
        not previous.get("changed_keys")
        or previous["changed_keys"] != impact["changed_keys"]
        or previous.get("evidence_parents") != impact.get("evidence_parents")
        or previous.get("review_dependencies") != impact.get("review_dependencies")
        or previous.get("evidence_only")
        or previous.get("review_only_blocker")
        or previous.get("topic_evidence")
        or rev.decision_rationale
        or json.loads(rev.conflicts_json)
        or json.loads(rev.ambiguous_candidates_json)
        or json.loads(rev.clarifications_json)
        or any(p["status"] != "RESOLVED" for p in json.loads(rev.pending_items_json))
    ):
        return None
    if source == "migration":
        live = db.get(Run, request_id)
        if not live or live.project_id != pid:
            return None
        runs = [live]
        if live.frozen.get("project_type") == "warehouse" and not live.proposal_id:
            from .synthesis_draft import eligible_runs

            runs = eligible_runs(db, pid, live.task_id)
            if live not in runs:
                return None
    else:
        runs = list(
            db.scalars(select(Run).filter_by(project_id=pid, proposal_id=prior.proposal_id))
        )
    if not runs or any(
        run.source != "migration"
        or run.phase != "merged"
        or run.blocker
        or run.previous_id
        or run.frozen != runs[0].frozen
        or run.user_id != runs[0].user_id
        for run in runs
    ):
        return None
    if not _compatible_claims(
        db,
        pid,
        refs + json.loads(rev.evidence_refs_json),
        impact["changed_keys"],
        runs,
        prior.source if source == "migration" else source,
        json.loads(rev.evidence_items_json) if source == "migration" else evidence_items,
    ):
        return None
    return prior, rev, runs


def merged_revision_sources(db, uid, prior, runs, sources, other_source, ts):
    """Bind migration runs to the revision without opening duplicate inbox cases."""
    from .feedback import digest

    frozen = clustering.revision_sources(db, prior, uid, verify=True)
    by_key = {(s["source_channel"], s["source_id"]): s for s in [*sources, *frozen]}
    if other_source in ("gaps", "correction") and not any(
        s.get("signal_id") and s["source_channel"] == other_source for s in by_key.values()
    ):
        raise AppError.conflict("INVALID_SOURCE", "合并修订缺少反馈来源")
    for run in runs:
        version = str(run.version)
        key = digest("migration", run.run_id, version)
        signal = db.scalar(
            select(EvolutionSignal).filter_by(project_id=prior.project_id, source_key=key)
        )
        if signal is None:
            signal = EvolutionSignal(
                project_id=prior.project_id,
                signal_id=uuid4().hex,
                channel="migration",
                source_ref=run.run_id,
                source_key=key,
                actor_user_id=run.user_id,
                evidence_role="BUSINESS_DEFINITION",
                payload_json=json.dumps(dict(source_version=version, consent_version=1)),
                created_at=ts,
            )
            db.add(signal)
        by_key["migration", run.run_id] = dict(
            source_channel="migration",
            source_id=run.run_id,
            source_version=version,
            signal_id=signal.signal_id,
            consent_version=1,
            evidence_role="BUSINESS_DEFINITION",
            required=True,
        )
    return list(by_key.values())


def distinct(rows):
    return list({json.dumps(row, sort_keys=True): row for row in rows}.values())
