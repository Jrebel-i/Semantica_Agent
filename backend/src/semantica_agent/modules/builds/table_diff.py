"""Classify verified S05 entries, including tables excluded from the query index."""

import json
import re
from dataclasses import dataclass

from sqlalchemy import select

from semantica_agent.modules.semantics.physical import (
    aggregate_fields,
    binding_value_refs,
    integral_widening,
    is_numeric,
    join_pairs,
    matches_value_type,
)
from semantica_agent.modules.semantics.validator import load_strict_yaml
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.parser import b1_column
from semantica_agent.modules.warehouse.publication import manifest_for
from semantica_agent.modules.warehouse.snapshot_store import digest, verify


@dataclass
class Table:
    entry: dict
    schema: dict
    lineage: dict


def tables(session, view):
    batch = session.get(DtbPullBatch, view["b_version"])
    pid = view["project_id"]
    if (
        not batch
        or batch.project_id != pid
        or batch.scope_hash != view["scope_hash"]
        or batch.status != "succeeded"
        or batch.snapshot_status != "imported"
        or batch.manifest_sha256 != view["manifest_sha256"]
    ):
        raise ValueError("Unknown warehouse snapshot")
    rows = list(
        session.scalars(
            select(ZoneBTableSnapshot).where(
                ZoneBTableSnapshot.batch_id == batch.batch_id, ZoneBTableSnapshot.project_id == pid
            )
        )
    )
    manifest = manifest_for(batch, rows)
    root = session.get_bind().get_execution_options().get("zone_a_root")
    if (
        not root
        or digest(manifest) != batch.manifest_sha256
        or json.loads(batch.manifest_json) != manifest
    ):
        raise ValueError("Damaged snapshot manifest")
    verify(root / "zone_b", manifest, rows)
    entries = {item["table_fqn"]: item for item in manifest["tables"]}
    result = {}
    for row in rows:
        name = row.table_fqn
        schema = load_strict_yaml(row.b1_ossie_yaml)
        lineage = json.loads(row.b2_lineage_json)
        if (
            schema["table_fqn"] != name
            or lineage["table_fqn"] != name
            or schema["query_policy"] != row.query_policy
            or schema["columns"] != [b1_column(c) for c in json.loads(row.columns_json)]
            or schema["partition_columns"] != json.loads(row.partition_columns_json)
            or schema["grain_candidates"] != json.loads(row.grain_candidates_json)
        ):
            raise ValueError("Invalid table provenance")
        result[name] = Table(entries[name], schema, lineage)
    return result


def _type(value):
    return value if re.fullmatch(r"[A-Za-z0-9_]+(?:\(\d+(?:,\s*\d+)?\))?", value) else "?"


def missing_column(column: str) -> str:
    return f"缺列 {column}，原引用悬空"


def _type_violations(inputs, before, current):
    """Attribute incompatibilities to consumers, keeping the physical field for grouping."""
    concepts = {n["id"]: n["payload"] for n in inputs["graph"] if n.get("kind") == "concept"}
    for ref, node in inputs["evidence"].items():
        data = node.get("payload", {})
        dataset = data.get("dataset")
        if ref.startswith("binding:") and dataset:
            concept = concepts.get(data["concept_ref"])
            if not concept:
                continue
            keys = data.get("composite_keys") or [data["field"]]
            for key, target in zip(keys, binding_value_refs(data, concept), strict=False):
                field = f"field:{dataset}.{key}"
                value = concepts.get(target)
                if (
                    value
                    and field in current
                    and not matches_value_type(current[field], value["extends"][0])
                ):
                    yield ref, field
        elif ref.startswith("metric:") and dataset:
            for key in sorted(aggregate_fields(data)):
                field = f"field:{dataset}.{key}"
                if field in current and not is_numeric(current[field]):
                    yield ref, field
        elif ref.startswith("join:"):
            for pair in join_pairs(data):
                left, right = (f"field:{data[side]}.{pair[side]}" for side in ("from", "to"))
                if left in current and right in current and current[left] != current[right]:
                    changed = [f for f in (left, right) if before.get(f) != current[f]]
                    for field in changed or (left, right):
                        yield ref, field


