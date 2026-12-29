"""Project only the selected, release-local execution evidence into the runner."""

import json
import re
from collections import defaultdict

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from semantica_agent.db.engine import database_session
from semantica_agent.modules.builds.dimensions import binding_literal
from semantica_agent.modules.mcp import metadata
from semantica_agent.modules.mcp.evidence import metric_bindings
from semantica_agent.modules.query.grain import declared_join
from semantica_agent.modules.query.live_schema import (
    aggregate_error,
    catalog_from_manifest,
    missing_message,
    numeric_fields,
    resolve_live_schema,
)
from semantica_agent.modules.query.mapping import Mapping
from semantica_agent.modules.query.targets import physical_scope
from semantica_agent.modules.retrieval.postgres import contains_term, identifiers
from semantica_agent.modules.semantics.validator import logical_fields
from semantica_agent.modules.warehouse import published_lineage
from semantica_agent.modules.warehouse.models import DtbPullConfig

MAX_CHARS = 24576
MAX_ITEMS = 256
MAX_METADATA_TABLES = 5
_DRIFT_MAX_COLS = 15
_DRIFT_MAX_CHARS = 1200


def _pick(data, keys):
    return {key: data[key] for key in keys.split() if key in data}


def schema_for_turn(state, release, tables):
    view = release.manifest
    if getattr(state, "engine", None) is None or not view.get("b_version"):
        return catalog_from_manifest(view)
    with database_session(state.engine) as db:
        # Synthetic, unsigned fixtures may have a session but no warehouse configuration.
        # A scoped or sealed release must never use its old B card after a failed live read.
        if (
            not view.get("scope_hash")
            and not getattr(release, "manifest_digest", None)
            and db.get(DtbPullConfig, release.project_id) is None
        ):
            return catalog_from_manifest(view)
        return resolve_live_schema(
            db,
            state.settings,
            release.project_id,
            tables,
            expected_scope_hash=view.get("scope_hash"),
        )


