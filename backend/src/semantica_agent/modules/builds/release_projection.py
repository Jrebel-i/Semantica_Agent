"""Derive a mutable read view only after the original publication has been verified."""

from collections import defaultdict
from collections.abc import Iterable
from copy import deepcopy


def is_deprecated_quarantine(reasons: Iterable[str]) -> bool:
    return any(reason.startswith("已废弃") for reason in reasons)


def retained_quarantine(view: dict) -> dict[str, list[str]]:
    policies = {
        node["id"]: node.get("payload", {}).get("query_policy", node.get("query_policy"))
        for node in view.get("graph", ())
        if node["id"].startswith("table:")
    }
    retained = {}
    for ref, reasons in view.get("quarantine", {}).items():
        if is_deprecated_quarantine(reasons):
            retained[ref] = [reason for reason in reasons if reason.startswith("已废弃")]
        elif ref.startswith("table:"):
            # s17.5 omitted lineage-only tables entirely, leaving only the policy string.
            policy = policies.get(ref) or next(
                (r for r in reasons if r in {"lineage_only", "blocked"}), None
            )
            if policy and policy != "queryable":
                retained[ref] = [policy]
    return retained


def project_release(view: dict, *, db=None, project_id: str | None = None) -> dict:
    """Restore structural C availability without synthesizing sealed chunks or vectors."""
    result = deepcopy(view)
    for key in ("pending_disables", "recovery_proofs", "join_failures"):
        result.pop(key, None)
    quarantine = result["quarantine"] = retained_quarantine(result)
    graph = result.setdefault("graph", [])
    nodes = {node["id"]: node for node in graph}
    for node in graph:
        if node.get("kind") == "pending_metric":
            node["sql_eligible"] = False

    restored = set()
    for ref, evidence in result.get("evidence", {}).items():
        kind = ref.partition(":")[0]
        node = nodes.get(ref)
        if kind == "pending_metric" or (node and node.get("kind") == "pending_metric"):
            evidence["sql_eligible"] = False
            continue
        if ref in quarantine or kind == "table":
            continue
        evidence.update(status="valid", sql_eligible=True)
        if node is not None:
            node["sql_eligible"] = True
            continue
        payload = evidence.get("payload", {})
        nodes[ref] = dict(
            id=ref,
            zone="C",
            kind=kind,
            name=evidence.get("name") or payload.get("display_name") or payload.get("name") or ref,
            file_path=evidence.get("file_path"),
            sources=list(evidence.get("sources", ())),
            reverse_refs=[],
            sql_eligible=True,
            payload=deepcopy(payload),
        )
        restored.add(ref)

    if restored:
        graph.extend(nodes[ref] for ref in sorted(restored))
        for node in graph:
            extra = []
            payload = node.get("payload") or {}
            if node.get("kind") == "scenario":
                for group in payload.get("metric_groups", ()):
                    extra.extend(group.get("metrics", ()))
            elif node.get("kind") == "pending_metric":
                extra.extend(payload.get("depends_on_metrics", ()))
            if extra:
                existing = set(node.get("sources", ()))
                additions = [ref for ref in extra if ref in nodes and ref not in existing]
                if additions:
                    node["sources"] = sorted(existing.union(additions))
        links = defaultdict(set)
        for ref, node in nodes.items():
            for source in node.get("sources", ()):
                if source in nodes and (source in restored or ref in restored):
                    links[source].add(ref)
        for source, refs in links.items():
            node = nodes[source]
            node["reverse_refs"] = sorted(refs.union(node.get("reverse_refs", ())))
    return result
