"""Diff two pinned releases. Never infer deletion from a missing input."""

import json
from collections import defaultdict, deque

from sqlalchemy import select
from sqlalchemy.orm import Session

from semantica_agent.modules.documents.models import ZoneASnapshotEvent
from semantica_agent.modules.documents.snapshots import _snapshot_ref
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.validator import StrictYamlError

from .table_diff import classify, missing_column, tables

B_CAUSES = {"b1_missing_column", "b1_type_drift", "b2_lineage_changed", "b3_transform_changed"}
REVIEWED_B_CAUSES = (B_CAUSES - {"b1_missing_column"}) | {"unknown", "grain_proof"}
_RECHECK = "B 区待重验 · "


def reason_code(reason):
    """Decode the stable S05 reason in old and new persisted quarantine lists."""
    detail = reason.split(" · ", 2)[-1]
    if detail.startswith("缺列 "):
        return "b1_missing_column"
    if " 类型不兼容" in detail or " 整数拓宽" in detail:
        return "b1_type_drift"
    if detail.startswith("B2 血缘变化"):
        return "b2_lineage_changed"
    if detail.startswith("B3 加工变化"):
        return "b3_transform_changed"
    if detail.startswith("粒度变化"):
        return "grain_proof"
    return "unknown"


def _reviewed_repairs(session, previous, candidate):
    """A human review must name the exact outstanding cause, scope and B version."""
    from ..distillation.models import DistillationRevision
    from ..distillation.usecases import verify_review_evidence
    from .impacts import entries

    pid = candidate["project_id"]
    active = entries(session, previous)
    if not active:
        return {}
    approved = {}
    for path, review in candidate["reviews"].items():
        if review.get("b_snapshot") != candidate["b_version"] or review.get("commit") == previous[
            "reviews"
        ].get(path, {}).get("commit"):
            continue
        revision = session.scalar(
            select(DistillationRevision).filter_by(
                project_id=pid, proposal_id=review["proposal_id"], revision=review["revision"]
            )
        )
        if not revision or revision.evidence_sha256 != review["evidence_sha256"]:
            continue
        verify_review_evidence(revision)
        for anchor in json.loads(revision.evidence_items_json):
            item = active.get(anchor.get("evidence_id"))
            if not item or item["cause_code"] not in REVIEWED_B_CAUSES:
                continue
            ref = item["ref"]
            node = candidate["evidence"].get(ref, {})
            if (
                not item.get("confirmed_at")
                and not item.get("table_fqn")
                and node.get("sql_eligible") is True
                and node.get("file_path") == path
                and anchor.get("source_type") == "zone_b"
                and anchor.get("version_id") == candidate["b_version"]
                and anchor.get("scope") == item["cause_code"]
                and anchor.get("target_ref") == ref
                and (anchor.get("excerpt") or "").strip()
            ):
                approved[item["id"]] = revision.evidence_sha256
    unresolved = {
        (item["ref"], item["reason"])
        for key, item in active.items()
        if key not in approved and key not in previous.get("recovery_proofs", {})
    }
    return {
        key: dict(basis=basis, ref=active[key]["ref"], reason=active[key]["reason"])
        for key, basis in approved.items()
        if (active[key]["ref"], active[key]["reason"]) not in unresolved
    }


def _nodes(view):
    # Evidence includes invalid mappings omitted from both searchable projections.
    result = {node["id"]: node for node in view["graph"] if node["zone"] != "B"}
    result.update(view["evidence"])
    return result


def _walk(edges, roots, paths=None):
    """Keep every traversed edge as evidence while expanding cycles only once."""
    seen = set(roots)
    queue = deque(sorted(seen))
    while queue:
        ref = queue.popleft()
        for child in sorted(edges.get(ref, ())):
            if paths is not None:
                paths.add(f"{ref} → {child}")
            if child not in seen:
                seen.add(child)
                queue.append(child)
    return seen


def _check_documents(session, old, new):
    for view in (old, new):
        active = [
            (doc, data["version_id"], data["snapshot_sha256"])
            for doc, data in sorted(view["documents"].items())
        ]
        version = view["a_version"]
        cutoff = 0 if version == "a_snap_empty" else int(version.split("_")[2])
        if version != _snapshot_ref(view["project_id"], cutoff, active):
            raise ValueError("Incomplete document inputs")
    missing = old["documents"].keys() - new["documents"].keys()
    if missing:
        events = session.scalars(
            select(ZoneASnapshotEvent)
            .where(
                ZoneASnapshotEvent.project_id == new["project_id"],
                ZoneASnapshotEvent.doc_id.in_(missing),
                ZoneASnapshotEvent.event_id <= cutoff,
            )
            .order_by(ZoneASnapshotEvent.event_id)
        )
        latest = {e.doc_id: e for e in events}
        if missing != latest.keys() or any(
            e.kind != "withdrawn" or e.event_id <= old["documents"][doc]["event_id"]
            for doc, e in latest.items()
        ):
            raise ValueError("Missing withdrawal evidence")


