"""Classify verified S05 entries, including tables excluded from the query index."""

import json
import re
from dataclasses import dataclass

from sqlalchemy import select

from semantica_agent.modules.semantics.physical import integral_widening
from semantica_agent.modules.semantics.validator import load_strict_yaml
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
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
        if schema["table_fqn"] != name or lineage["table_fqn"] != name:
            raise ValueError("Invalid table provenance")
        result[name] = Table(entries[name], schema, lineage)
    return result


def _type(value):
    return value if re.fullmatch(r"[A-Za-z0-9_]+(?:\(\d+(?:,\s*\d+)?\))?", value) else "?"


def missing_column(column: str) -> str:
    return f"缺列 {column}，原引用悬空"


def _outgoing_only(table: Table) -> bool:
    """S05 stores the same processing task on both source and destination."""
    edges = table.lineage["edges"]
    if any(
        not e["target_table_fqn"] or e["target_table_fqn"] == table.entry["table_fqn"]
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