def _field_types(evidence, columns):
    return {
        ref: columns[node["table_ref"]][node["column"]].strip().lower()
        for ref, node in evidence.items()
        if ref.startswith("field:") and node["column"] in columns.get(node["table_ref"], {})
    }


def semantic_type_failures(inputs, before, current):
    for ref, field in _type_violations(inputs, before, current):
        node = inputs["evidence"][field]
        yield ref, "b1_type_drift", f"{node['table_ref']} · {node['column']} 类型不兼容", field


def published_type_failures(inputs):
    columns = {
        n["id"].removeprefix("table:"): {c["name"]: c["data_type"] for c in n["payload"]["columns"]}
        for n in inputs["graph"]
        if n["zone"] == "B"
    }
    types = _field_types(inputs["evidence"], columns)
    yield from semantic_type_failures(inputs, types, types)


def current_physical_failures(inputs, tables, *, reviewed_types=None):
    """Check the frozen SQL dependencies against verified current B1 projections."""
    pinned = {n["id"]: n["payload"] for n in inputs["graph"] if n["zone"] == "B"}
    # An isolated release can lack the table or column entirely. Its C references
    # still identify what to diagnose, but never grant execution eligibility.
    for ref, node in inputs["evidence"].items():
        if ref.startswith("field:") and node.get("table_ref"):
            pinned.setdefault("table:" + node["table_ref"], None)
    prior_columns, live_columns = {}, {}
    for key, before in pinned.items():
        name = key.removeprefix("table:")
        if key not in tables:
            yield key, "physical", f"{name} · 当前 B1 缺表或不允许查询", key
            continue
        current = tables[key]["payload"]
        if before is None:
            before = current
        if current.get("unknown_seq_columns") or set(current["partition_columns"]) != set(
            before["partition_columns"]
        ):
            yield key, "physical", f"{name} · B1 分区无法核验", key
        if set(current["grain_candidates"]) != set(before["grain_candidates"]):
            yield key, "grain_proof", f"{name} · 当前 B1 粒度与发布不一致", key
        prior_columns[name] = {c["name"]: c["data_type"] for c in before["columns"]}
        live_columns[name] = {c["name"]: c["data_type"] for c in current["columns"]}
    prior = _field_types(inputs["evidence"], prior_columns)
    live = _field_types(inputs["evidence"], live_columns)
    unhealthy = {field for _, field in _type_violations(inputs, prior, prior)}
    yield from semantic_type_failures(inputs, prior, live)
    reviewed = reviewed_types or {}
    for ref, field in inputs["evidence"].items():
        if not ref.startswith("field:"):
            continue
        name, column = field["table_ref"], field["column"]
        if name not in live_columns:
            continue
        if ref not in live:
            yield ref, "b1_missing_column", f"{name} · {missing_column(column)}", ref
            continue
        new, old = live[ref], prior.get(ref)
        healthy = (
            field.get("sql_eligible") and ref not in unhealthy and old not in (None, "", "unknown")
        )
        expected = reviewed.get(ref)
        quarantined_type = not field.get("sql_eligible") and any(
            r.startswith("B1 列类型") or "B1 类型" in r
            for r in inputs.get("quarantine", {}).get(ref, ())
        )
        drifted_from_reviewed = (
            quarantined_type
            and expected not in (None, "", "unknown")
            and new != expected
            and not integral_widening(expected, new)
        )
        still_quarantined_type = (
            quarantined_type
            and expected in (None, "", "unknown")
            and old not in (None, "", "unknown")
            and new == old
        )
        if (
            not new
            or new == "unknown"
            or drifted_from_reviewed
            or still_quarantined_type
            or (healthy and old != new and not integral_widening(old, new))
        ):
            yield ref, "b1_type_drift", f"{name} · {column} 类型不兼容", ref


def _outgoing_only(table: Table) -> bool:
    """S05 stores the same processing task on both source and destination."""
    edges = table.lineage["edges"]
    if any(
        not e.get("target_table_fqn") or e["target_table_fqn"] == table.entry["table_fqn"]
        for e in edges
    ):
        return False
    tasks = {t["task_identity_key"] for t in table.lineage.get("tasks", [])}
    return tasks <= {edge["task_identity_key"] for edge in edges}


