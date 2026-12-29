"""Pure dependency traversal over published manifest data."""

from collections import defaultdict, deque
from collections.abc import Iterable, Mapping


def walk_graph(edges: Mapping[str, Iterable[str]], roots: Iterable[str]) -> set[str]:
    seen = set(roots)
    queue = deque(sorted(seen))
    while queue:
        for child in sorted(edges.get(queue.popleft(), ())):
            if child not in seen:
                seen.add(child)
                queue.append(child)
    return seen


def manifest_dependencies(view: dict) -> tuple[dict[str, set[str]], set[str]]:
    """Return source-to-consumer edges and metrics with unresolved metric ancestry."""
    edges = defaultdict(set)
    metrics = set()

    def collect(ref, node):
        sources = set(node.get("sources", ()))
        if ref.startswith("metric:"):
            metrics.add(ref)
            data = node.get("payload", {})
            sources.update(data.get("depends_on_metrics", ()))
            sources.update(data.get("expression_dependencies", ()))
            if replacement := data.get("deprecated", {}).get("replacement_ref"):
                sources.add(replacement)
        for source in sources:
            if source.startswith("knowledge:"):
                continue
            edges[source].add(ref)

    for ref, node in view.get("evidence", {}).items():
        collect(ref, node)
    for node in view.get("graph", ()):
        collect(node["id"], node)

    # Count each dependency once even when both representations describe it.
    incoming = dict.fromkeys(metrics, 0)
    for source, children in edges.items():
        if source.startswith("metric:"):
            for child in children & metrics:
                incoming[child] += 1
    ready = deque(ref for ref, count in incoming.items() if not count)
    while ready:
        for child in edges.get(ready.popleft(), set()) & metrics:
            incoming[child] -= 1
            if not incoming[child]:
                ready.append(child)
    return dict(edges), {ref for ref, count in incoming.items() if count}
