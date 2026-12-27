"""Read-only B3 projections. No feature participates in the stored S05 hashes."""

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.optimizer.scope import Scope, build_scope

WARNING = "目标表已预聚合，禁止在在线指标中重复套用上游聚合或过滤条件。"


@dataclass
class LineageFeatures:
    feature_version: str = "b3-feat-v1"
    group_by_columns: list[str] = field(default_factory=list)
    aggregations: list[dict] = field(default_factory=list)
    where_predicates: list[str] = field(default_factory=list)
    having_predicates: list[str] = field(default_factory=list)
    join_keys: list[str] = field(default_factory=list)
    case_when_branches: list[str] = field(default_factory=list)
    is_pre_aggregated: bool = False
    pre_aggregated_metrics: list[str] = field(default_factory=list)
    anti_double_agg_warnings: list[str] = field(default_factory=list)
    metric_functions: dict[str, str] = field(default_factory=dict)
    incomplete: bool = False


def _name(value):
    return value.casefold() if re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]{0,127}", value) else "?"


def _column(node):
    return ".".join(_name(part.name) for part in node.parts)


def _columns(node):
    return list(dict.fromkeys(_column(c) for c in node.find_all(exp.Column)))


def _condition(node):
    # Never serialize arbitrary AST values, comments, UDF names or literal text.
    if isinstance(node, exp.Column):
        return _column(node)
    children = [_condition(child) for child in node.iter_expressions()]
    return node.key + "(" + ", ".join(children) + ")" if children else "?"


