"""S07 projection of the S11 ledger. Source coordinates stay inside the release."""

import json
from collections import defaultdict

from semantica_agent.modules.distillation.approved_evidence import (
    approvals,
    digest,
    ledger,
    successors,
)
from semantica_agent.modules.distillation.topic_evidence import Originals, SourceSpan
from semantica_agent.modules.distillation.usecases import _zone_a_anchors
from semantica_agent.modules.semantics.batch_validator import _own_payload


def document_versions(view, revision, anchors, allow_stale):
    """Classify reviewed document versions against the release snapshot."""
    current, stale = set(), set()
    for doc, version in anchors:
        if revision.a_snapshot_ref == "a_snap_empty" and not version.startswith("ver_"):
            continue
        meta = view["documents"].get(doc)
        if (
            not meta
            or meta["version_id"] != version
            or meta["event_id"] > int(revision.a_snapshot_ref.split("_")[2])
        ):
            if not allow_stale:
                raise ValueError("Stale approved evidence")
            stale.add(doc)
        else:
            current.add(doc)
    return current, stale


def index_mentions(view):
    mentions = defaultdict(list)
    for mention in view["mentions"]:
        mentions[mention["doc_id"]].append(mention)
    return mentions


def link_review_lines(view, mentions, item, links):
    doc = item["doc_id"]
    start, end = item.get("start_line"), item.get("end_line")
    if start is None and end is None:
        return
    if not start or not end or not 1 <= start <= end <= view["documents"][doc]["line_count"]:
        raise ValueError("Invalid review lines")
    for mention in mentions[doc]:
        if (
            mention["start_line"] <= end
            and mention["end_line"] >= start
            and (not item.get("scope") or item["scope"] == mention["applicable_scope"])
        ):
            links.add(mention["mention_id"])


def project_reviews(db, pid, files, assets, view, allow_stale):
    approved = approvals(db, pid)
    overlays = successors(db, pid, approved)
    view["evidence_approvals"] = approved
    records = {}
    originals = Originals(db, pid)
    mentions = index_mentions(view)
    links = defaultdict(set)
    sections = {
        (ref, s["section_anchor"]): s
        for ref, a in assets.items()
        if a.kind == "knowledge"
        for s in a.payload["sections"]
    }
    for path, file in sorted(files.items()):
        reviewed = ledger(db, pid, path, file.commit_sha, overlays)
        anchors = set()
        stale_docs = set()
        stale_targets = set()
        for key, (rev, sources, definition) in reviewed.items():
            ref, anchor = key
            asset = assets[ref]
            if asset.file_path != path or key in records:
                raise ValueError("Invalid review scope")
            if anchor:
                if not sources or not all(definition[k] == v for k, v in sections[key].items()):
                    raise ValueError("Missing paragraph evidence")
                for source in sources:
                    current, _ = originals.read(
                        SourceSpan(**{k: source[k] for k in SourceSpan.model_fields})
                    )
                    if current != source:
                        raise ValueError("Changed source")
                definition = definition["content_sha256"]
            elif definition != digest(_own_payload(asset)):
                raise ValueError("Definition mismatch")
            refs = [s for s in sources if isinstance(s, str)]
            items = [s for s in sources if isinstance(s, dict) and "side_a" not in s]
            conflicts = [s for s in sources if isinstance(s, dict) and "side_a" in s]
            pairs = _zone_a_anchors(refs, items, conflicts)
            anchors.update(pairs)
            record = dict(
                entity_ref=ref,
                section_anchor=anchor,
                proposal_id=rev.proposal_id,
                revision=rev.revision,
                definition_sha256=definition,
                source_evidence_sha256=digest(sources),
                evidence_sha256=rev.evidence_sha256,
                anchors=[list(pair) for pair in sorted(pairs)],
            )
            records[key] = record
            if not anchor:
                view.setdefault("asset_reviews", {})[ref] = record
            current_docs, stale = document_versions(view, rev, pairs, allow_stale and not anchor)
            if stale:
                stale_docs.update(stale)
                stale_targets.add(ref)
            if current_docs:
                links[ref].update(current_docs)
            for item in items:
                if item.get("doc_id") in links[ref]:
                    link_review_lines(view, mentions, item, links[ref])
        review = view["reviews"][path]
        review["anchors"] = [list(pair) for pair in sorted(anchors)]
        if stale_docs:
            review.update(stale_documents=sorted(stale_docs), stale_targets=sorted(stale_targets))
    expected = sections.keys() | {(ref, None) for ref, a in assets.items() if a.kind != "knowledge"}
    if records.keys() != expected:
        raise ValueError("Incomplete evidence ledger")
    view["evidence_coverage"] = {}
    for rev in overlays.values():
        changes = json.loads(rev.impact_summary_json)["evidence_changes"]
        if all(
            (owner := records.get((c["entity_ref"], c["section_anchor"])))
            and owner["proposal_id"] == rev.proposal_id
            and owner["revision"] == rev.revision
            and owner["definition_sha256"] == c["definition_sha256"]
            for c in changes
        ):
            view["evidence_coverage"][rev.proposal_id] = dict(
                revision=rev.revision,
                base_commit_sha=rev.base_c_commit,
                evidence_sha256=rev.evidence_sha256,
                manifest_sha256=rev.manifest_sha256,
            )
    view["evidence_manifest"] = [records[k] for k in sorted(records)]
    view["evidence_sha256"] = digest(
        [
            {k: v for k, v in record.items() if k != "anchors"}
            for record in view["evidence_manifest"]
        ]
    )
    return links