def _active_physical_origins(view, selected_refs, *, dialect=None):
    """Walk only selected metrics/dimensions/segments and active JOINs, never unused options."""
    nodes = {n["id"]: n for n in view.get("graph", ())}
    nodes.update(view.get("evidence", {}))
    datasets = set()
    needed = defaultdict(set)
    numeric = defaultdict(set)
    direct_tables = []
    metric_models = set()
    seen_metrics = set()
    pending_metrics = [ref for ref in selected_refs if ref.startswith("metric:")]

    def _add_expr_fields(ds, sql):
        if ds and sql:
            needed[ds].update(logical_fields(sql))

    while pending_metrics:
        ref = pending_metrics.pop()
        if ref in seen_metrics:
            continue
        seen_metrics.add(ref)
        item = nodes.get(ref)
        if not item:
            continue
        data = item.get("payload", {})
        if data.get("model"):
            metric_models.add(data["model"])
        pending_metrics.extend(data.get("expression_dependencies") or ())
        pending_metrics.extend(data.get("depends_on_metrics") or ())
        ds = data.get("dataset")
        if ds and data.get("scope") != "derived":
            datasets.add(ds)
            expr = data.get("expression", {})
            blocked_d = {d.lower() for d in data.get("blocked_dialects") or ()}
            if isinstance(expr, dict):
                sql = next(
                    (
                        x["expression"]
                        for x in expr.get("nonportable_dialects", ())
                        if dialect
                        and x["dialect"].lower() == dialect.lower()
                        and x["dialect"].lower() not in blocked_d
                    ),
                    expr.get("sql", ""),
                )
            else:
                sql = expr or ""
            _add_expr_fields(ds, sql)
            for predicate in data.get("required_filters") or ():
                _add_expr_fields(ds, predicate)
            numeric[ds].update(numeric_fields(data, dialect.lower() if dialect else None))

    for ref in selected_refs:
        if ref.startswith("metric:"):
            continue
        if ref.startswith("table:"):
            direct_tables.append((ref, ref[6:], None, False))
            continue
        item = nodes.get(ref)
        if not item:
            continue
        data = item.get("payload", {})
        if ref.startswith("dataset:"):
            datasets.add(ref.removeprefix("dataset:"))
        elif ref.startswith("field:"):
            ds, _, name = ref[6:].rpartition(".")
            if ds and name:
                datasets.add(ds)
                needed[ds].add(name)
        elif ref.startswith("join:"):
            datasets.update((data["from"], data["to"]))
        elif ref.startswith("binding:"):
            ds = data.get("dataset")
            if ds:
                datasets.add(ds)
                for key in (data.get("field"), *(data.get("composite_keys") or ())):
                    if key:
                        needed[ds].add(key)
                _add_expr_fields(ds, data.get("filter_predicate"))
        elif ref.startswith("segment:"):
            ds = data.get("dataset")
            if ds:
                datasets.add(ds)
                _add_expr_fields(ds, data.get("filter_predicate"))

    active_joins = []
    if len(datasets) > 1:
        quarantine = view.get("quarantine", {})
        for node in view.get("graph", ()):
            ref = node["id"]
            if not ref.startswith("join:") or ref in quarantine:
                continue
            join = node.get("payload", {})
            if ref not in selected_refs and join.get("is_default_join") is not True:
                continue
            if metric_models and join.get("model") not in metric_models:
                continue
            left, right = join.get("from"), join.get("to")
            if left in datasets and right in datasets:
                active_joins.append((ref, join))
                for pair in join.get("join_keys") or ():
                    if pair.get("from"):
                        needed[left].add(pair["from"])
                    if pair.get("to"):
                        needed[right].add(pair["to"])
                if align := join.get("partition_alignment"):
                    if align.get("from"):
                        needed[left].add(align["from"])
                    if align.get("to"):
                        needed[right].add(align["to"])

    origins = list(direct_tables)
    for ds in sorted(datasets):
        ds_ref = "dataset:" + ds
        ds_node = nodes.get(ds_ref, {})
        table = ds_node.get("table_ref") or ds_node.get("payload", {}).get("table_ref")
        if table:
            origins.append((ds_ref, table, None, False))
        for field_name in sorted(needed[ds]):
            f_ref = f"field:{ds}.{field_name}"
            f_node = nodes.get(f_ref, {})
            f_table = f_node.get("table_ref") or f_node.get("payload", {}).get("table_ref") or table
            col = f_node.get("column") or f_node.get("payload", {}).get("column")
            if f_table:
                origins.append((f_ref, f_table, col, field_name in numeric[ds]))
    return origins, active_joins


def active_physical_tables(view, selected_refs, *, dialect=None):
    origins, _ = _active_physical_origins(view, selected_refs, dialect=dialect)
    return {table for _, table, _, _ in origins}


