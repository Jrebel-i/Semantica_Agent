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
    snapshot = db.info.get("source_snapshot", {})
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
    policy = view.get("a_policy", {})
    return policy.get("mode") != "frozen" and policy.get("online_recall", True) is True


def effective_recall(db, view, release_id=None):
    """A pinned release can lose online recall, never regain it through replay."""
    return online_policy(db, view, release_id)[0]


def online_policy(db, view, release_id=None):
    """Return document recall and the stricter post-migration online boundary."""
    from .models import CurrentRelease
    from .policy import baseline

    pid = view["project_id"]
    current = db.scalar(select(CurrentRelease.release_id).where(CurrentRelease.project_id == pid))
    if not current:
        return False, True
    active = view if current == release_id else baseline(db, pid, current)
    frozen = any(v.get("a_policy", {}).get("mode") == "frozen" for v in (view, active))
    return recall_enabled(view) and recall_enabled(active), frozen


def withdrawn_anchor_docs(db, pid, view):
    """Find withdrawn doc_ids referenced by pinned anchors even when absent from documents."""
    anchor_docs = {
        doc for row in view.get("evidence_manifest", ()) for doc, _ in row.get("anchors", ())
    }
    missing = anchor_docs - view.get("documents", {}).keys()
    if not missing:
        return set()
    event = ZoneASnapshotEvent
    rows = db.scalars(
        select(event.doc_id)
        .where(event.project_id == pid, event.kind == "withdrawn", event.doc_id.in_(missing))
        .distinct()
    )
    return set(rows)


def withdrawn_refs(view, withdrawn):
    """Resolve pinned anchors without opening the evidence snapshots."""
    return {
        row["entity_ref"]
        for row in view.get("evidence_manifest", ())
        if any(doc in withdrawn for doc, _ in row.get("anchors", ()))
    }


def visible_commit_topics(db, pid, sha, assets):
    """A commit alone attests only topics visible in every publication of that commit."""
    from .models import Build, CurrentRelease
    from .policy import baseline, verified_manifest
    from .release_projection import project_release
    from .views import live_source_restrictions

    current = db.get(CurrentRelease, pid)
    live = None if current else False
    selected = None
    blocked = {}
    topics = {ref for ref, asset in assets.items() if asset.kind == "knowledge"}
    visible = None
    releases = (
        select(Build.release_id, Build.manifest, Build.published_digest)
        .filter_by(project_id=pid, c_commit=sha, stage="published")
        .execution_options(yield_per=16)
    )
    for row in db.execute(releases):
        view = verified_manifest(row)
        pinned = recall_enabled(view)
        is_current = bool(current and row.release_id == current.release_id)
        if pinned and live is None:
            live = is_current or recall_enabled(baseline(db, pid, current.release_id))
        _, restrictions = live_source_restrictions(
            db, pid, view, online_recall=pinned and bool(live), permission="knowledge:assets"
        )
        if visible is None:
            visible = topics.copy()
        visible.intersection_update(view.get("topics", {}))
        visible.difference_update(restrictions)
        if is_current:
            selected, blocked = project_release(view), restrictions
    hidden = topics - (visible or set())
    if selected is not None:
        hide_topics(selected, hidden)
    return selected, blocked, hidden


def source_failures(db, view, *, online_recall):
    """Report withdrawals and transient verification failures for this read only."""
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
    approved = db.info.get("source_snapshot", {}).setdefault(("approvals", pid), {})
    owners = {r["proposal_id"] for r in records if r.get("proposal_id")} - approved.keys()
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
        prop_id = row.get("proposal_id")
        if type(row.get("revision")) is not int or approved.get(prop_id) != (
            row.get("revision"),
            row.get("evidence_sha256"),
        ):
            failures[ref].add(("evidence_damaged", row.get("evidence_sha256") or "missing"))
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
                except (KeyError, AppError, OSError):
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
        r for r in view.get("evidence_manifest", ()) if r["entity_ref"] not in hidden
    ]

    view["graph"] = [node for node in view["graph"] if node["id"] not in hidden]
    view["chunks"] = [chunk for chunk in view.get("chunks", ()) if chunk["source"] not in hidden]
    for node in [*view["graph"], *view.get("evidence", {}).values()]:
        for key in ("sources", "reverse_refs"):
            if key in node:
                node[key] = [ref for ref in node[key] if ref not in hidden]
        clean_links(node.get("payload"), hidden)
    from .public_assets import definition
    from .sources import _CHUNK_SIZE

    nodes = {n["id"]: n for n in view["graph"] if n["zone"] == "C"}
    # Restored graph nodes may have no published chunk. Only re-render indexed sources.
    sources = {chunk["source"] for chunk in view["chunks"]}
    texts = {
        ref: json.dumps(definition(nodes[ref], nodes), ensure_ascii=False, sort_keys=True)
        for ref in (sources & nodes.keys()) - view["topics"].keys()
    }
    for chunk in view["chunks"]:
        if chunk["source"] in texts:
            start = int(chunk["id"].rsplit(":", 1)[1])
            chunk["text"] = texts[chunk["source"]][start : start + _CHUNK_SIZE]
