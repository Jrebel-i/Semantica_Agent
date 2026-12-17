"""Public fields of one visible C asset. Never serialize a source document or review."""

from .policy import digest

_FIELDS = {
    "concept": "concept type extends",
    "rule": "scope conditions exceptions effective_from effective_to",
    "scenario": "",
    "pending_metric": "business_formula pending_reason scope unit",
    "metric": "scope unit dataset required_filters",
    "binding": "dataset field fields filter_predicate role_alias relationship_path composite_keys",
    "segment": "dataset filter_predicate",
    "join": "from to cardinality is_default_join",
    "field": "column",
    "dataset": "table_ref grain",
    "mapping": "",
}


def aliases(node, nodes):
    data = node["payload"]
    labels = list((data.get("ai_context") or {}).get("synonyms") or [])
    if node["kind"] == "scenario":
        for group in data["metric_groups"]:
            for ref in group["metrics"]:
                if target := nodes.get(ref):
                    labels.extend([ref, target.get("name") or ref])
    return labels


def definition(node, nodes):
    """Use normalized, reviewed fields only, including nested lists and references."""
    data = node["payload"]
    kind = node["kind"]
    result = dict(ref=node["id"], kind=kind)
    for key in ["display_name", "description", "name", *_FIELDS.get(kind, "").split()]:
        if key in data:
            result[key] = data[key]
    for key in (
        "concept_refs",
        "overview_metrics",
        "depends_on_metrics",
        "supported_dimensions",
        "unsupported_dimensions",
    ):
        if key in data:
            result[key] = [ref for ref in data[key] if ref in nodes]
    if kind == "concept":
        result["relations"] = [
            dict(name=r["name"], target=r["target"], type=r["type"])
            for r in data.get("relations", [])
            if r["target"] in nodes
        ]
        result["rules"] = [
            definition(nodes[ref], nodes)
            for ref in node["reverse_refs"]
            if ref in nodes and nodes[ref]["kind"] == "rule"
        ]
    if kind == "scenario":
        groups = []
        for group in data["metric_groups"]:
            members = []
            for ref in group["metrics"]:
                if target := nodes.get(ref):
                    status = (
                        "待绑定，未取数" if target["kind"] == "pending_metric" else "已绑定，未取数"
                    )
                    members.append(dict(ref=ref, display_name=target["name"], status=status))
            if members:
                groups.append(dict(name=group["name"], metrics=members))
        result["metric_groups"] = groups
    if kind == "metric":
        result["expression"] = dict(sql=data["expression"]["sql"])
        dialects = data["expression"].get("nonportable_dialects", [])
        if dialects:
            result["expression"]["nonportable_dialects"] = [
                dict(dialect=d["dialect"], expression=d["expression"])
                for d in dialects
                if d["dialect"] not in data.get("blocked_dialects", [])
            ]
        result["dimension_roles"] = {
            ref: role for ref, role in data.get("dimension_roles", {}).items() if ref in nodes
        }
        if data.get("metric_variants"):
            result["metric_variants"] = [
                dict(name=v["name"], sql=v["sql"]) for v in data["metric_variants"]
            ]
    if kind == "join":
        result["join_keys"] = [{"from": k["from"], "to": k["to"]} for k in data["join_keys"]]
    if kind == "binding":
        result["role_alias"] = data.get("role_alias", "default")
        if data["concept_ref"] in nodes:
            result["concept_ref"] = data["concept_ref"]
    if kind in ("binding", "segment", "join"):
        result["associations"] = [
            ref
            for ref in node["sources"]
            if ref in nodes and nodes[ref]["kind"] in ("field", "dataset", "join")
        ]
    if data.get("knowledge_refs"):
        result["knowledge_refs"] = [
            dict(ref=r["ref"], purpose=r["purpose"])
            for r in data["knowledge_refs"]
            if r["ref"] in nodes
        ]
    return result


def sections(view, node):
    """Validate the fixed file and each paragraph before issuing a chapter location."""
    meta = view["topics"][node["id"]]
    payload = node["payload"]
    markdown = payload["markdown"]
    if (
        meta["file_path"] != node["file_path"]
        or digest(markdown) != meta["content_sha256"]
        or meta["sections"] != payload["sections"]
    ):
        raise ValueError("Invalid published topic")
    lines = markdown.split("\n")
    for section in meta["sections"]:
        body = "\n".join(lines[section["start_line"] - 1 : section["end_line"]]).removesuffix("\r")
        if digest(body) != section["content_sha256"]:
            raise ValueError("Invalid published chapter")
        yield section, body