def _document_impact(old, new, edges, nodes, affected, disabled):
    before, after = old["documents"], new["documents"]
    docs = {doc for doc in before.keys() | after.keys() if before.get(doc) != after.get(doc)}
    messages = []
    for doc in sorted(docs):
        action = "新增" if doc not in before else "撤回" if doc not in after else "改版"
        versions = [d[doc]["version_id"] for d in (before, after) if doc in d]
        messages.append(f"{action} {doc} · {' → '.join(versions)}")
    terms = defaultdict(list)
    names = defaultdict(set)
    for view in (old, new):
        for m in view["mentions"]:
            terms[m["normalized_term"].strip().casefold()].append(m)
        for row in view["graph"]:
            if row["kind"] in {"concept", "metric"}:
                for name in [
                    row["name"],
                    *row["payload"].get("ai_context", {}).get("synonyms", []),
                ]:
                    names[name.strip().casefold()].add(row["id"])
    roots = set(docs)
    for term, mentions in terms.items():
        if not term:
            raise ValueError("Invalid document term")
        # An empty field on either side matches every value. Index wildcard
        # lookups (None) separately from empty fields in changed mentions ("").
        changed = {
            (domain, scope)
            for m in mentions
            if m["doc_id"] in docs
            for domain in (m["business_domain"] or "", None)
            for scope in (m["applicable_scope"] or "", None)
        }
        if not changed:
            continue
        roots.update(names.get(term, ()))
        for item in mentions:
            domain = item["business_domain"] or None
            scope = item["applicable_scope"] or None
            if (
                (domain, scope) in changed
                or ("", scope) in changed
                or (domain, "") in changed
                or ("", "") in changed
            ):
                roots.add(item["mention_id"])
    related = _walk(edges, roots)
    affected.update(related)
    messages.extend(
        f"潜在冲突或关联 · {ref}"
        for ref in sorted(related)
        if ref.startswith(("concept:", "metric:"))
    )
    for review in new["reviews"].values():
        for target in review.get("stale_targets", []):
            messages.append(f"已审依据失效 · {target}")
            impacted = _walk(edges, [target])
            affected.update(impacted)
            # A new edition requires review, but the previous approved release remains valid.
            if new.get("ossie_revision") and set(review.get("stale_documents", [])) <= after.keys():
                continue
            for ref in impacted & nodes:
                disabled[ref].add(f"A 区已审依据失效 · {target}")
    return messages


def _compare(session, project, previous, candidate):
    if previous["scope_hash"] != candidate["scope_hash"]:
        raise ValueError("Incomparable scopes")
    for view in (previous, candidate):
        topic_only = (
            (bool(view.get("topics")) or view.get("c_commit") not in (None, "empty_tree"))
            and not view["evidence"]
            and all(n["zone"] == "A" or n["kind"] == "knowledge" for n in view["graph"])
        )
        if view["project_id"] != project.project_id or (
            bool(view["b_version"]) != (project.project_type == "warehouse")
            and not (topic_only and project.project_type == "warehouse" and not view["b_version"])
        ):
            raise ValueError("Incomparable projects")
    _check_documents(session, previous, candidate)
    before, after = map(_nodes, (previous, candidate))
    edges = defaultdict(set)
    fields = defaultdict(set)
    for nodes in (before, after):
        for ref, node in nodes.items():
            for source in node["sources"]:
                edges[source].add(ref)
            if ref.startswith("field:"):
                fields[node["table_ref"], node["column"]].add(ref)
    sql_refs = previous["evidence"].keys() | candidate["evidence"].keys()
    disabled = defaultdict(set)
    changed = {
        ref
        for ref in before.keys() | after.keys()
        if ref not in before
        or ref not in after
        or any(before[ref].get(k) != after[ref].get(k) for k in ("payload", "sources", "status"))
    }
    affected = _walk(edges, changed)
    messages = _document_impact(previous, candidate, edges, sql_refs, affected, disabled)
    old, new = ({}, {})
    if candidate["b_version"]:
        old, new = (tables(session, v) for v in (previous, candidate))
    unknown = set()
    physical_change = False
    downstream = defaultdict(set)
    for snapshot in (old, new):
        for name, table in snapshot.items():
            if not table.entry["lineage_collected"] or any(
                task["parse_status"] != "parsed" for task in table.lineage.get("tasks", [])
            ):
                unknown.add("table:" + name)
            for edge in table.lineage["edges"]:
                src, dest = edge["source_table_fqn"], edge["target_table_fqn"]
                if src and dest:
                    if src != dest:
                        edges["table:" + src].add("table:" + dest)
                        downstream[src].add("table:" + dest)
                else:
                    unknown.add("table:" + name)
    counts = dict(UNCHANGED=0, ADDED=0, MODIFIED=0, REMOVED=0)
    entries = []
    for name in sorted(old.keys() | new.keys()):
        entry, changes = classify(
            name,
            old.get(name),
            new.get(name),
            prior_grain=previous.get("grain_proofs", {}).get(name),
        )
        counts[entry["diff_type"]] += 1
        entries.append(entry)
        if not changes:
            continue
        key = "table:" + name
        affected.add(key)
        paths = set()
        for risk, reason, column, downstream_only in changes:
            if risk == "L1":
                continue
            physical_change = True
            roots = {key}
            if downstream_only:
                roots = downstream[name]
                paths.update(f"{key} → {ref}" for ref in roots)
            elif column:
                roots = fields[name, column] | downstream[name]
                paths.update(f"{name}.{column} → {ref}" for ref in roots)
            impact = _walk(edges, roots, paths)
            affected.update(impact)
            physical = impact & sql_refs
            if risk == "L2":
                if (
                    candidate["policy"]["dialect"] in {"Doris", "Presto"}
                    and not downstream[name]
                    and all(ref in after and after[ref]["sql_eligible"] for ref in physical)
                ):
                    entry["evidence"].append(f"checks/{column}/compatible")
                    continue
                entry["risk"] = "L3"
                reason += "，依赖证明不足"
                entry["reasons"].append(reason)
            if name not in new or new[name].entry["query_policy"] != "queryable":
                disabled[key].add(reason)
            for ref in physical:
                disabled[ref].add(f"{_RECHECK}{name} · {reason}")
        entry["paths"] = sorted(paths)
    # A subsequent no-op or unrelated commit cannot prove a prior ETL change safe.
    for ref, reasons in previous["quarantine"].items():
        if ref in candidate["evidence"]:
            pending = {r for r in reasons if r.startswith(_RECHECK)}
            if pending:
                for target in _walk(edges, [ref]) & sql_refs:
                    disabled[target].update(pending)
    # Keep the proof owner separate from downstream diagnostic text.
    proof_failures = {}
    for root, report in candidate.get("join_failures", {}).items():
        for ref in _walk(edges, [root]) & sql_refs:
            proof_failures.setdefault(ref, {})[root] = report
    for ref in sql_refs:
        if (
            ref in previous["evidence"]
            and previous["evidence"][ref]["sql_eligible"]
            and ref not in candidate["evidence"]
        ):
            disabled[ref].add("原语义引用已删除")
        elif ref in candidate["quarantine"] and (
            ref in disabled or previous["evidence"].get(ref, {}).get("sql_eligible")
        ):
            disabled[ref].update(candidate["quarantine"][ref])
    known = not (unknown and physical_change)
    if not known:
        # The unresolved source could have fed any executable project path.
        for ref in sql_refs:
            disabled[ref].add("B 区依赖范围未知")
    affected.update(disabled)
    repairs = (
        _reviewed_repairs(session, previous, candidate) if known and candidate["b_version"] else {}
    )
    return dict(
        reviewed_repairs=repairs,
        counts=counts,
        entries=entries,
        documents=messages,
        impact_known=known,
        proof_failures=proof_failures,
        affected=sorted(affected),
        disabled={ref: sorted(disabled[ref]) for ref in sorted(disabled)},
    )


