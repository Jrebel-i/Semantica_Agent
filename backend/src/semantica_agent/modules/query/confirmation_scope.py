"""Summarize validated SQL and guard a message's business filters across edits."""

from sqlglot import exp

from .metrics import _atoms, _date, _shape
from .syntax import parse_readonly


def _time_column(term):
    if isinstance(term, exp.Between):
        values = [term.args["low"], term.args["high"]]
    elif isinstance(term, exp.In):
        values = term.expressions
    elif isinstance(term, (exp.EQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        values = [term.expression]
    else:
        return None
    if not isinstance(term.this, exp.Column) or not values:
        return None
    try:
        dates = [_date(value) for value in values]
    except ValueError:
        return None
    if isinstance(term, exp.Between) and dates[0] > dates[1]:
        return None
    return term.this


def _calendar(term, resolve):
    column = _time_column(term)
    if column is None:
        return None
    origin = resolve(column)
    if origin[0] == "field":
        name = origin[-1]
        if name in {"day_num", "dt", "date"} or name.endswith("_date"):
            return origin
    return None


_CONDITIONAL = (exp.Case, exp.If, exp.Predicate, exp.Not, exp.And, exp.Or, exp.Nullif, exp.Coalesce)


def _projection(expression, resolve, conditions):
    if conditions is not None and expression.find(*_CONDITIONAL):
        conditions[id(expression)] = expression
    return _shape(expression, lambda column: resolve(column, conditions))


class _Scope:
    """Follow actual inputs only, tracing derived aliases back through their projections."""

    def __init__(self, tree):
        self.filters = []
        self.visited = set()
        self.expansions = 0
        self.conditions = {}
        self.outputs = []
        _, resolve = self._visit(tree, {}, False)
        # Trace only expressions contributing to a final column. A spare CASE
        # inside an unused projection must neither appear on the card nor prove it.
        for index, expr in enumerate(tree.expressions, 1):
            conditions = {}
            self.outputs.append(_projection(expr.unalias(), resolve, conditions))
            if conditions:
                self.conditions[index] = list(conditions.values())

    def _visit(self, query, outer, optional):
        if id(query) in self.visited:
            raise ValueError("重复扫描无法确定筛选作用域")
        self.visited.add(id(query))
        ctes = outer.copy()
        for cte in query.ctes:
            ctes[cte.alias.casefold()] = (cte.this, ctes.copy())

        sources = [query.args["from_"].this, *(j.this for j in query.args.get("joins", []))]
        inputs = {s.alias_or_name.casefold(): self._source(s, ctes, optional) for s in sources}

        def resolve(column, conditions=None):
            return self._origin(inputs, column, conditions)

        for clause in ("where", "having"):
            if condition := query.args.get(clause):
                for term in _atoms(condition.this):
                    self.filters.append((optional, clause, term, resolve))
        return {
            expr.alias_or_name.casefold(): expr.unalias() for expr in query.expressions
        }, resolve

    def _source(self, source, ctes, optional):
        if isinstance(source, exp.Table) and source.catalog:
            return ".".join((source.catalog, source.db, source.name)).casefold()
        right = isinstance(source.parent, exp.Join) and source.parent.side == "LEFT"
        if isinstance(source, exp.Subquery):
            return self._visit(source.this, ctes, optional or right)
        sub, scope = ctes[source.name.casefold()]
        return self._visit(sub, scope, optional or right)

    def _origin(self, inputs, column, conditions):
        self.expansions += 1
        if self.expansions > 4096:
            raise ValueError("筛选表达式展开过大")
        name = column.name.casefold()
        matches = []
        for alias, relation in inputs.items():
            if column.table and alias != column.table.casefold():
                continue
            if isinstance(relation, str):
                matches.append(("field", relation, name))
            else:
                projected, inner = relation
                if name in projected:
                    matches.append(_projection(projected[name], inner, conditions))
        if not matches:
            raise ValueError("无法核验筛选字段来源")
        # S09 resolves unqualified columns against the catalog. Without the catalog,
        # compare the entire set of possible inputs instead of assuming the first.
        return matches[0] if len(matches) == 1 else ("candidates", tuple(matches))

    def guards(self):
        for optional, clause, term, resolve in self.filters:
            origin = _calendar(term, resolve)
            if origin is None:
                yield optional, clause, "filter", _shape(term, resolve)
            else:
                if not isinstance(term, (exp.LT, exp.LTE)):
                    yield optional, clause, "start", origin
                if not isinstance(term, (exp.GT, exp.GTE)):
                    yield optional, clause, "end", origin


def describe(sql: str, dialect: str) -> dict:
    """Show output conditions and WHERE/HAVING terms. S09 verifies partitions."""
    tree = parse_readonly(sql, dialect)
    limit = tree.args.get("limit")
    times, filters = [], []
    scope = _Scope(tree)
    for index, expressions in scope.conditions.items():
        for expression in expressions:
            filters.append(f"结果第 {index} 列 · {expression.sql(dialect=dialect.lower())}")
    for optional, clause, term, resolve in scope.filters:
        target = times if _calendar(term, resolve) else filters
        prefix = "左关联右侧 " if optional else ""
        target.append(f"{prefix}{clause.upper()} {term.sql(dialect=dialect.lower())}")
    return dict(
        time_filters=times, filters=filters, row_limit=int(limit.expression.this) if limit else None
    )


def preserves(original_sql: str, original_dialect: str, sql: str, dialect: str) -> bool:
    """Compare validated queries; this check does not replace mapping or partition proofs."""
    try:
        original = _Scope(parse_readonly(original_sql, original_dialect))
        edited = _Scope(parse_readonly(sql, dialect))
        if original.conditions and original.outputs != edited.outputs:
            return False
        return set(original.guards()) <= set(edited.guards())
    except (ValueError, KeyError, RecursionError, OverflowError):
        return False
