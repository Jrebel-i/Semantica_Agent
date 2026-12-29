"""Bounded B1 reads for SQL validation, independent of release-time governance."""

import hashlib
import json
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import load_only

from semantica_agent.core.errors import AppError
from semantica_agent.modules.semantics.physical import aggregate_fields, is_numeric
from semantica_agent.modules.semantics.validator import (
    StrictYamlError,
    load_strict_yaml,
    logical_fields,
)
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.models import DtbPullConfig, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.parser import b1_column
from semantica_agent.modules.warehouse.usecases import _scope


@dataclass(frozen=True)
class LiveTableSchema:
    table_fqn: str
    columns: tuple[dict, ...]
    column_names: frozenset[str]
    column_types: dict[str, str]
    partition_columns: tuple[str, ...]
    query_policy: str
    b1_sha256: str | None
    schema_core_hash: str | None
    partition_error: str | None = None


@dataclass(frozen=True)
class LiveSchemaCatalog:
    batch_id: str | None
    scope_hash: str | None
    tables: dict[str, LiveTableSchema]
    schema_digest: str

    def table_columns(self) -> dict[str, set[str]]:
        return {name: set(t.column_names) for name, t in self.tables.items()}

    def table_partitions(self) -> dict[str, set[str]]:
        return {name: set(t.partition_columns) for name, t in self.tables.items()}

    def get_table(self, table_fqn: str) -> LiveTableSchema | None:
        return self.tables.get(table_fqn)

    def digest_for(self, table_fqns: Iterable[str]) -> str:
        return _digest(self.batch_id, self.scope_hash, self.tables, table_fqns)


