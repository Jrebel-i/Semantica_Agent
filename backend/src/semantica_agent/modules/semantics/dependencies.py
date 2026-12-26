"""Logical Zone C dependencies shared by mapping previews and batch validation."""

from collections.abc import Iterable
from graphlib import TopologicalSorter

from sqlglot import exp, parse_one

from .extensions import DimensionPaths
from .mapping_types import MappingAsset
from .validator import logical_fields

_LAYER_KINDS = {
    "ontology": {"concept", "rule", "scenario", "pending_metric"},
    "mapping": {"mapping", "segment", "binding", "join"},
    "semantic": {"dataset", "field", "metric"},
}


def _reachable(items: dict[str, MappingAsset], roots: Iterable[str], links: str) -> set[str]:
    seen = set(roots) & items.keys()
    pending = list(seen)
    while pending:
        for ref in getattr(items[pending.pop()], links):
            if ref in items and ref not in seen:
                seen.add(ref)
                pending.append(ref)
    return seen


def downstream(items: dict[str, MappingAsset], roots: Iterable[str]) -> set[str]:
    """Walk reverse references once, including roots and tolerating relation cycles."""
    return _reachable(items, roots, "reverse_refs")


def impact_refs(items: dict[str, MappingAsset], entity_ref: str) -> list[str]:
    if entity_ref.startswith("template:"):
        kinds = _LAYER_KINDS.get(entity_ref.removeprefix("template:"), set())
        return sorted(downstream(items, (ref for ref, a in items.items() if a.kind in kinds)))
    return sorted(downstream(items, [entity_ref]) - {entity_ref})


def _sources(
    item: MappingAsset,
    mappings: dict[str, str],
    paths: DimensionPaths,
) -> Iterable[str]:
    data = item.payload
    ds = item.dataset
    if item.kind in {"dataset", "binding", "segment", "join"} and item.file_path in mappings:
        yield mappings[item.file_path]
    if item.kind == "scenario":
        yield from data.get("concept_refs", [])
        for group in data.get("metric_groups", []):
            yield from group["metrics"]
    elif item.kind == "pending_metric":
        yield from data.get("depends_on_metrics", [])
    elif item.kind == "rule":
        yield from data["concept_refs"]
    elif item.kind == "segment":
        yield f"dataset:{ds}"
        for field in logical_fields(data["filter_predicate"]):
            yield f"field:{ds}.{field}"
    elif item.kind == "concept":
        for relation in data.get("relations", []):
            yield relation["target"]
    elif item.kind == "dataset":
        # B1 checks grain keys for the whole dataset, unlike ordinary measure fields.
        for field in data["grain"]:
            yield f"field:{ds}.{field}"
    elif item.kind == "join":
        pairs = list(data["join_keys"])
        if "partition_alignment" in data:
            pairs.append(data["partition_alignment"])
        for side in ("from", "to"):
            yield f"dataset:{data[side]}"
            for pair in pairs:
                yield f"field:{data[side]}.{pair[side]}"
    elif item.kind == "binding":
        yield data["concept_ref"]
        yield f"dataset:{ds}"
        for field in [data["field"], *data.get("composite_keys", [])]:
            yield f"field:{ds}.{field}"
        for field in logical_fields(data.get("filter_predicate", "")):
            yield f"field:{ds}.{field}"
    elif item.kind == "field":
        yield f"dataset:{ds}"
    elif item.kind == "metric":
        yield from data.get("expression_dependencies", [])
        yield from data.get("depends_on_metrics", [])
        yield from data.get("unsupported_dimensions", [])
        for dimension in data.get("supported_dimensions", []):
            yield dimension
            role = data.get("dimension_roles", {}).get(dimension)
            choices = paths.choices(ds, dimension, role)
            if len(choices) == 1:
                yield from choices[0][1]
            elif ds:
                yield f"unresolved:{ds}.{dimension}"
        if ds:
            yield f"dataset:{ds}"
            expr = data["expression"]
            parts = [
                expr["sql"],
                *data.get("required_filters", []),
                *(v["sql"] for v in data.get("metric_variants", [])),
            ]
            for sql in parts:
                for column in parse_one(sql, read="doris").find_all(exp.Column):
                    yield f"field:{ds}.{column.name}"