def _collect(
    features,
    tree,
    target,
    *,
    task_output=None,
    seen_plain=None,
    target_columns=None,
    implicit_state=None,
):
    target_cols = None
    implicit_insert = False
    if isinstance(tree, (exp.Insert, exp.Create)):
        dest = tree.this
        if isinstance(dest, exp.Schema):
            target_cols = [_name(c.name) for c in dest.expressions]
            dest = dest.this
        elif isinstance(tree, exp.Insert):
            implicit_insert = True
            if target_columns is not None:
                target_cols = list(target_columns)
        if not isinstance(dest, exp.Table):
            features.incomplete = True
            return
        name = ".".join(p.name for p in dest.parts).casefold()
        if target and not (target == name or target.endswith("." + name)):
            return
        query = tree.expression
        if tree.args.get("with_") and isinstance(query, exp.Query):
            outer = tree.args["with_"].copy()
            if inner := query.args.get("with_"):
                outer.set("expressions", [*outer.expressions, *inner.expressions])
            query.set("with_", outer)
        tree = query
    elif target:
        if task_output is not None:
            out = task_output.casefold()
            if not out:
                features.incomplete = True
                return
            if not (target == out or target.endswith("." + out)):
                return
    if not isinstance(tree, exp.Query) or not (root := build_scope(tree)):
        features.incomplete = True
        return
    seen = {}
    root_plain = set()
    has_root_plain = False

    def visit(scope):
        if scope in seen:
            return seen[scope]
        query = scope.expression
        outputs = {}
        seen[scope] = (False, outputs)
        if not isinstance(query, exp.Select):
            features.incomplete = True
            branches = [visit(s) for s in scope.set_operation_scopes]
            return any(a for a, _ in branches), outputs
        sources = {
            alias.casefold(): visit(source)
            for alias, (_, source) in scope.selected_sources.items()
            if isinstance(source, Scope)
        }
        names = scope.outer_columns
        if scope is root and target_cols is not None:
            if (
                len(target_cols) != len(query.expressions)
                or len(set(target_cols)) != len(target_cols)
                or "?" in target_cols
                or any(p.is_star for p in query.expressions)
            ):
                features.incomplete = True
                return any(p.find(exp.AggFunc) for p in query.expressions), outputs
            names = target_cols
        inherited = any(a for a, _ in sources.values())
        aggregated = inherited
        if group := query.args.get("group"):
            features.group_by_columns.extend(_columns(group))
            aggregated = True
        for i, projection in enumerate(query.expressions):
            if projection.is_star and (inherited or scope is root):
                features.incomplete = True
            value = projection.unalias()
            origins = []
            if projection.find(exp.Subquery) or not isinstance(
                value, (exp.Column, exp.Star, exp.Literal, exp.AggFunc)
            ):
                features.incomplete = True
            for agg in projection.find_all(exp.AggFunc):
                if agg.find_ancestor(exp.Window) or agg.find_ancestor(exp.Select) is not query:
                    continue
                distinct = isinstance(agg.this, exp.Distinct)
                function = agg.key.upper()
                features.aggregations.append(
                    dict(function=function, columns=_columns(agg), distinct=distinct)
                )
                origins.append(function + ("_DISTINCT" if distinct else ""))
                aggregated = True
                arg = agg.this
                if distinct and len(arg.expressions) == 1:
                    arg = arg.expressions[0]
                bare = isinstance(arg, exp.Column) and not arg.is_star
                count_star = isinstance(agg, exp.Count) and isinstance(agg.this, exp.Star)
                if value is not agg or agg.expressions or not (bare or count_star):
                    features.incomplete = True
            for col in projection.find_all(exp.Column):
                for alias, (_, mapping) in sources.items():
                    if col.table and alias != col.table.casefold():
                        continue
                    if origin := mapping.get(col.name.casefold()):
                        origins.append(origin)
                        if value is not col:
                            features.incomplete = True
            alias = _name(names[i] if i < len(names) else projection.alias_or_name)
            if origins:
                if alias == "?" or alias in outputs or len(origins) != 1:
                    features.incomplete = True
                outputs[alias] = origins[0]
            elif scope is root:
                nonlocal has_root_plain
                has_root_plain = True
                if alias != "?":
                    root_plain.add(alias)
        for key, output in [
            ("where", features.where_predicates),
            ("having", features.having_predicates),
        ]:
            if clause := query.args.get(key):
                output.append(_condition(clause.this))
        for join in query.args.get("joins", []):
            if on := join.args.get("on"):
                for eq in on.find_all(exp.EQ):
                    if isinstance(eq.left, exp.Column) and isinstance(eq.right, exp.Column):
                        features.join_keys.append(f"{_column(eq.left)} = {_column(eq.right)}")
        for case in query.find_all(exp.Case):
            if case.find_ancestor(exp.Select) is query:
                features.case_when_branches.extend(
                    _condition(branch.this) for branch in case.args["ifs"]
                )
        seen[scope] = aggregated, outputs
        return seen[scope]

    aggregated, outputs = visit(root)
    features.is_pre_aggregated |= aggregated
    if seen_plain is None:
        seen_plain = set()
    if implicit_state is None:
        implicit_state = {"stmts": 0, "implicit_plain": False, "has_agg_prior": False}
    implicit_state["stmts"] += 1
    unresolved_implicit = implicit_insert and target_columns is None
    if unresolved_implicit and has_root_plain and implicit_state["has_agg_prior"]:
        features.incomplete = True
    if outputs and implicit_state["implicit_plain"]:
        features.incomplete = True
    for name, function in outputs.items():
        if name in seen_plain or name in root_plain:
            features.incomplete = True
        if features.metric_functions.get(name, function) != function:
            features.incomplete = True
        features.metric_functions[name] = function
    for name in root_plain:
        if name in features.metric_functions:
            features.incomplete = True
        seen_plain.add(name)
    if outputs:
        implicit_state["has_agg_prior"] = True
    if unresolved_implicit and has_root_plain:
        implicit_state["implicit_plain"] = True
    features.pre_aggregated_metrics = list(features.metric_functions)


_TASK_HEADER = re.compile(r"(?m)^-- \[([^\n\]]+)\] task=(\S+) v(\S+)[^\n]*\n")


def _split_blocks(redacted_sql: str):
    matches = list(_TASK_HEADER.finditer(redacted_sql))
    if not matches:
        yield None, redacted_sql
        return
    if matches[0].start() > 0:
        yield None, redacted_sql[: matches[0].start()]
    for idx, match in enumerate(matches):
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(redacted_sql)
        yield (match.group(1), match.group(2), match.group(3)), redacted_sql[match.end() : end]


