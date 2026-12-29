"""Fold identical cross-source drafts into one new, human-reviewed revision."""

import json

from sqlalchemy import select

from .evidence_ledger import Evidence, Run
from .evolution import clustering
from .models import DistillationProposal as Proposal
from .models import DistillationRevision as Revision


def _compatible_claims(db, project_id, refs, changes, migration_runs, other_source):
    from .feedback import PREFIXES, Feedback, Mention

    ids = {ref for ref in refs if ref.startswith(tuple(PREFIXES.values()))}
    if not ids:
        return other_source == "manual"
    rows = db.execute(
        select(Feedback, Mention)
        .join(Mention)
        .where(Feedback.project_id == project_id, Feedback.item_id.in_(ids))
    ).all()
    if ids != {row.item_id for row, _ in rows}:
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
            and (not dimensions["scope"] or dimensions["scope"] == rule.get("applicable_scope"))
            and (
                not dimensions["domain_key"]
                or dimensions["domain_key"] == rule.get("business_domain")
            )
            and all(dimensions[key] == rule.get(key) for key in ("effective_from", "effective_to"))
            for ref, rule in rules
        ):
            return False
    return True


def matching_migration(db, pid, source, request_id, ctx, manifest, impact, refs):
    """Caller owns the project lock. Never infer equivalence from a path or title."""
    from .usecases import reviewed_files, verify_review_evidence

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
    reviewed_files(rev)
    previous = verify_review_evidence(rev)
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
    runs = list(
        db.scalars(
            select(Run).where(
                Run.project_id == pid,
                (
                    Run.run_id == request_id
                    if source == "migration"
                    else Run.proposal_id == prior.proposal_id
                ),
            )
        )
    )
    if not runs or any(
        run.source != "migration" or run.phase != "merged" or run.blocker or run.previous_id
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
    ):
        return None
    return prior, rev


def distinct(rows):
    return list({json.dumps(row, sort_keys=True): row for row in rows}.values())