def check_active_physical_drift(view, selected_refs, live_schema, *, dialect=None):
    from semantica_agent.modules.query.grain import types_compatible

    findings = {}
    origins, active_joins = _active_physical_origins(view, selected_refs, dialect=dialect)
    required = {name for _, name, _, _ in origins}
    pinned_types = {
        (node["payload"]["table_fqn"], c["name"]): c.get("data_type")
        for node in view.get("graph", ())
        if node["kind"] == "table" and node["payload"]["table_fqn"] in required
        for c in node["payload"]["columns"]
    }
    for ref, name, column, is_num in sorted(
        origins,
        key=lambda row: (row[1], row[2] or "", row[0]),
    ):
        table = live_schema.get_table(name)
        if table is None:
            column = None
            kind, message = "table_missing", missing_message(name)
        elif table.partition_error:
            column = None
            kind, message = "partition_invalid", f"{table.partition_error} · {name}"
        elif column is not None and column not in table.column_names:
            kind, message = "column_missing", missing_message(name, column)
        elif is_num and column and (message := aggregate_error(table, column)):
            kind = "type_incompatible"
        elif (expected := pinned_types.get((name, column))) and table.column_types.get(
            column
        ) != expected:
            kind, message = "type_changed", f"物理列类型已变化 · {name}.{column}"
        else:
            continue
        findings.setdefault(
            (name, column),
            dict(
                kind=kind,
                table_fqn=name,
                column=column,
                ref=ref,
                available_columns=sorted(table.column_names) if table else [],
                message=message,
            ),
        )
    if active_joins:
        nodes = {n["id"]: n for n in view.get("graph", ())}
        for join_ref, join in active_joins:
            left_ds, right_ds = join.get("from"), join.get("to")
            l_ds_node = nodes.get(f"dataset:{left_ds}", {})
            r_ds_node = nodes.get(f"dataset:{right_ds}", {})
            l_table = l_ds_node.get("table_ref") or l_ds_node.get("payload", {}).get("table_ref")
            r_table = r_ds_node.get("table_ref") or r_ds_node.get("payload", {}).get("table_ref")
            pairs = list(join.get("join_keys") or ())
            if align := join.get("partition_alignment"):
                pairs.append(align)
            for pair in pairs:
                lf = nodes.get(f"field:{left_ds}.{pair.get('from')}", {})
                rf = nodes.get(f"field:{right_ds}.{pair.get('to')}", {})
                lt = lf.get("table_ref") or lf.get("payload", {}).get("table_ref") or l_table
                rt = rf.get("table_ref") or rf.get("payload", {}).get("table_ref") or r_table
                lc = lf.get("column") or lf.get("payload", {}).get("column")
                rc = rf.get("column") or rf.get("payload", {}).get("column")
                if not (lt and rt and lc and rc):
                    continue
                l_live = live_schema.get_table(lt)
                r_live = live_schema.get_table(rt)
                if not l_live or not r_live:
                    continue
                if lc not in l_live.column_names or rc not in r_live.column_names:
                    continue
                if not types_compatible(
                    l_live.column_types.get(lc, ""), r_live.column_types.get(rc, "")
                ):
                    findings.setdefault(
                        (lt, lc),
                        dict(
                            kind="type_incompatible",
                            table_fqn=lt,
                            column=lc,
                            ref=join_ref,
                            available_columns=sorted(l_live.column_names),
                            message=f"关联键类型不兼容 · {lt}.{lc} 与 {rt}.{rc}",
                        ),
                    )
    return list(findings.values())


def format_drift_notice(
    findings,
    *,
    quarantine=None,
    header="最新数仓快照与业务定义不一致，仅解释业务口径，不生成 SQL。",
):
    """Build a bounded, visibility-safe physical drift notice and list exposed tables."""
    blocked = quarantine or {}
    footer = "请前往 B-C 对齐工作台核对映射。"
    details = []
    tables = {}
    exposed = set()
    for finding in findings:
        table = finding.get("table_fqn")
        if not table or "table:" + table in blocked:
            msg = "引用物理表当前不在可查询范围"
            if msg not in details:
                details.append(msg)
            continue
        exposed.add(table)
        details.append(finding["message"])
        if finding.get("available_columns"):
            tables[table] = finding["available_columns"]
    lines = [header]
    marker = "其余物理差异已截断。"
    used = len(header) + len(footer) + len(marker) + 3
    truncated = False
    for msg in details:
        if used + len(msg) + 1 > _DRIFT_MAX_CHARS:
            truncated = True
            break
        lines.append(msg)
        used += len(msg) + 1
    for table, columns in tables.items():
        shown = columns[:_DRIFT_MAX_COLS]
        suffix = f" 等共 {len(columns)} 列" if len(columns) > _DRIFT_MAX_COLS else ""
        line = f"{table} 当前可用列：{'、'.join(shown)}{suffix}"
        if used + len(line) + 1 > _DRIFT_MAX_CHARS:
            truncated = True
            break
        lines.append(line)
        used += len(line) + 1
    if truncated:
        lines.append(marker)
    lines.append(footer)
    return "\n".join(lines), sorted(exposed)


def _columns(mapping, table, live_schema=None):
    physical = (live_schema or mapping.schema).get_table(table)
    if not physical or physical.partition_error or physical.table_fqn != table:
        raise ValueError
    card = mapping.nodes.get("table:" + table, {}).get("payload", {})
    comments = {c["name"]: c.get("comment") for c in card.get("columns", [])}
    return [
        dict(
            name=c["name"],
            data_type=physical.column_types[c["name"]],
            comment=c.get("comment") or comments.get(c["name"]) or "",
        )
        for c in physical.columns
    ]


