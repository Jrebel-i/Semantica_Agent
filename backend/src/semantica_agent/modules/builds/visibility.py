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
    snapshot = db.info.get("impact_snapshot", {})
    key = "withdrawals", pid
    # A lower cutoff includes all events needed by a later cutoff. Refilter for each release.
    if key not in snapshot or earliest < snapshot[key][0]:
        rows = db.execute(
            select(event.doc_id, func.max(event.event_id))
            .where(event.project_id == pid, event.kind == "withdrawn", event.event_id > earliest)
            .group_by(event.doc_id)
        )
        snapshot[key] = earliest, list(rows)
    return {
        doc: last
        for doc, last in snapshot[key][1]
        if doc in docs and last > docs[doc].get("event_id", 0)
    }


def recall_enabled(view):
    return view.get("a_policy", {}).get("online_recall", True) is True


def effective_recall(db, view, release_id=None):
    """A pinned release can lose online recall, never regain it through replay."""
    from .models import CurrentRelease
    from .policy import baseline

    if not recall_enabled(view):
        return False
    pid = view["project_id"]
    current = db.scalar(select(CurrentRelease.release_id).where(CurrentRelease.project_id == pid))
    if not current:
        return False
    if current == release_id:
        return True
    return recall_enabled(baseline(db, pid, current))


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
    # A proposal has at most one approved revision. The files behind its anchors
    # are outside the database snapshot and must still be verified for each release.
    approved = db.info.get("impact_snapshot", {}).setdefault(("approvals", pid), {})
    owners = {r["proposal_id"] for r in records} - approved.keys()
    if owners:
        found = dict.fromkeys(owners)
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
            found[rev.proposal_id] = rev.revision, rev.evidence_sha256
        approved.update(found)
    failures = defaultdict(set)
    checked = {}
    for row in records:
        ref = row["entity_ref"]
        if type(row.get("revision")) is not int or approved[row["proposal_id"]] != (
            row["revision"],
            row["evidence_sha256"],
        ):
            failures[ref].add(("evidence_damaged", row["evidence_sha256"]))
        for doc, version in row["anchors"]:
            if doc in revoked:
                failures[ref].add(("source_withdrawn", str(revoked[doc])))
                continue
            if not online_recall or doc not in docs and not row["section_anchor"]:
                continue
            anchor = (doc, version)
            if anchor not in checked:
                try:
                    verified_payload(db, pid, doc, version, docs[doc]["snapshot_sha256"])
                    checked[anchor] = True
                except (KeyError, AppError):
                    checked[anchor] = False
            if not checked[anchor]:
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
