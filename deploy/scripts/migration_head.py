"""Validate the archived migration graph without installing the app or importing migrations."""

import ast
import sys
from graphlib import CycleError, TopologicalSorter
from pathlib import Path


def read_revisions(versions_dir):
    if not versions_dir.is_dir():
        raise ValueError(f"Missing migrations dir: {versions_dir}")
    graph = {}
    for path in versions_dir.glob("*.py"):
        if path.name.startswith(("__init__", ".#")):
            continue
        fields = {}
        for node in ast.parse(path.read_text(encoding="utf-8"), filename=str(path)).body:
            match node:
                case (
                    ast.Assign(targets=[ast.Name(id=key)]) | ast.AnnAssign(target=ast.Name(id=key))
                ):
                    if key in {"revision", "down_revision"} and node.value is not None:
                        fields[key] = ast.literal_eval(node.value)
        if "down_revision" not in fields:
            raise ValueError(f"Missing down_revision in {path}")
        rev, down = fields.get("revision"), fields["down_revision"]
        if not isinstance(rev, str) or not rev or rev in graph:
            raise ValueError(f"Invalid or duplicate revision in {path}")
        parents = () if down is None else (down,) if isinstance(down, str) else down
        if not isinstance(parents, (list, tuple)) or not all(
            isinstance(p, str) and p for p in parents
        ):
            raise ValueError(f"Invalid down_revision in {path}")
        graph[rev] = parents
    return graph


def unique_head(graph):
    # One unreferenced revision alone does not rule out missing parents or cycles.
    referenced = {p for parents in graph.values() for p in parents}
    if missing := referenced - graph.keys():
        raise ValueError(f"Missing revisions: {sorted(missing)}")
    try:
        TopologicalSorter(graph).prepare()
    except CycleError as exc:
        raise ValueError(f"Cyclic migrations: {exc}") from exc
    heads = graph.keys() - referenced
    if len(heads) != 1:
        raise ValueError(f"Expected single Alembic head, found {len(heads)}: {sorted(heads)}")
    return heads.pop()


if __name__ == "__main__":
    try:
        print(unique_head(read_revisions(Path(sys.argv[1]) / "backend/migrations/versions")))
    except ValueError as exc:
        sys.exit(f"[semantica-release][ERROR] {exc}")