def _table(mapping, table, columns, live_schema=None):
    data = (live_schema or mapping.schema).get_table(table)
    if len(table.split(".")) != 3 or not mapping.datasets[table] or not columns:
        raise ValueError
    rows = [c for c in _columns(mapping, table, live_schema) if c["name"] in columns]
    if (
        len(rows) != len(columns)
        or not all(c["data_type"] for c in rows)
        or not set(data.partition_columns) <= columns
    ):
        raise ValueError
    return dict(table_fqn=table, columns=rows, partition_columns=list(data.partition_columns))


def _datasets(view, mapping, datasets, needed, joins, live_schema=None):
    result = {}
    for name in sorted(datasets):
        ref = "dataset:" + name
        data = mapping.payload(ref)
        table = mapping.table(name)
        physical = (live_schema or mapping.schema).get_table(table)
        if (
            ref not in mapping.datasets[table]
            or not physical
            or "table:" + table in view.get("quarantine", {})
        ):
            raise ValueError
        prefix = f"field:{name}."
        required = needed[name]
        declared = []
        for field in data.get("grain") or ():
            try:
                _, col = mapping.origin(name, field, record=False)
            except (KeyError, ValueError):
                continue
            if col in physical.column_names and prefix + field in mapping.mapped_fields(
                (table, col)
            ):
                declared.append(field)
        required.update(declared)
        keys = set(physical.partition_columns)
        for join in joins:
            if name in join["direction"]:
                side = join["direction"].index(name)
                keys.update(pair[side] for pair in join["keys"])
                if join["alignment"]:
                    keys.add(join["alignment"][side])
        for column in keys:
            mapped = {
                r[len(prefix) :]
                for r in mapping.mapped_fields((table, column))
                if r.startswith(prefix)
            }
            if len(mapped) != 1:
                raise ValueError
            required.update(mapped)
        fields = {}
        for field in sorted(required):
            _, column = mapping.origin(name, field)
            if prefix + field not in mapping.mapped_fields((table, column)):
                raise ValueError
            fields[field] = column
        grain = [fields[field] for field in declared]
        result[name] = dict(
            **_table(mapping, table, set(fields.values()), live_schema), fields=fields, grain=grain
        )
    return result


def _joins(view, mapping, datasets, model, live_schema=None):
    if len(datasets) == 1:
        return []
    paths = []
    for node in view["graph"]:
        ref = node["id"]
        if not ref.startswith("join:") or ref in view.get("quarantine", {}):
            continue
        join = node["payload"]
        if join.get("model") != model or join.get("is_default_join") is not True:
            continue
        left, right = join["from"], join["to"]
        if left not in datasets or right not in datasets:
            continue
        if join != mapping.payload(ref):
            raise ValueError
        scope = declared_join(
            view,
            mapping.table(left),
            mapping.table(right),
            model,
            live_schema=live_schema or mapping.schema,
        )
        if scope["ref"] != ref or scope["direction"] != [left, right]:
            raise ValueError
        paths.append(scope)
    # S09 supports direct joins from one fact, never an inferred transitive path.
    tables = {mapping.table(ds) for ds in datasets}
    if (
        len(paths) != len(tables) - 1
        or len({p["tables"][0] for p in paths}) != 1
        or {t for p in paths for t in p["tables"]} != tables
    ):
        raise ValueError
    return sorted(paths, key=lambda path: path["ref"])


def _validated_metrics(mapping, roots):
    """Verify the full business graph even when a formula directly names its leaves."""
    model = mapping.payload(min(roots))["model"]
    checked = {}
    visiting = set()

    def visit(ref):
        if ref in checked:
            return
        if ref in visiting or len(checked) + len(visiting) >= MAX_ITEMS:
            raise ValueError
        data = mapping.metric(ref)
        if data["model"] != model or data.get("metric_variants"):
            raise ValueError
        visiting.add(ref)
        for key in ("expression_dependencies", "depends_on_metrics"):
            for dep in data.get(key, []):
                visit(dep)
        visiting.remove(ref)
        checked[ref] = data

    for root in roots:
        visit(root)
    return checked


