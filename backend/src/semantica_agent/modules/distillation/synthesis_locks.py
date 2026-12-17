"""Read immutable evidence first, then serialize project, proposal, run and job in order."""

import json

from sqlalchemy import select

from semantica_agent.modules.documents.snapshots import preload_evidence
from semantica_agent.modules.projects.models import Project

from .evidence_ledger import Evidence, Run, invalid
from .models import DistillationProposal, DistillationRevision


def cited_documents(revision):
    from .usecases import _zone_a_anchors

    impact = json.loads(revision.impact_summary_json)
    anchors = _zone_a_anchors(
        json.loads(revision.evidence_refs_json),
        json.loads(revision.evidence_items_json),
        json.loads(revision.conflicts_json),
    )
    return (
        {doc for doc, _ in anchors}
        | set(impact.get("scenario_document_versions") or {})
        | {s["doc_id"] for t in impact.get("topic_evidence", []) for s in t["source_evidence_refs"]}
    )


def prepare(db, pid, proposal_ids, *, preview=False, documents=()):
    """Pin referenced payloads. Recheck versions and events under the project lock."""
    from .synthesis_preview import latest_preview
    from .usecases import _zone_a_anchors

    docs = set(documents)
    if proposal_ids:
        pairs = db.execute(
            select(DistillationProposal, DistillationRevision)
            .join(
                DistillationRevision,
                (DistillationRevision.proposal_id == DistillationProposal.proposal_id)
                & (DistillationRevision.revision == DistillationProposal.current_revision),
            )
            .where(
                DistillationProposal.project_id == pid,
                DistillationRevision.project_id == pid,
                DistillationProposal.proposal_id.in_(proposal_ids),
            )
        )
        for proposal, revision in pairs:
            docs.update(cited_documents(revision))
            if preview and (row := latest_preview(db, proposal)):
                anchors = _zone_a_anchors(
                    row.draft.get("evidence_refs", []),
                    row.draft.get("evidence_items", []),
                    json.loads(revision.conflicts_json),
                )
                docs.update(doc for doc, _ in anchors)
    preload_evidence(db, pid, docs)


def lock_scope(db, pid, proposal_ids, *, read=False):
    db.get(Project, pid, with_for_update={"read": read}, populate_existing=True)
    if proposal_ids:
        list(
            db.scalars(
                select(DistillationProposal)
                .where(
                    DistillationProposal.project_id == pid,
                    DistillationProposal.proposal_id.in_(proposal_ids),
                )
                .order_by(DistillationProposal.proposal_id)
                .with_for_update(read=read)
                .execution_options(populate_existing=True)
            )
        )


def lock_run(db, rid, *, pid=None, read=False, completing=False, preflight=True):
    stmt = select(Run).filter_by(run_id=rid)
    if pid is not None:
        stmt = stmt.filter_by(project_id=pid)
    prior = db.scalar(stmt)
    if not prior:
        return None
    pid, proposal_id = prior.project_id, prior.proposal_id
    ids = {proposal_id} if proposal_id else set()
    docs = set()
    if completing and not proposal_id and prior.frozen.get("project_type") == "warehouse":
        # Only topic creation needs original lines in the result transaction.
        locations = db.execute(
            select(Evidence.anchor, Evidence.mentions)
            .join(Run, Run.run_id == Evidence.run_id)
            .where(Run.project_id == pid, Run.task_id == prior.task_id, Evidence.required.is_(True))
        )
        has_topic = False
        for anchor, mentions in locations:
            docs.add(anchor["doc_id"])
            has_topic |= any(
                m.get("statement_type") == "process"
                or m.get("triage_category") == "SCENARIO_CONTEXT"
                for m in mentions
            )
        if not has_topic:
            docs.clear()
    if preflight:
        prepare(db, pid, ids, documents=docs)
    lock_scope(db, pid, ids, read=read)
    live = db.scalar(stmt.with_for_update(read=read).execution_options(populate_existing=True))
    if not live or live.project_id != pid or live.proposal_id != proposal_id:
        raise invalid()
    db.info["synthesis_locked"] = (db.get_transaction(), rid)
    return live