def extract_features(
    redacted_sql: str,
    *,
    target_table: str | None = None,
    dialect="spark",
    task_targets: dict[tuple[str, str, str], set[str]] | None = None,
    target_columns: list[str] | None = None,
) -> LineageFeatures:
    """Read individual statements or the delimited blocks from render_task_sql."""
    result = LineageFeatures()
    seen_plain: set[str] = set()
    implicit_state = {"stmts": 0, "implicit_plain": False, "has_agg_prior": False}
    target = target_table.casefold() if target_table else None
    ordered_cols = [_name(c) for c in target_columns] if target_columns is not None else None
    for header, block in _split_blocks(redacted_sql):
        if not block.strip():
            continue
        if len(block) > 262144 or not re.match(r"(?is)^\s*(select|with|insert|create)\b", block):
            result.incomplete = True
            continue
        task_output: str | None = None
        if task_targets is not None and header is not None:
            outs = task_targets.get(header)
            if outs is None or not outs:
                task_output = ""
            elif target and any(target == o or target.endswith("." + o) for o in outs):
                task_output = target
            else:
                task_output = next(iter(outs))
        try:
            for tree in sqlglot.parse(block, read=dialect.lower()):
                if tree is not None:
                    _collect(
                        result,
                        tree,
                        target,
                        task_output=task_output,
                        seen_plain=seen_plain,
                        target_columns=ordered_cols,
                        implicit_state=implicit_state,
                    )
        except (SqlglotError, ValueError, RecursionError, KeyError, AttributeError):
            result.incomplete = True
    if result.is_pre_aggregated:
        result.anti_double_agg_warnings.append(WARNING)
    return result


def published_features(session, view, names):
    """Use the same manifest and bundle checks as published lineage traversal."""
    from sqlalchemy import select

    from ..semantics.validator import StrictYamlError
    from .models import ZoneBTableSnapshot
    from .published_lineage import _catalog, verify_bundle

    result = {}
    if not names:
        return result
    errors = (ValueError, TypeError, KeyError, AttributeError, StrictYamlError)
    try:
        catalog = _catalog(session, view)
    except errors:
        return {}
    snapshots = session.scalars(
        select(ZoneBTableSnapshot).where(
            ZoneBTableSnapshot.project_id == view["project_id"],
            ZoneBTableSnapshot.batch_id == view["b_version"],
            ZoneBTableSnapshot.table_fqn.in_(names),
        )
    )
    for row in snapshots:
        name = row.table_fqn
        try:
            from ..semantics.validator import load_strict_yaml

            columns, edges, tasks, sql = verify_bundle(row, catalog[name])
            schema_doc = load_strict_yaml(row.b1_ossie_yaml)
            ordered_columns = [c["name"] for c in schema_doc["columns"]]
            by_key: dict[str, set[str]] = {}
            for edge in edges:
                tkey = edge.get("task_identity_key")
                tfqn = edge.get("target_table_fqn")
                if tkey and tfqn:
                    by_key.setdefault(tkey, set()).add(tfqn.casefold())
            task_targets: dict[tuple[str, str, str], set[str]] = {}
            for tid, task in tasks.items():
                hdr = (
                    f"{task.get('source_system', '')}:{task.get('source_project_name', '')}",
                    str(task.get("task_id", "")),
                    str(task.get("version_id", "")),
                )
                task_targets.setdefault(hdr, set()).update(by_key.get(tid, ()))
            features = extract_features(
                sql,
                target_table=name,
                task_targets=task_targets,
                target_columns=ordered_columns,
            )
            if (tasks and not sql.strip()) or any(
                t["parse_status"] != "parsed" for t in tasks.values()
            ):
                features.incomplete = True
            result[name] = (features, columns)
        except errors:
            continue
    return result


def snapshot_features(table):
    return extract_features(table.b3_etl_sql, target_table=table.table_fqn)