def _business(view, selected, question, dialect, live_schema=None):
    mapping = Mapping(view, selected, dialect, live_schema=live_schema)
    roots = {r for r in selected if r.startswith("metric:")}
    if not roots:
        raise ValueError
    datasets = set()
    metrics, bindings, segments, values = {}, {}, {}, {}
    checked = _validated_metrics(mapping, roots)
    per_metric_allowed = {ref: metric_bindings(ref, mapping.nodes, mapping.items) for ref in roots}
    allowed = set.intersection(*per_metric_allowed.values())
    needed = defaultdict(set)

    def require_fields(dataset, sql):
        for column in parse_one(sql, read=mapping.dialect).find_all(exp.Column):
            if column.table:
                raise ValueError
            needed[dataset].add(column.name)

    pending = sorted(roots)
    while pending:
        ref = pending.pop()
        if ref in metrics:
            continue
        data = checked[ref]
        expr = data["expression"]
        sql = next(
            (
                x["expression"]
                for x in expr.get("nonportable_dialects", [])
                if x["dialect"].lower() == mapping.dialect
            ),
            expr["sql"],
        )
        metrics[ref] = dict(
            **_pick(
                data,
                "dataset name unit required_filters supported_dimensions "
                "unsupported_dimensions dimension_roles expression_dependencies depends_on_metrics",
            ),
            expression=sql,
        )
        if data["scope"] == "derived":
            if not data["expression_dependencies"]:
                raise ValueError
            pending.extend(data["expression_dependencies"])
        else:
            datasets.add(data["dataset"])
            require_fields(data["dataset"], sql)
            for predicate in data.get("required_filters", []):
                require_fields(data["dataset"], predicate)
    for ref in sorted(selected - roots):
        data = mapping.payload(ref)
        datasets.add(data["dataset"])
        if data.get("filter_predicate"):
            require_fields(data["dataset"], data["filter_predicate"])
        if ref.startswith("segment:") and data["filter_predicate"]:
            segments[ref] = _pick(data, "dataset filter_predicate")
        elif ref in allowed:
            needed[data["dataset"]].update([data["field"], *data.get("composite_keys", [])])
            bindings[ref] = _pick(
                data, "dataset concept_ref field role_alias composite_keys filter_predicate"
            )
        else:
            raise ValueError
    if (
        not datasets
        or len(datasets) > 16
        or len({mapping.table(d) for d in datasets}) != len(datasets)
    ):
        raise ValueError
    text = question.casefold()
    table_columns = {
        mapping.table(ds): {
            col["name"]: (col.get("comment") or "").strip()
            for col in _columns(mapping, mapping.table(ds), live_schema)
        }
        for ds in datasets
    }

    def valid_binding_origins(ref):
        data = mapping.payload(ref)
        ds = data["dataset"]
        if ds not in datasets:
            return None
        table = mapping.table(ds)
        cols = table_columns[table]
        prefix = f"field:{ds}."
        keys = list(dict.fromkeys([data["field"], *(data.get("composite_keys") or ())]))
        origins = []
        for key in keys:
            try:
                origin = mapping.origin(ds, key, record=False)
            except (ValueError, KeyError):
                return None
            if (
                origin[0] != table
                or origin[1] not in cols
                or prefix + key not in mapping.mapped_fields(origin)
            ):
                return None
            origins.append(origin)
        return ds, keys, origins

    binding_origins = {}
    per_metric_by_origin = {}
    for root, metric_allowed in per_metric_allowed.items():
        by_origin = defaultdict(list)
        for ref in sorted(metric_allowed):
            if ref not in binding_origins:
                binding_origins[ref] = valid_binding_origins(ref)
            resolved = binding_origins[ref]
            if not resolved:
                continue
            _, _, origins = resolved
            for origin in origins:
                by_origin[origin].append(ref)
        per_metric_by_origin[root] = by_origin
    for ref in sorted(allowed):
        resolved = binding_origins.get(ref)
        if not resolved:
            continue
        ds, keys, origins = resolved
        if any(
            len(per_metric_by_origin[root][origin]) != 1 for root in roots for origin in origins
        ):
            continue
        data = mapping.payload(ref)
        code = binding_literal(mapping.nodes[ref])
        if code and contains_term(text, code.casefold()):
            needed[ds].add(data["field"])
            values[ref] = dict(dataset=ds, field=data["field"], code=code)
        # Only project a bound dimension explicitly mentioned by name/column/comment when
        # it is jointly allowed, unambiguous for every selected metric, and role-safe.
        if data.get("role_alias") and ref not in selected:
            continue
        cols = table_columns[mapping.table(ds)]
        if any(
            contains_term(text, label.casefold())
            for key, origin in zip(keys, origins, strict=True)
            for label in (
                key,
                origin[1],
                *([cols[origin[1]]] if len(cols.get(origin[1], "")) >= 2 else []),
            )
        ):
            needed[ds].update(keys)
    model = mapping.payload(min(roots))["model"]
    joins = _joins(view, mapping, datasets, model, live_schema)
    return dict(
        dialect=mapping.dialect,
        selected_refs=sorted(selected),
        metrics=metrics,
        datasets=_datasets(view, mapping, datasets, needed, joins, live_schema),
        bindings=bindings,
        segments=segments,
        join_proofs=joins,
        dimension_values=values,
    )