def classify(name, old, new, *, prior_grain=None):
    """Return the visible entry and individual physical changes, preserving local risk."""
    if not old:
        kind = "ADDED"
    elif not new:
        kind = "REMOVED"
    else:
        kind = "UNCHANGED" if old.entry == new.entry else "MODIFIED"
    evidence = [
        f"B1/{name}/{t.entry['b1_sha256']} · {t.entry['query_policy']}" for t in (old, new) if t
    ]
    changes = []
    fields = []

    def add(level, reason, column=None, *, downstream_only=False):
        changes.append((level, reason, column, downstream_only))

    if kind == "ADDED":
        add("L1", "新增表")
    elif kind == "REMOVED":
        add("L3", "删除表，原引用悬空")
    elif kind == "MODIFIED":
        a, b = old.schema, new.schema
        for key, label in (
            ("grain_candidates", "粒度"),
            ("partition_columns", "分区"),
            ("primary_key", "主键"),
            ("unknown_seq_columns", "分区证明"),
            ("query_policy", "查询权限"),
        ):
            if a.get(key) != b.get(key):
                # Revocation remains a separate block until the replacement B1 is published.
                if (
                    key == "grain_candidates"
                    and a.get(key) == []
                    and prior_grain
                    and prior_grain.get("source") == "verified_declaration"
                    and b.get(key) == prior_grain["columns"]
                ):
                    add("L1", "B1 补齐与已审声明一致的粒度")
                    evidence.append(f"checks/{name}/grain_unchanged")
                else:
                    add(
                        "L3" if key != "query_policy" or b[key] != "queryable" else "L1",
                        label + "变化",
                    )
                fields.append(f"{label} {a.get(key)} → {b.get(key)}")
        left, right = ({c["name"]: c for c in s["columns"]} for s in (a, b))
        for col in sorted(left.keys() | right.keys()):
            if col not in right:
                add("L3", missing_column(col), col)
                fields.append(f"− {col}")
                continue
            if col not in left:
                add("L1", f"新增列 {col}", col)
                fields.append(f"+ {col}")
                continue
            x, y = left[col], right[col]
            before, after = x["data_type"], y["data_type"]
            if before != after:
                wider = integral_widening(before, after)
                add(
                    "L2" if wider else "L3",
                    f"{col} 整数拓宽" if wider else f"{col} 类型不兼容",
                    col,
                )
                fields.append(f"{col} {_type(before)} → {_type(after)}")
            for key, label in (
                ("is_nullable", "可空性"),
                ("partition_status", "分区状态"),
                ("seq_no", "位置"),
            ):
                if x[key] != y[key]:
                    add("L3", f"{col} {label}变化", col)
                    fields.append(f"{col} {label} {x[key]} → {y[key]}")
            if x["comment"] != y["comment"]:
                add("L1", f"{col} 注释更新", col)
                fields.append(f"{col} 注释更新")
        if a["table_comment"] != b["table_comment"]:
            add("L1", "表注释更新")
        outgoing = _outgoing_only(old) and _outgoing_only(new)
        if old.entry["lineage_hash"] != new.entry["lineage_hash"]:
            add("L3", "B2 血缘变化，缺少等价证明", downstream_only=outgoing)
            evidence.extend(f"B2/{name}/{t.entry['lineage_hash']}" for t in (old, new))
        if old.entry["etl_ast_hash"] != new.entry["etl_ast_hash"] or (
            not new.entry["etl_ast_hash"] and old.entry["b3_sha256"] != new.entry["b3_sha256"]
        ):
            add("L3", "B3 加工变化，缺少等价证明", downstream_only=outgoing)
            evidence.extend(f"B3/{name}/{t.entry['b3_sha256']}" for t in (old, new))
        if not changes:
            add("L1", "静态元数据更新")
    return dict(
        table_ref=name,
        diff_type=kind,
        risk=max((level for level, _, _, _ in changes), default="L1"),
        reasons=[reason for _, reason, _, _ in changes],
        evidence=list(dict.fromkeys(evidence)),
        paths=[],
        fields=fields,
    ), changes
