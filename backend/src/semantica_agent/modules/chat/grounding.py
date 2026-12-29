"""Project only the selected, release-local execution evidence into the runner."""

import json
import re
from collections import defaultdict

from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from semantica_agent.modules.builds.dimensions import binding_literal
from semantica_agent.modules.mcp import metadata
from semantica_agent.modules.mcp.evidence import effective_grain, metric_bindings
from semantica_agent.modules.query.grain import _proof
from semantica_agent.modules.query.mapping import Mapping
from semantica_agent.modules.query.targets import physical_scope
from semantica_agent.modules.retrieval.postgres import contains_term, identifiers
from semantica_agent.modules.warehouse import published_lineage

MAX_CHARS = 24576
MAX_ITEMS = 256
MAX_METADATA_TABLES = 5


def _pick(data, keys):
    return {key: data[key] for key in keys.split() if key in data}


def _table(mapping, table, columns):
    data = mapping.nodes["table:" + table]["payload"]
    if len(table.split(".")) != 3 or not mapping.datasets[table] or not columns:
        raise ValueError
    rows = [_pick(c, "name data_type comment") for c in data["columns"] if c["name"] in columns]
    if (
        len(rows) != len(columns)
        or not all(c["data_type"] for c in rows)
        or not set(data["partition_columns"]) <= columns
    ):
        raise ValueError
    return dict(table_fqn=table, columns=rows, partition_columns=data["partition_columns"])


def _datasets(view, mapping, datasets, needed, joins):
    result = {}
    for name in sorted(datasets):
        ref = "dataset:" + name
        data = mapping.payload(ref)
        table = mapping.table(name)
        if ref not in mapping.datasets[table] or not data["grain"]:
            raise ValueError
        prefix = f"field:{name}."
        required = needed[name]
        required.update(data["grain"])
        node = mapping.nodes["table:" + table]
        physical = node["payload"]
        if physical["table_fqn"] != table:
            raise ValueError
        keys = set(physical["partition_columns"])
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
        grain = [fields[field] for field in data["grain"]]
        effective = set(effective_grain(view, node))
        if not effective or set(grain) != effective:
            raise ValueError
        result[name] = dict(
            **_table(mapping, table, set(fields.values())), fields=fields, grain=grain
        )
    return result


def _joins(view, mapping, datasets, sources, model):
    if len(datasets) == 1:
        return []
    proofs = []
    for ref in sorted(sources & view.get("join_proofs", {}).keys()):
        join = mapping.payload(ref)
        left, right = join["from"], join["to"]
        if left not in datasets or right not in datasets:
            continue
        scope = _proof(view, mapping.table(left), mapping.table(right), model)
        if scope["ref"] != ref:
            raise ValueError
        proofs.append(_pick(scope, "ref direction tables keys alignment cardinality"))
    # S09 supports direct joins from one fact, never an inferred transitive path.
    tables = {mapping.table(ds) for ds in datasets}
    if (
        len(proofs) != len(tables) - 1
        or len({p["tables"][0] for p in proofs}) != 1
        or {t for p in proofs for t in p["tables"]} != tables
    ):
        raise ValueError
    return proofs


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


def _business(view, selected, question, dialect):
    mapping = Mapping(view, selected, dialect)
    roots = {r for r in selected if r.startswith("metric:")}
    if not roots:
        raise ValueError
    datasets, sources = set(), set()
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
        sources.update(mapping.items[ref]["sources"])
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
        sources.update(mapping.items[ref]["sources"])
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
            for col in mapping.nodes["table:" + mapping.table(ds)]["payload"]["columns"]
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
    joins = _joins(view, mapping, datasets, sources, model)
    return dict(
        dialect=mapping.dialect,
        selected_refs=sorted(selected),
        metrics=metrics,
        datasets=_datasets(view, mapping, datasets, needed, joins),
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
    _LINEAGE_TARGET
    + r"\s*(?:不(?:用|必|需要?|要)?|无需|无须|别|免)\s*"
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
    upstream = (
        not negated_up
        and any(word in cleaned for word in ("上游", "上下游", "数据来源", "来自哪", "溯源"))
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


def sql_context(view, selected_refs, question, dialect=None):
    """A partial projection cannot establish permission. Discard it atomically."""
    try:
        if scope := physical_scope(question):
            mapping = Mapping(view, dialect=dialect)
            table = scope["table"]
            if selected_refs or not all(
                mapping.mapped_fields((table, c)) for c in scope["columns"]
            ):
                return None
            context = dict(
                dialect=mapping.dialect,
                physical_check=_table(mapping, table, set(scope["columns"])),
            )
        else:
            context = _business(view, set(selected_refs or ()), question, dialect)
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