def semantic_context(hits):
    return [
        _pick(hit, "entity_ref entity_kind display_name description detail required_filters")
        for hit in hits
    ]


def queryable_tables(view, hits):
    requested = {hit["table_fqn"] for hit in hits}
    return {
        n["payload"]["table_fqn"]: n["payload"]
        for n in view["graph"]
        if n["zone"] == "B"
        and n["kind"] == "table"
        and n["id"] not in view["quarantine"]
        and n["payload"]["table_fqn"] in requested
        and n["id"] == "table:" + n["payload"]["table_fqn"]
        and n["payload"]["query_policy"] == "queryable"
    }


_LINEAGE_TARGET = (
    r"(?:任何|相关)?(?:(?:数据|字段|表级|列级|表|列)?的?)?"
    r"(?:(?:上下游|上游|下游)(?:的?血缘)?|血缘|流向|溯源|数据来源|来源表)(?:关系|信息|链路)?"
)
_NEGATED_LINEAGE_PREFIX = re.compile(
    r"(?:不(?:用|必|需要?|要|含|包括)?|无需|无须|别|禁止|免)\s*"
    r"(?:再|去)?(?:查(?:看|询)?|看|展示|显示|包含|展开|追踪|追溯|分析|提供)?\s*"
    + _LINEAGE_TARGET
    + rf"(?:\s*(?:和|与|及|、|或)\s*{_LINEAGE_TARGET})*"
)
_NEGATED_LINEAGE_TOPIC = re.compile(
    _LINEAGE_TARGET + r"\s*(?:不(?:用|必|需要?|要)?|无需|无须|别|免)\s*"
    r"(?:再|去)?(?:查(?:看|询)?|看|展示|显示|展开|追踪|追溯|分析|提供)?"
)


def _lineage_direction(question):
    negated = []

    def _drop(match):
        negated.append(match.group(0))
        return " "

    cleaned = _NEGATED_LINEAGE_PREFIX.sub(_drop, question)
    cleaned = _NEGATED_LINEAGE_TOPIC.sub(_drop, cleaned)
    negated_text = " ".join(negated)
    negated_up = any(word in negated_text for word in ("上下游", "上游", "数据来源", "溯源"))
    negated_down = any(word in negated_text for word in ("上下游", "下游", "流向"))
    upstream = not negated_up and any(
        word in cleaned for word in ("上游", "上下游", "数据来源", "来自哪", "溯源")
    )
    downstream = not negated_down and any(word in cleaned for word in ("下游", "流向"))
    if upstream and downstream:
        return "both"
    if upstream:
        return "upstream"
    if downstream:
        return "downstream"
    if "血缘" in cleaned:
        if negated_up and negated_down:
            return None
        if negated_down:
            return "upstream"
        if negated_up:
            return "downstream"
        return "both"
    return None


