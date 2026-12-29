"""Bounded traversal over the digest-pinned S05 table bundles at the caller's pinned release."""

import hashlib
import json
from collections import deque
from functools import cache

from sqlalchemy import select
from sqlglot import exp, parse
from sqlglot.errors import SqlglotError

from semantica_agent.modules.semantics.validator import load_strict_yaml

from .lineage_parser import internal_endpoint, parse_sql_statement_static, render_task_sql
from .models import DtbPullBatch, ZoneBTableSnapshot, ZoneBTaskSnapshot
from .snapshot_store import digest

MAX_STEPS = 100
MAX_SQL = 2048


def _catalog(session, view):
    raw = session.scalar(
        select(DtbPullBatch.manifest_json).where(
            DtbPullBatch.scope_hash == view["scope_hash"],
            DtbPullBatch.manifest_sha256 == view["manifest_sha256"],
            DtbPullBatch.project_id == view["project_id"],
            DtbPullBatch.batch_id == view["b_version"],
            DtbPullBatch.status == "succeeded",
            DtbPullBatch.snapshot_status == "imported",
        )
    )
    if not raw:
        raise ValueError
    manifest = json.loads(raw)
    if (
        digest(manifest) != view["manifest_sha256"]
        or manifest["project_id"] != view["project_id"]
        or manifest["batch_id"] != view["b_version"]
        or manifest["scope_hash"] != view["scope_hash"]
        or not manifest["lineage_collected"]
    ):
        raise ValueError
    return {
        m["table_fqn"]: m
        for m in manifest["tables"]
        if m["query_policy"] in {"queryable", "lineage_only"}
        and any(m["table_fqn"].startswith(scope + ".") for scope in view["scope"])
    }


def _bundle(session, view, entry):
    row = session.scalar(
        select(ZoneBTableSnapshot).where(
            ZoneBTableSnapshot.project_id == view["project_id"],
            ZoneBTableSnapshot.batch_id == view["b_version"],
            ZoneBTableSnapshot.table_fqn == entry["table_fqn"],
        )
    )
    return verify_bundle(row, entry)


def verify_bundle(row, entry):
    """Bind all three snapshot layers to a verified manifest entry."""
    if (
        not row
        or not row.lineage_collected
        or not entry["lineage_collected"]
        or row.table_fqn != entry["table_fqn"]
        or row.b1_sha256 != entry["b1_sha256"]
    ):
        raise ValueError
    for name, raw in (
        ("b1", row.b1_ossie_yaml),
        ("b2", row.b2_lineage_json),
        ("b3", row.b3_etl_sql),
    ):
        if (
            not isinstance(raw, str)
            or hashlib.sha256(raw.encode()).hexdigest() != entry[name + "_sha256"]
        ):
            raise ValueError
    schema = load_strict_yaml(row.b1_ossie_yaml)
    columns = {c["name"] for c in schema["columns"]}
    data = json.loads(row.b2_lineage_json)
    if schema["table_fqn"] != row.table_fqn or data["table_fqn"] != row.table_fqn:
        raise ValueError
    tasks = {t["task_identity_key"]: t for t in data["tasks"]}
    return columns, data["edges"], tasks, row.b3_etl_sql


def _verified_statement(raw, dialect, parsed):
    """The edge extractor can miss comma joins. Check every table before showing SQL."""
    if dialect not in {"sql", "mysql", "spark", "hive"} or any(
        marker in raw for marker in ("/*", "--", "#")
    ):
        return False
    try:
        (tree,) = parse(raw, read=None if dialect == "sql" else dialect)
        if not isinstance(tree, exp.Insert) or not isinstance(tree.expression, exp.Select):
            return False
        if any(
            node.comments or isinstance(node, (exp.Anonymous, exp.Hint)) for node in tree.walk()
        ):
            return False
        refs = set()
        for table in tree.find_all(exp.Table):
            parts = table.parts
            if len(parts) != 3 or not all(isinstance(part, exp.Identifier) for part in parts):
                return False
            refs.add(".".join(part.name for part in parts))
        return refs == {parsed.target_raw_ref, *parsed.source_raw_refs}
    except (SqlglotError, ValueError, RecursionError):
        return False


