"""Shared reviewed literal extraction for both publication and retrieval."""

import re


def binding_literal(node: dict) -> str | None:
    """Only a direct equality on the reviewed binding's own field proves a value."""
    if node["kind"] != "binding" or not node.get("sql_eligible"):
        return None
    data = node["payload"]
    match = re.fullmatch(
        r"([a-z][a-z0-9_]*)\s*=\s*'([^']+)'", (data.get("filter_predicate") or "").strip()
    )
    return match[2] if match and match[1] == data.get("field") else None