def metadata_context(session, view, hits, question, *, source_columns=None):
    """Only project B1 and resolved B2 endpoints from this authorized release."""
    tables = queryable_tables(view, hits)
    names = [hit["table_fqn"] for hit in hits[:MAX_METADATA_TABLES]]
    described, _ = metadata._describe(view, tables, names)
    terms = identifiers(question)
    direction = _lineage_direction(question)
    budget = (MAX_CHARS - 512) // max(1, len(names))
    rows = []
    for table in described["tables"]:
        name = table["table_fqn"]
        partitions = [
            c["name"] if isinstance(c, dict) else str(c)
            for c in (table.get("partition_columns") or ())
            if (isinstance(c, dict) and c.get("name")) or isinstance(c, str)
        ]
        row = dict(
            table_fqn=name,
            comment=(table["comment"] or "")[:512],
            partition_columns=partitions,
            columns=[],
            lineage=None,
            declared_coverage=view.get("coverage_index", {}).get(name, {}).get("declared_coverage"),
            truncated=False,
        )
        columns = sorted(table["columns"], key=lambda c: c["name"].casefold() not in terms)
        if source_columns is not None:
            allowed = source_columns.get(name, set())
            columns = [c for c in columns if c["name"] in allowed]
            row["partition_columns"] = [col for col in row["partition_columns"] if col in allowed]
        column = columns[0]["name"] if columns and columns[0]["name"].casefold() in terms else None
        lineage = None
        if direction:
            try:
                lineage = published_lineage.trace(
                    session,
                    view,
                    dict(
                        table_fqn=name,
                        column_name=column,
                        direction=direction,
                        depth=1,
                        include_etl_sql=False,
                    ),
                )
            except (ValueError, KeyError, TypeError):
                row["lineage_status"] = "当前发布无可核验血缘"
        if lineage is not None:
            row["lineage"] = []
            row["truncated"] = lineage["truncated"]
            edge_budget = budget // 3
            for edge in lineage["edges"]:
                projected = _pick(
                    edge, "source_table_fqn target_table_fqn source_column target_column"
                )
                edge_budget -= len(json.dumps(projected, ensure_ascii=False)) + 2
                if edge_budget < 0:
                    row["truncated"] = True
                    break
                row["lineage"].append(projected)
        remaining = budget - len(json.dumps(row, ensure_ascii=False))
        if remaining < 0:
            row = dict(table_fqn=name, truncated=True)
        else:
            for col in columns:
                item = _pick(col, "name data_type comment")
                item["comment"] = (item["comment"] or "")[:512]
                remaining -= len(json.dumps(item, ensure_ascii=False)) + 2
                if remaining < 0:
                    row["truncated"] = True
                    break
                row["columns"].append(item)
        rows.append(row)
    return dict(batch_id=view["b_version"], tables=rows)


def sql_context(view, selected_refs, question, dialect=None, live_schema=None):
    """A partial projection cannot establish permission. Discard it atomically."""
    try:
        if scope := physical_scope(question):
            mapping = Mapping(view, dialect=dialect, live_schema=live_schema)
            table = scope["table"]
            if (
                selected_refs
                or "table:" + table in view.get("quarantine", {})
                or not all(mapping.mapped_fields((table, c)) for c in scope["columns"])
            ):
                return None
            context = dict(
                dialect=mapping.dialect,
                physical_check=_table(mapping, table, set(scope["columns"]), live_schema),
            )
        else:
            context = _business(view, set(selected_refs or ()), question, dialect, live_schema)
        if len(json.dumps(context, ensure_ascii=False, allow_nan=False)) > MAX_CHARS:
            return None
        pending = [context]
        count = 0
        while pending:
            item = pending.pop()
            if isinstance(item, (list, dict)):
                count += len(item)
                if count > MAX_ITEMS:
                    return None
                pending.extend(item.values() if isinstance(item, dict) else item)
        return context
    except (
        SqlglotError,
        AttributeError,
        KeyError,
        IndexError,
        TypeError,
        ValueError,
        RecursionError,
    ):
        return None