def _attach_sql(session, view, catalog, tasks, bundles):
    """Never return unrelated task material or statements with unverifiable origins."""
    keys = ZoneBTaskSnapshot.task_identity_key
    rows = session.execute(
        select(keys, ZoneBTaskSnapshot.b3_statements_json).where(
            ZoneBTaskSnapshot.project_id == view["project_id"],
            ZoneBTaskSnapshot.batch_id == view["b_version"],
            keys.in_(tasks),
        )
    )
    for key, statements in rows:
        task = tasks[key]
        statements = json.loads(statements)
        block = render_task_sql(task["task_id"], task["version_id"], statements)
        sql, meta = bundles[key]
        if not block or "\n\n" + block + "\n\n" not in "\n\n" + sql + "\n\n":
            continue
        pieces = []
        for index, statement in enumerate(statements, start=1):
            raw = statement["redacted_sql"]
            if (
                not raw
                or statement["statement_index"] != index
                or any(
                    statement[k] != meta[k]
                    for k in ("source_project_name", "source_system", "task_id", "version_id")
                )
                or statement["task_identity_key"] != key
                or statement["statement_index"] not in task["indices"]
            ):
                continue
            parsed = parse_sql_statement_static(
                statement_index=statement["statement_index"],
                start_line=statement["start_line"],
                end_line=statement["end_line"],
                dialect=statement["dialect"],
                extractor=statement["extractor"],
                raw_sql=raw,
            )
            if (
                parsed.parse_status == "parsed"
                and parsed.target_raw_ref in catalog
                and parsed.source_raw_refs
                and all(ref in catalog for ref in parsed.source_raw_refs)
                and _verified_statement(raw, statement["dialect"], parsed)
            ):
                pieces.append(parsed.redacted_sql)
                task.setdefault("verified", set()).add(statement["statement_index"])
        if pieces:
            sql = "\n".join(pieces)
            task["etl_sql"] = sql[:MAX_SQL]
            task["sql_truncated"] = len(sql) > MAX_SQL


def trace(session, view, args):
    catalog = _catalog(session, view)
    root = args["table_fqn"], args.get("column_name")
    depth = int(args.get("depth", 2))
    direction = args.get("direction", "upstream")
    directions = ["upstream", "downstream"] if direction == "both" else [direction]
    queue = deque((d, (root,)) for d in directions)

    @cache
    def bundle(table):
        return _bundle(session, view, catalog[table])

    edges = {}
    expressions = {}
    tasks = {}
    bundles = {}
    queued = set(queue)
    steps = 0
    omitted = False
    while queue:
        walk, path = queue.popleft()
        table, col = path[-1]
        columns, links, details, sql = bundle(table)
        if col is not None and col not in columns:
            raise ValueError
        here, there = ("target", "source") if walk == "upstream" else ("source", "target")
        for edge in links:
            if (
                edge["edge_level"] != ("column" if col else "table")
                or edge[here + "_table_fqn"] != table
                or col
                and edge[here + "_column"] != col
            ):
                continue
            if internal_endpoint(edge, here) or internal_endpoint(edge, there):
                continue
            endpoint = edge[there + "_table_fqn"], edge[there + "_column"] if col else None
            if (
                endpoint[0] not in catalog
                or any(
                    edge[k + "_resolution_status"] != "resolved"
                    or edge.get(k + "_kind", "physical") != "physical"
                    for k in ("source", "target")
                )
                or (col and endpoint[1] not in bundle(endpoint[0])[0])
            ):
                # Collapse all unknown diagnostics into one flag, even after MAX_STEPS.
                omitted = True
                continue
            if steps >= MAX_STEPS:
                omitted = True
                queue.clear()
                break
            steps += 1
            key = edge["task_identity_key"]
            if key not in tasks:
                task = details[key]
                tasks[key] = {
                    k: task[k]
                    for k in (
                        "task_identity_key",
                        "task_id",
                        "version_id",
                        "task_type",
                        "parse_status",
                    )
                }
                tasks[key]["indices"] = set()
                bundles[key] = sql, task
                if args.get("include_etl_sql", True):
                    tasks[key]["schedule_cron"] = task["schedule_cron"]
            tasks[key]["indices"].add(edge["statement_index"])
            result = {
                k: edge[k]
                for k in (
                    "source_table_fqn",
                    "target_table_fqn",
                    "source_column",
                    "target_column",
                    "edge_level",
                    "task_identity_key",
                    "statement_index",
                    "evidence_source",
                    "parse_status",
                )
            }
            identity = tuple(result.values())

            cycle = endpoint in path
            result.update(
                proves_online_join=False, cycle=cycle or edges.get(identity, {}).get("cycle", False)
            )
            edges[identity] = result
            expressions[identity] = edge["expression_redacted"]
            step = (walk, (*path, endpoint))
            if not cycle and len(path) < depth and step not in queued:
                queue.append(step)
                queued.add(step)
    if tasks and args.get("include_etl_sql", True):
        _attach_sql(session, view, catalog, tasks, bundles)
        for identity, edge in edges.items():
            if edge["statement_index"] in tasks[edge["task_identity_key"]].get("verified", ()):
                edge["expression"] = expressions[identity]
    for task in tasks.values():
        del task["indices"]
        task.pop("verified", None)
    return dict(
        table_fqn=root[0],
        query_policy=catalog[root[0]]["query_policy"],
        edges=list(edges.values()),
        tasks=list(tasks.values()),
        truncated=omitted,
    )
