"""Compare complete output expressions and mandatory predicates, never rendered substrings."""

import re
from datetime import date

import sqlglot
from sqlglot import exp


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
    if isinstance(node, exp.Cast) and node.to.this.name == "DATE":
        node = node.this
    if not isinstance(node, exp.Literal) or not re.fullmatch(
        r"[0-9]{4}(?:[0-9]{4}|-[0-9]{2}-[0-9]{2})", node.this
    ):
        raise ValueError("必选日期须为明确的日历日期")
    return date.fromisoformat(node.this)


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
        self.proved = set()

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

    def filters(self, dataset, predicate, *, selection=False):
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
            for actual in _atoms(where.this):
                if (
                    isinstance(condition, exp.Between)
                    and all(isinstance(condition.args[k], exp.Placeholder) for k in ("low", "high"))
                    and isinstance(actual, exp.Between)
                    and _shape(condition.this, logical) == _shape(actual.this, self._actual)
                ):
                    bounds = _date(actual.args["low"]), _date(actual.args["high"])
                    if bounds[0] > bounds[1] or self.period and bounds != self.period:
                        raise ValueError("日期范围无效或口径时间窗口不一致")
                    self.period = bounds
                    break
                if _shape(condition, logical) == _shape(actual, self._actual):
                    break
            else:
                raise ValueError("缺少同一数据集的必选筛选")
            self.proved.add(id(actual))

    def _derived(self, data, expression):
        formulas = {}
        for ref in data["depends_on_metrics"]:
            source = self.mapping.payload(ref)
            key = source["dataset"], ref.split("__", 1)[-1]
            if key in formulas or source["scope"] != "dataset":
                raise ValueError("派生指标来源不唯一或无法展开")
            formulas[key] = self.formula(ref)
        used = set()

        def expand(node):
            if not isinstance(node, exp.Agg) or not isinstance(node.this, exp.Column):
                raise ValueError("派生指标须显式引用 AGG")
            key = node.this.table, node.this.name
            used.add(key)
            return formulas[key]

        result = _shape(expression, expand)
        if used != formulas.keys():
            raise ValueError("派生指标未覆盖依赖")
        return result

    def formula(self, ref):
        data = self.mapping.payload(ref)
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
            return self._derived(data, expression)
        dataset = data["dataset"]
        for predicate in data.get("required_filters", []):
            self.filters(dataset, predicate)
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
                    if id(term) not in self.proved:
                        filtered.update(self._actual(c) for c in term.find_all(exp.Column))
        return grouped, filtered

    def _bindings(self, metric):
        data = self.mapping.payload(metric)
        # Derived metrics inherit physical bindings from the approved atomic sources.
        sources = set(self.mapping.items[metric]["sources"])
        for dependency in data.get("depends_on_metrics", []):
            sources.update(self._bindings(dependency))
        for ref in sources:
            if not ref.startswith("binding:") or ref not in self.mapping.items:
                continue
            binding = self.mapping.items[ref]["payload"]
            concept = binding["concept_ref"]
            role = data.get("dimension_roles", {}).get(concept)
            if (
                concept in data.get("supported_dimensions", [])
                and concept not in data.get("unsupported_dimensions", [])
                and (not role or role == binding.get("role_alias", "default"))
            ):
                yield ref

    def _origin(self, ref):
        data = self.mapping.items[ref]["payload"]
        return "field", self.mapping.origin(data["dataset"], data["field"], record=False)

    def check(self, refs):
        metrics = {ref for ref in refs if ref.startswith("metric:")}
        expected = {self.formula(ref) for ref in metrics}
        actual = {_shape(x.unalias(), self._actual) for x in self.tree.expressions}
        selected = set()
        for ref in refs - metrics:
            if not ref.startswith(("segment:", "binding:")):
                raise ValueError("所选口径类型不可执行")
            data = self.mapping.payload(ref)
            if ref.startswith("binding:"):
                selected.add(ref)
            if ref.startswith("segment:") or data.get("filter_predicate"):
                self.filters(data["dataset"], data["filter_predicate"], selection=True)
        grouped, filtered = self._dimensions()
        for ref in selected:
            if (
                not self.mapping.payload(ref).get("filter_predicate")
                and self._origin(ref) not in grouped | filtered | actual
            ):
                raise ValueError("查询未使用选定维度")
        for metric in metrics:
            allowed = set(self._bindings(metric))
            if not selected <= allowed:
                raise ValueError("指标不支持所选维度或角色")
            for origin in grouped | filtered:
                matches = {ref for ref in allowed if self._origin(ref) == origin}
                if len(matches) != 1:
                    raise ValueError("维度未绑定、角色不匹配或有歧义")
                binding = self.mapping.payload(matches.pop())
                if predicate := binding.get("filter_predicate"):
                    self.filters(binding["dataset"], predicate, selection=True)
        if metrics and expected != actual - grouped:
            raise ValueError("输出表达式与选定指标不匹配")