def _digest(batch, scope, tables, names):
    schemas = {}
    for name in sorted(set(names)):
        table = tables.get(name)
        schemas[name] = None if table is None else [
            table.columns, sorted(table.column_names), table.column_types, table.partition_columns,
            table.query_policy, table.b1_sha256, table.schema_core_hash,
        ]
    data = json.dumps([batch, scope, schemas], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _catalog(batch, scope, tables):
    return LiveSchemaCatalog(batch, scope, tables, _digest(batch, scope, tables, tables))


def _table(data, b1_hash, core_hash, *, strict_partitions=True):
    columns = data["columns"]
    partitions = data.get("partition_columns", [])
    if not isinstance(columns, list) or not isinstance(partitions, list):
        raise ValueError("Invalid B1 schema")
    marked = {c["name"] for c in columns if c.get("partition_status") == "partition"}
    partition_error = (
        "数仓快照分区信息不明或不一致"
        if (
            data.get("unknown_seq_columns")
            or any(c.get("partition_status") == "unknown" for c in columns)
            or (any("partition_status" in c for c in columns) and marked != set(partitions))
        )
        else None
    )
    if partition_error and strict_partitions:
        raise ValueError(partition_error)
    types = {c["name"]: c.get("data_type", c.get("type", "")) for c in columns}
    if (
        not all(isinstance(k, str) and k.strip() and isinstance(v, str) for k, v in types.items())
        or len({k.casefold() for k in types}) != len(columns)
        or len(set(partitions)) != len(partitions)
        or not set(partitions) <= types.keys()
    ):
        raise ValueError("Invalid B1 columns")
    return LiveTableSchema(
        data["table_fqn"], tuple(dict(c) for c in columns), frozenset(types), types,
        tuple(partitions), data["query_policy"], b1_hash, core_hash, partition_error,
    )


def _snapshot(row):
    try:
        if row.b1_sha256 is not None and (
            hashlib.sha256(row.b1_ossie_yaml.encode()).hexdigest() != row.b1_sha256
        ):
            raise ValueError("B1 digest mismatch")
        data = load_strict_yaml(row.b1_ossie_yaml)
        columns = json.loads(row.columns_json)
        if (
            not isinstance(columns, list) or not columns
            or data["table_fqn"] != row.table_fqn
            or data["query_policy"] != row.query_policy
            or data["columns"] != [b1_column(c) for c in columns]
            or data["partition_columns"] != json.loads(row.partition_columns_json)
        ):
            raise ValueError("B1 projection mismatch")
        return _table(data, row.b1_sha256, row.schema_core_hash)
    except (
        StrictYamlError, KeyError, TypeError, ValueError, AttributeError, RecursionError
    ) as exc:
        raise AppError.conflict("SNAPSHOT_STALE", "数仓快照结构无效") from exc


def resolve_live_schema(
    db, settings, project_id: str, table_fqns: Iterable[str], *,
    expected_scope_hash: str | None = None,
) -> LiveSchemaCatalog:
    batch = latest_delivered_batch(db, project_id)
    cfg = db.get(DtbPullConfig, project_id, populate_existing=True)
    scope, valid = _scope(cfg, settings) if cfg else ([], False)
    try:
        authorized = (
            valid and not cfg.baseline_pending and batch is not None
            and cfg.approved_scope_hash == cfg.scope_hash == batch.scope_hash
            and (expected_scope_hash is None or batch.scope_hash == expected_scope_hash)
            and scope == json.loads(batch.scope_snapshot_json)["catalog_whitelist"]
        )
    except (ValueError, KeyError, TypeError, RecursionError):
        authorized = False
    if not authorized:
        raise AppError.conflict("BUILD_SCOPE_CHANGED", "数仓授权范围已变更")
    prefixes = tuple(prefix + "." for prefix in scope)
    names = {name.strip() for name in table_fqns if name.strip().startswith(prefixes)}
    tables = {}
    if names:
        t = ZoneBTableSnapshot
        stmt = select(t).options(load_only(
            t.table_fqn, t.query_policy, t.columns_json, t.partition_columns_json,
            t.b1_ossie_yaml, t.b1_sha256, t.schema_core_hash,
        )).where(
            t.project_id == project_id, t.batch_id == batch.batch_id,
            t.table_fqn.in_(names), t.query_policy == "queryable",
        )
        for row in db.scalars(stmt.execution_options(populate_existing=True)):
            tables[row.table_fqn] = _snapshot(row)
    return _catalog(batch.batch_id, batch.scope_hash, tables)


def catalog_from_manifest(view: dict) -> LiveSchemaCatalog:
    tables = {}
    for node in view.get("graph", []):
        if node.get("zone") == "B" and node.get("kind") == "table":
            data = node["payload"]
            if data["query_policy"] == "queryable" and not blocked_reason(view, node["id"]):
                tables[data["table_fqn"]] = _table(
                    data,
                    node.get("b1_sha256"),
                    node.get("schema_core_hash"),
                    strict_partitions=False,
                )
    return _catalog(view.get("b_version"), view.get("scope_hash"), tables)


def blocked_reason(view, ref) -> str | None:
    reasons = view.get("quarantine", {}).get(ref, [])
    if isinstance(reasons, str):
        reasons = [reasons]
    for reason in reasons:
        if reason.startswith(("已废弃", "项目来源已撤回", "证据损坏或授权失效")):
            return reason
    return None


def numeric_fields(data, dialect=None):
    """Match the expression selected by Review.formula for a dataset metric."""
    if not data.get("dataset") or not data.get("expression"):
        return set()
    expression = data["expression"]
    sql = expression if isinstance(expression, str) else expression["sql"]
    if dialect and isinstance(expression, dict):
        for variant in expression.get("nonportable_dialects", []):
            if variant["dialect"].lower() == dialect:
                sql = variant["expression"]
                break
    return aggregate_fields({"expression": {"sql": sql}})


def aggregate_error(table: LiveTableSchema, column: str) -> str | None:
    if not is_numeric(table.column_types.get(column, "").strip().lower()):
        return f"物理列类型不支持数值聚合 · {table.table_fqn}.{column}"
    return None


def upstream_refs(item):
    data = item["payload"]
    yield from data.get("depends_on_metrics", [])
    yield from data.get("expression_dependencies", [])
    for ref in item.get("sources", []):
        if ref.startswith(("metric:", "dataset:", "field:", "binding:", "segment:", "join:")):
            yield ref


def _origins(view, refs, *, numeric_refs=None):
    nodes = {n["id"]: n for n in view.get("graph", [])}
    nodes.update(view.get("evidence", {}))
    todo = list(refs)
    seen = set()
    while todo:
        ref = todo.pop()
        if ref in seen:
            continue
        seen.add(ref)
        if ref.startswith("table:"):
            yield ref, ref[6:], None
            continue
        item = nodes.get(ref)
        if not item:
            continue
        data = item["payload"]
        todo.extend(upstream_refs(item))
        for source in item.get("sources", []):
            if source.startswith("table:"):
                todo.append(source)
        if ref.startswith("join:"):
            for side in ("from", "to"):
                dataset = data[side]
                todo.append("dataset:" + dataset)
                for pair in [*data["join_keys"], data.get("partition_alignment")]:
                    if pair:
                        todo.append(f"field:{dataset}.{pair[side]}")
        dataset = data.get("dataset")
        if ref.startswith("field:"):
            dataset = ref[6:].rsplit(".", 1)[0]
        table = item.get("table_ref") or data.get("table_ref")
        if dataset:
            # Older releases may have a formula without explicit field edges.
            if ref.startswith("metric:"):
                if numeric_refs is not None:
                    for key in numeric_fields(data):
                        field = f"field:{dataset}.{key}"
                        numeric_refs.add(field)
                        todo.append(field)
                expression = data.get("expression", {})
                sql = expression.get("sql", "") if isinstance(expression, dict) else expression
                for part in [sql, *data.get("required_filters", [])]:
                    todo.extend(f"field:{dataset}.{key}" for key in logical_fields(part))
            parent = "dataset:" + dataset
            todo.append(parent)
            ds = nodes.get(parent, {})
            table = table or ds.get("table_ref") or ds.get("payload", {}).get("table_ref")
        if table:
            yield ref, table, item.get("column") or data.get("column")


def referenced_tables_for_refs(view: dict, selected_refs: Iterable[str]) -> set[str]:
    return {table for _, table, _ in _origins(view, selected_refs)}


def missing_message(table, column=None):
    if column is None:
        return f"物理表已不在最新数仓快照或不可查询 · {table}"
    return f"物理列已不存在于最新数仓快照 · {table}.{column}"


def check_physical_drift(
    view: dict, selected_refs: Iterable[str], live_schema: LiveSchemaCatalog
) -> list[dict]:
    findings = {}
    numeric_refs = set()
    origins = sorted(_origins(view, selected_refs, numeric_refs=numeric_refs))
    for ref, name, column in origins:
        table = live_schema.get_table(name)
        if table is None:
            column = None
            kind, message = "table_missing", missing_message(name)
        elif column is not None and column not in table.column_names:
            kind, message = "column_missing", missing_message(name, column)
        elif ref in numeric_refs and column and (message := aggregate_error(table, column)):
            kind = "type_incompatible"
        else:
            continue
        findings.setdefault((name, column), dict(
            kind=kind, table_fqn=name, column=column, ref=ref,
            available_columns=sorted(table.column_names) if table else [], message=message,
        ))
    return list(findings.values())
