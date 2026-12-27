"""Compare complete output expressions and mandatory predicates, never rendered substrings."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

import sqlglot
from sqlglot import exp

from .partitions import is_plain_date_cast


def _shape(node, column):
    if isinstance(node, list):
        return tuple(_shape(x, column) for x in node)
    if not isinstance(node, exp.Expression):
        return node
    if isinstance(node, (exp.Column, exp.Agg)):
        return column(node)
    if isinstance(node, exp.Paren):
        return _shape(node.this, column)
    return (
        node.key,
        tuple((k, _shape(v, column)) for k, v in sorted(node.args.items()) if v is not None),
    )


def _atoms(node):
    node = node.unnest()
    if isinstance(node, exp.And):
        yield from _atoms(node.this)
        yield from _atoms(node.expression)
    else:
        yield node


def _date(node):
    node = node.unnest()
    is_cast = False
    if is_plain_date_cast(node):
        is_cast = True
        node = node.this.unnest()
    if not isinstance(node, exp.Literal) or not re.fullmatch(
        r"[0-9]{4}(?:[0-9]{4}|-[0-9]{2}-[0-9]{2})", node.this
    ):
        raise ValueError("必选日期须为明确的日历日期")
    if not node.is_string:
        inner = "int"
    elif "-" in node.this:
        inner = "iso_str"
    else:
        inner = "compact_str"
    kind = f"date_cast:{inner}" if is_cast else inner
    return date.fromisoformat(node.this), kind


@dataclass(frozen=True)
class WindowWitness:
    period: tuple[date, date]
    repr_kind: str
    predicate_ids: frozenset[int]


def _window(where, origin, columns):
    # Review._resolve guarantees one physical scan per table. Use only its
    # own WHERE and resolved columns, never expanded projections or JOIN ON.
    def matches(node):
        return isinstance(node, exp.Column) and columns.get(id(node)) == origin

    bounds = {}
    kinds = {}
    predicates = set()
    for term in _atoms(where.this):
        cols = list(term.find_all(exp.Column))
        if not any(matches(c) for c in cols):
            continue
        if not all(matches(c) for c in cols):
            raise ValueError("日期窗口不得混入其他列")
        if isinstance(term, exp.Between) and matches(term.this.unnest()):
            parsed = {k: _date(term.args[k]) for k in ("low", "high")}
            parts = {k: parsed[k][0] for k in parsed}
            part_kinds = {k: parsed[k][1] for k in parsed}
        elif isinstance(term, (exp.EQ, exp.GTE, exp.LTE)):
            left, right = term.this.unnest(), term.expression.unnest()
            normal = matches(left)
            if not normal and not matches(right):
                raise ValueError("日期窗口须直接比较日期列")
            value, kind = _date(right if normal else left)
            if isinstance(term, exp.EQ):
                parts = {"low": value, "high": value}
                part_kinds = {"low": kind, "high": kind}
            else:
                side = "low" if normal == isinstance(term, exp.GTE) else "high"
                parts = {side: value}
                part_kinds = {side: kind}
        else:
            raise ValueError("日期窗口须为闭区间")
        if bounds.keys() & parts.keys():
            raise ValueError("日期窗口存在重复边界")
        bounds.update(parts)
        kinds.update(part_kinds)
        predicates.add(id(term))
    if len(bounds) != 2 or bounds["low"] > bounds["high"]:
        raise ValueError("缺少同一数据集的必选筛选或日期范围无效")
    if kinds["low"] != kinds["high"]:
        raise ValueError("日期窗口上下界格式须一致")
    return WindowWitness((bounds["low"], bounds["high"]), kinds["low"], frozenset(predicates))


class Review:
    """Only follow FROM/JOIN inputs which contribute to the final result."""

    def __init__(self, tree, analysis, mapping, dialect):
        self.mapping = mapping
        self.analysis = analysis
        self.dialect = dialect.lower()
        self.scans = {}
        self.optional = set()
        self.aliases = {}
        self.queries = []
        self.expansions = 0
        self._resolve(tree, {})
        if len(self.queries) != len(list(tree.find_all(exp.Select))):
            raise ValueError("不能以无关子查询证明口径")
        self.tree = tree
        self.period = None
        self.period_repr = None
        self.proved = set()
        self.hits = set()

    def _resolve(self, query, outer, optional=False):
        if id(query) in self.aliases:
            raise ValueError("口径来源不可重复引用")
        self.queries.append(query)
        if query.args.get("distinct") or (query.parent and query.args.get("limit")):
            raise ValueError("无法核验去重或提前截断后的口径")
        ctes = {**outer, **{cte.alias.casefold(): cte.this for cte in query.ctes}}
        projected = {}
        for source in (query.args["from_"].this, *(j.this for j in query.args.get("joins", []))):
            if isinstance(source, exp.Table) and source.catalog:
                table = ".".join([source.catalog, source.db, source.name]).casefold()
                if table in self.scans:
                    raise ValueError("无法核验同表多个扫描的口径")
                self.scans[table] = query
                if optional:
                    self.optional.add(table)
            else:
                sub = (
                    source.this
                    if isinstance(source, exp.Subquery)
                    else ctes[source.name.casefold()]
                )
                left = isinstance(source.parent, exp.Join) and source.parent.side == "LEFT"
                self._resolve(sub, ctes, optional or left)
                projected[source.alias_or_name.casefold()] = {
                    p.alias_or_name.casefold(): p.unalias() for p in sub.expressions
                }
        self.aliases[id(query)] = projected

    def _actual(self, column):
        if isinstance(column, exp.Agg):
            raise ValueError("查询不能直接使用逻辑 AGG")
        origin = self.analysis.columns.get(id(column))
        if origin:
            return ("field", origin)
        projected = self.aliases[id(column.find_ancestor(exp.Select))]
        options = [
            items[column.name.casefold()]
            for alias, items in projected.items()
            if (not column.table or column.table.casefold() == alias)
            and column.name.casefold() in items
        ]
        if len(options) != 1:
            raise ValueError("无法追溯派生结果")
        # A linear chain of CTEs can expand exponentially when aliases are reused.
        self.expansions += 1
        if self.expansions > 4096:
            raise ValueError("口径表达式展开过大")
        return _shape(options[0], self._actual)

    def _logical(self, dataset, node):
        if isinstance(node, exp.Agg) or node.table:
            raise ValueError("逻辑字段不能跨数据集")
        return ("field", self.mapping.origin(dataset, node.name))

    def filters(self, dataset, predicate, evidence, *, selection=False):
        table = self.mapping.table(dataset)
        if selection and table.casefold() in self.optional:
            raise ValueError("左关联右侧预筛选不能证明整体切片")
        where = self.scans[table.casefold()].args.get("where")
        if not where:
            raise ValueError("缺少必选筛选")
        expected = sqlglot.parse_one(predicate, read=self.dialect)

        def logical(c):
            return self._logical(dataset, c)

        for condition in _atoms(expected):
            if isinstance(condition, exp.Between) and all(
                isinstance(condition.args[k], exp.Placeholder) for k in ("low", "high")
            ):
                column = condition.this.unnest()
                if not isinstance(column, exp.Column):
                    raise ValueError("日期窗口须使用直接映射列")
                _, origin = logical(column)
                witness = _window(where, origin, self.analysis.columns)
                if self.period and (
                    witness.period != self.period or witness.repr_kind != self.period_repr
                ):
                    raise ValueError("口径时间窗口不一致")
                self.period = witness.period
                self.period_repr = witness.repr_kind
                self.proved.update(witness.predicate_ids)
                continue
            for actual in _atoms(where.this):
                if _shape(condition, logical) == _shape(actual, self._actual):
                    break
            else:
                raise ValueError("缺少同一数据集的必选筛选")
            self.proved.add(id(actual))
        self.hits.add(evidence)
        return {logical(column) for column in expected.find_all(exp.Column)}

    def _derived(self, data, expression):
        formulas = {}
        for ref in data["expression_dependencies"]:
            source = self.mapping.metric(ref)
            key = source["dataset"], source["name"]
            if key in formulas or source["scope"] != "dataset":
                raise ValueError("派生指标来源不唯一或无法展开")
            formulas[key] = self.formula(ref)
        used = set()

        def expand(node):
            if not isinstance(node, exp.Agg) or not isinstance(node.this, exp.Column):
                raise ValueError("派生指标须显式引用 AGG")
            if len(node.this.parts) != 2:
                raise ValueError("AGG 必须限定数据集")
            key = data["model"] + "." + node.this.table, node.this.name
            used.add(key)
            return formulas[key]

        result = _shape(expression, expand)
        if used != formulas.keys():
            raise ValueError("派生指标未覆盖依赖")
        return result

    def formula(self, ref):
        data = self.mapping.metric(ref)
        if data.get("metric_variants"):
            raise ValueError("需先明确指标变体")
        expr = data["expression"]
        sql = next(
            (
                x["expression"]
                for x in expr.get("nonportable_dialects", [])
                if x["dialect"].lower() == self.dialect
            ),
            expr["sql"],
        )
        expression = sqlglot.parse_one(sql, read=self.dialect)
        if data["scope"] == "derived":
            pending = list(data["depends_on_metrics"])
            seen = set()
            while pending:
                dependency = pending.pop()
                if dependency not in seen:
                    seen.add(dependency)
                    source = self.mapping.metric(dependency)
                    if source["model"] != data["model"]:
                        raise ValueError("业务依赖跨模型")
                    pending.extend(source.get("depends_on_metrics", []))
            return self._derived(data, expression)
        dataset = data["dataset"]
        for i, predicate in enumerate(data.get("required_filters", [])):
            self.filters(dataset, predicate, f"{ref}.required_filters[{i}]")
        return _shape(expression, lambda c: self._logical(dataset, c))

    def _dimensions(self):
        grouped = set()
        filtered = set()
        for query in self.queries:
            if query.args.get("having"):
                raise ValueError("无法证明聚合后筛选")
            if group := query.args.get("group"):
                for key in group.expressions:
                    grouped.add(_shape(key, self._actual))
            if where := query.args.get("where"):
                for term in _atoms(where.this):
                    if id(term) in self.proved or self.analysis.is_pure_partition_term(query, term):
                        continue
                    filtered.update(self._actual(c) for c in term.find_all(exp.Column))
        return grouped, filtered

    def _bindings(self, metric):
        data = self.mapping.payload(metric)
        # Derived metrics inherit physical bindings from the approved atomic sources.
        sources = set(self.mapping.items[metric]["sources"])
        for dependency in data.get("expression_dependencies", []):
            sources.update(self._bindings(dependency))
        supported = set(data.get("supported_dimensions", []))
        supported.difference_update(data.get("unsupported_dimensions", []))
        for ref in sources:
            if not ref.startswith("binding:") or ref not in self.mapping.items:
                continue
            binding = self.mapping.items[ref]["payload"]
            concept = binding["concept_ref"]
            role = data.get("dimension_roles", {}).get(concept)
            if concept in supported and (not role or role == binding.get("role_alias", "default")):
                yield ref

    def _origins(self, ref):
        data = self.mapping.items[ref]["payload"]
        keys = data.get("composite_keys") or [data["field"]]
        origins = {
            ("field", self.mapping.origin(data["dataset"], key, record=False)) for key in keys
        }
        if len(origins) != len(keys):
            raise ValueError("复合键物理列不能重复")
        return origins

    def check(self, refs):
        metrics = {ref for ref in refs if ref.startswith("metric:")}
        expected = {self.formula(ref) for ref in metrics}
        actual = {_shape(x.unalias(), self._actual) for x in self.tree.expressions}
        selected = set()
        proved_fields = {}
        for ref in refs - metrics:
            if not ref.startswith(("segment:", "binding:")):
                raise ValueError("所选口径类型不可执行")
            data = self.mapping.payload(ref)
            if ref.startswith("binding:"):
                selected.add(ref)
            if ref.startswith("segment:") or data.get("filter_predicate"):
                proved_fields[ref] = self.filters(
                    data["dataset"],
                    data["filter_predicate"],
                    ref + ".filter_predicate",
                    selection=True,
                )
        grouped, filtered = self._dimensions()
        dimensions = grouped | filtered
        visible = dimensions | actual
        for ref in selected:
            # A selected binding can itself prove a dimension through its required
            # predicate. Only count fields used by that binding, never a segment.
            if not self._origins(ref) <= visible | proved_fields.get(ref, set()):
                raise ValueError("查询未使用选定维度")
        # A role-only query has no metric from which to inherit other dimensions.
        for metric in metrics or {None}:
            allowed = set(self._bindings(metric)) if metric else selected
            if not selected <= allowed:
                raise ValueError("指标不支持所选维度或角色")
            if not dimensions:
                continue
            # Keep all matching bindings so ambiguity cannot depend on iteration order.
            by_origin = defaultdict(list)
            for ref in allowed:
                keys = self._origins(ref)
                for origin in keys:
                    by_origin[origin].append((ref, keys))
            for origin in dimensions:
                matches = by_origin[origin]
                if len(matches) != 1:
                    raise ValueError("维度未绑定、角色不匹配或有歧义")
                ref, keys = matches[0]
                binding = self.mapping.payload(ref)
                if binding.get("role_alias") and ref not in selected:
                    raise ValueError("须明确选择分组角色")
                if not keys <= (grouped if origin in grouped else filtered):
                    raise ValueError("复合维度缺少完整键")
                if predicate := binding.get("filter_predicate"):
                    self.filters(
                        binding["dataset"], predicate, ref + ".filter_predicate", selection=True
                    )
        if metrics and expected != actual - grouped:
            raise ValueError("输出表达式与选定指标不匹配")
