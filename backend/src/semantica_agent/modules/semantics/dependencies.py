"""Logical Zone C dependencies shared by mapping previews and batch validation."""

from collections.abc import Iterable

from .mapping_types import MappingAsset
from .validator import logical_fields

_LAYER_KINDS = {
    "ontology": {"concept", "rule"},
    "mapping": {"mapping", "segment", "dataset", "field", "binding", "join"},
    "semantic": {"metric"},
}


def downstream(items: dict[str, MappingAsset], roots: Iterable[str]) -> set[str]:
    """Walk reverse references once, including roots and tolerating relation cycles."""
    seen = set(roots) & items.keys()
    pending = list(seen)
    while pending:
        for ref in items[pending.pop()].reverse_refs:
            if ref not in seen:
                seen.add(ref)
                pending.append(ref)
    return seen


def impact_refs(items: dict[str, MappingAsset], entity_ref: str) -> list[str]:
    if entity_ref.startswith("template:"):
        kinds = _LAYER_KINDS.get(entity_ref.removeprefix("template:"), set())
        return sorted(downstream(items, (ref for ref, a in items.items() if a.kind in kinds)))
    return sorted(downstream(items, [entity_ref]) - {entity_ref})


def _sources(
    item: MappingAsset,
    mappings: dict[str, str],
    bindings: dict[tuple[str | None, str], dict[str, str]],
) -> Iterable[str]:
    data = item.payload
    ds = item.dataset
    if item.kind in {"dataset", "binding", "segment", "join"} and item.file_path in mappings:
        yield mappings[item.file_path]
    if item.kind == "scenario":
        yield from data.get("concept_refs", [])
        for group in data.get("metric_groups", []):
            yield from group["metrics"]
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
        yield from data.get("depends_on_metrics", [])
        yield from data.get("unsupported_dimensions", [])
        for dimension in data.get("supported_dimensions", []):
            yield dimension
            options = bindings.get((ds, dimension), {})
            role = data.get("dimension_roles", {}).get(dimension)
            if not role and len(options) == 1:
                role = next(iter(options))
            if role in options:
                yield options[role]
            elif ds and (role or options):
                yield f"unresolved:{ds}.{dimension}"
        if ds:
            yield f"dataset:{ds}"
            expr = data["expression"]
            parts = [
                expr["sql"],
                *data.get("required_filters", []),
                *(v["sql"] for v in data.get("metric_variants", [])),
                *(d["expression"] for d in expr.get("nonportable_dialects", [])),
            ]
            for sql in parts:
                for field in logical_fields(sql):
                    yield f"field:{ds}.{field}"


def index_dependencies(items: dict[str, MappingAsset]) -> None:
    mappings = {a.file_path: a.ref for a in items.values() if a.kind == "mapping"}
    bindings = {}
    for a in items.values():
        if a.kind == "binding" and "deprecated" not in a.payload:
            options = bindings.setdefault((a.dataset, a.payload["concept_ref"]), {})
            options[a.payload.get("role_alias", "default")] = a.ref
    for item in items.values():
        item.sources = sorted(set(_sources(item, mappings, bindings)))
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
    for item in items.values():
        if "deprecated" in item.payload:
            item.status = "deprecated"
            item.sql_eligible = False
            item.issues.append(item.payload["deprecated"]["reason"])
        if include_impact:
            item.affected_metrics = [
                ref for ref in impact_refs(items, item.ref) if items[ref].kind == "metric"
            ]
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
    for item in sorted(metrics, key=lambda a: a.payload.get("scope") == "derived"):
        # A concept may have several bindings. Only the metric's local binding matters.
        dependencies = []
        for ref in item.sources:
            if ref not in items:
                item.status = "unbound"
                item.issues.append(f"缺少依赖 {ref}")
            elif items[ref].kind != "concept":
                dependencies.append(items[ref])
        _propagate(item, dependencies)
