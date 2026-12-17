"""Live source fences for immutable releases, including historical citations."""

from collections import defaultdict

from sqlalchemy import func, select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.models import ZoneASnapshotEvent


def withdrawals(db, pid, docs):
    if not docs:
        return {}
    event = ZoneASnapshotEvent
    earliest = min(meta.get("event_id", 0) for meta in docs.values())
    rows = db.execute(
        select(event.doc_id, func.max(event.event_id))
        .where(event.project_id == pid, event.kind == "withdrawn", event.event_id > earliest)
        .group_by(event.doc_id)
    )
    return {doc: last for doc, last in rows if doc in docs and last > docs[doc].get("event_id", 0)}


def effective_recall(db, view, release_id=None):
    """A pinned release can lose online recall, never regain it through replay."""
    from .models import CurrentRelease
    from .policy import baseline

    if view.get("a_policy", {}).get("online_recall", True) is not True:
        return False
    pid = view["project_id"]
    current = db.scalar(select(CurrentRelease.release_id).where(CurrentRelease.project_id == pid))
    if not current:
        return False
    if current == release_id:
        return True
    return baseline(db, pid, current).get("a_policy", {}).get("online_recall", True) is True


def source_failures(db, view, *, online_recall):
    """Verify pinned approvals, never substitute a more recent draft or document."""
    from ..distillation.models import DistillationDecision as D
    from ..distillation.models import DistillationProposal as P
    from ..distillation.models import DistillationRevision as R
    from ..distillation.usecases import verify_review_evidence
    from ..documents.snapshots import verified_payload

    pid = view["project_id"]
    docs = view["documents"]
    records = view.get("evidence_manifest", [])
    if not records:
        return {}
    revoked = withdrawals(db, pid, docs)
    owners = {r["proposal_id"] for r in records}
    valid = set()
    if owners:
        for rev in db.scalars(
            select(R)
            .join(
                D,
                (D.project_id == R.project_id)
                & (D.proposal_id == R.proposal_id)
                & (D.revision == R.revision),
            )
            .join(P, (P.project_id == R.project_id) & (P.proposal_id == R.proposal_id))
            .where(
                P.status == "approved",
                P.approved_revision == R.revision,
                P.approved_by_user_id == D.reviewer_user_id,
                R.project_id == pid,
                R.proposal_id.in_(owners),
                D.action == "approve",
                D.evidence_sha256 == R.evidence_sha256,
                D.manifest_sha256 == R.manifest_sha256,
            )
        ):
            try:
                verify_review_evidence(rev)
            except AppError:
                continue
            valid.add((rev.proposal_id, rev.revision, rev.evidence_sha256))
    failures = defaultdict(set)
    checked = {}
    for row in records:
        ref = row["entity_ref"]
        if (row["proposal_id"], row["revision"], row["evidence_sha256"]) not in valid:
            failures[ref].add(("evidence_damaged", row["evidence_sha256"]))
        for doc, version in row["anchors"]:
            if doc in revoked:
                failures[ref].add(("source_withdrawn", str(revoked[doc])))
                continue
            if not online_recall or doc not in docs and not row["section_anchor"]:
                continue
            if doc not in checked:
                try:
                    verified_payload(db, pid, doc, version, docs[doc]["snapshot_sha256"])
                    checked[doc] = True
                except (KeyError, AppError):
                    checked[doc] = False
            if not checked[doc]:
                failures[ref].add(("evidence_damaged", row["source_evidence_sha256"]))
    return failures


def clean_links(obj, hidden):
    if isinstance(obj, dict):
        if "knowledge_refs" in obj:
            obj["knowledge_refs"] = [r for r in obj["knowledge_refs"] if r["ref"] not in hidden]
        for child in obj.values():
            clean_links(child, hidden)
    elif isinstance(obj, list):
        for child in obj:
            clean_links(child, hidden)


def hide_topics(view, hidden):
    """Erase reverse links and embedded references as well as the topic itself."""
    import json

    hidden = set(hidden) & view.get("topics", {}).keys()
    if not hidden:
        return
    for ref in hidden:
        view["topics"].pop(ref)
    view["evidence_manifest"] = [
        r for r in view["evidence_manifest"] if r["entity_ref"] not in hidden
    ]

    for node in [*view["graph"], *view["evidence"].values()]:
        clean_links(node.get("payload"), hidden)
    from .public_assets import definition
    from .sources import _CHUNK_SIZE

    nodes = {n["id"]: n for n in view["graph"] if n["zone"] == "C"}
    texts = {
        n["id"]: json.dumps(definition(n, nodes), ensure_ascii=False, sort_keys=True)
        for n in view["graph"]
        if n["zone"] == "C" and n["id"] not in view["topics"]
    }
    for chunk in view["chunks"]:
        if chunk["source"] in texts:
            start = int(chunk["id"].rsplit(":", 1)[1])
            chunk["text"] = texts[chunk["source"]][start : start + _CHUNK_SIZE]