def compare(session: Session, project: Project, previous: dict, candidate: dict) -> dict:
    try:
        return _compare(session, project, previous, candidate)
    except (OSError, StrictYamlError, AttributeError, KeyError, IndexError, TypeError) as exc:
        raise ValueError("Incomplete comparison input") from exc


def repaired_reasons(previous: dict, candidate: dict, delta: dict) -> dict[str, set[str]]:
    """Permit a candidate remap without unblocking the old release before publication.

    A mapping edit elsewhere in the same file proves nothing for a damaged path.
    Each incoming reason must be covered by a changed physical field with a fresh
    review and all its required checks must pass in the candidate.
    """
    if not delta["impact_known"] or not candidate["b_version"]:
        return {}
    reviewed = {
        path
        for path, review in candidate["reviews"].items()
        if review["b_snapshot"] == candidate["b_version"]
        and review.get("commit") != previous["reviews"].get(path, {}).get("commit")
    }
    proofs = defaultdict(set)
    for node in candidate["graph"]:
        if node["kind"] != "field" or node["file_path"] not in reviewed:
            continue
        ref = node["id"]
        old = previous["evidence"].get(ref)
        new = candidate["evidence"][ref]
        if (
            not old
            or not new["sql_eligible"]
            or old["table_ref"] != new["table_ref"]
            or old["column"] == new["column"]
        ):
            continue
        reason = f"{_RECHECK}{old['table_ref']} · {missing_column(old['column'])}"
        if reason in delta["disabled"].get(ref, []):
            proofs[reason].add(ref)
    # Multiple logical fields may have shared the missing column. A valid path
    # must no longer depend on any unresolved instance of that physical field.
    edges = defaultdict(set)
    for ref, item in candidate["evidence"].items():
        for source in item["sources"]:
            edges[source].add(ref)
    covered = defaultdict(set)
    for repair in delta.get("reviewed_repairs", {}).values():
        covered[repair["ref"]].add(repair["reason"])
    for reason, roots in proofs.items():
        for ref in _walk(edges, roots):
            covered[ref].add(reason)
    return covered


def repaired(previous: dict, candidate: dict, delta: dict) -> set[str]:
    covered = repaired_reasons(previous, candidate, delta)
    return {
        ref
        for ref, reasons in delta["disabled"].items()
        if ref in covered
        and candidate["evidence"][ref]["sql_eligible"]
        and set(reasons) <= covered[ref]
    }