def index_dependencies(items: dict[str, MappingAsset]) -> None:
    mappings = {a.file_path: a.ref for a in items.values() if a.kind == "mapping"}
    paths = DimensionPaths(
        (a.payload for a in items.values() if a.kind == "binding"),
        (a.payload for a in items.values() if a.kind == "join"),
    )
    for item in items.values():
        sources = set(_sources(item, mappings, paths))
        leaves = item.payload.get("expression_dependencies", [])
        datasets = {items[r].dataset for r in leaves if r in items}
        if len(datasets) > 1:
            # S09 permits direct joins from one fact, never an inferred transitive path.
            candidates = []
            for root in sorted(datasets):
                edges = [
                    (ref, target) for ref, target in paths.edges.get(root, []) if target in datasets
                ]
                if len(edges) == len(datasets) - 1 and {
                    target for _, target in edges
                } == datasets - {root}:
                    candidates.append([ref for ref, _ in edges])
            sources.update(candidates[0] if len(candidates) == 1 else ["unresolved:" + item.ref])
        sources.update(entry["ref"] for entry in item.payload.get("knowledge_refs", []))
        item.sources = sorted(sources)
        item.reverse_refs.clear()
    for ref in sorted(items):
        for source in items[ref].sources:
            if source in items:
                items[source].reverse_refs.append(ref)


def _propagate(item: MappingAsset, dependencies: list[MappingAsset]) -> None:
    for source in dependencies:
        if not source.sql_eligible:
            item.issues.append(f"{source.name} 不可用于生成 SQL")
            if item.status == "valid" or source.status in {"dangling", "incompatible"}:
                item.status = source.status if source.status != "valid" else "unverified"
    item.sql_eligible = bool(dependencies) and item.status == "valid"


def link_dependencies(items: dict[str, MappingAsset], *, include_impact: bool = True) -> None:
    """Apply physical results per dataset. Derived metrics only consume atomic metrics."""
    index_dependencies(items)
    if include_impact:
        for item in items.values():
            item.affected_metrics = []
        # A metric is downstream of precisely the assets reachable from its sources.
        # Walking once per metric avoids recomputing each asset's entire descendant set.
        for ref in sorted(k for k, a in items.items() if a.kind == "metric"):
            for source in _reachable(items, [ref], "sources") - {ref}:
                items[source].affected_metrics.append(ref)
    for item in items.values():
        if "deprecated" in item.payload:
            item.status = "deprecated"
            item.sql_eligible = False
            item.issues.append(item.payload["deprecated"]["reason"])
        if item.kind == "pending_metric":
            item.status = "pending_binding"
            item.sql_eligible = False
            item.issues.append(item.payload["pending_reason"])
        if item.status == "deprecated":
            continue
        if item.kind == "concept":
            bound = [
                items[r]
                for r in item.reverse_refs
                if items[r].kind == "binding" and "deprecated" not in items[r].payload
            ]
            if bound:
                _propagate(item, bound)
            else:
                item.status = "unbound"

        if item.kind == "segment":
            _propagate(
                item,
                [
                    items[ref]
                    for ref in item.sources
                    if ref.startswith(("dataset:", "field:")) and ref in items
                ],
            )
    metrics = [a for a in items.values() if a.kind == "metric" and "deprecated" not in a.payload]
    ordered = TopologicalSorter(
        {a.ref: [r for r in a.sources if r.startswith("metric:")] for a in metrics}
    )
    for key in ordered.static_order():
        if key not in items:
            continue
        item = items[key]
        # A concept may have several bindings. Only the selected path matters.
        dependencies = []
        for ref in item.sources:
            if ref not in items:
                item.status = "unbound"
                item.issues.append(f"缺少依赖 {ref}")
            elif items[ref].kind not in {"concept", "knowledge"}:
                dependencies.append(items[ref])
        _propagate(item, dependencies)
