"""Resolve physical scans separately from named projections in each SELECT."""

from dataclasses import dataclass, field

from sqlglot import exp

from .partitions import check_partitions

Origin = tuple[str, str]
Projection = dict[str, Origin | None]


@dataclass(frozen=True)
class PartitionWitness:
    select_id: int
    scan_alias: str
    table: str
    key: str
    predicate_id: int
    bounds: frozenset[str]
    pure: bool


@dataclass
class Analysis:
    tables: set[str] = field(default_factory=set)
    pruned: list[str] = field(default_factory=list)
    partition_errors: list[str] = field(default_factory=list)
    columns: dict[int, Origin] = field(default_factory=dict)
    partition_terms: dict[tuple[int, int], PartitionWitness] = field(default_factory=dict)

    def record_partition(self, query, alias, table, key, term, bounds):
        witness = PartitionWitness(id(query), alias, table, key, id(term), frozenset(bounds), True)
        self.partition_terms[witness.select_id, witness.predicate_id] = witness

    def is_pure_partition_term(self, query, term) -> bool:
        witness = self.partition_terms.get((id(query), id(term)))
        return bool(witness and witness.pure)


def _index(names):
    index = {name.casefold(): name for name in names}
    if len(index) != len(names):
        raise ValueError("目录中存在大小写歧义")
    return index


def _lookup(column, sources):
    if column.db or column.catalog:
        raise ValueError("字段限定符请使用本层表名或别名")
    key = column.name.casefold()
    qualifier = column.table.casefold()
    matches = [
        (name, fields[key])
        for name, fields in sources.items()
        if (not qualifier or name == qualifier) and key in fields
    ]
    if len(matches) != 1:
        raise ValueError(f"未知或有歧义的字段 · {column.sql()}")
    return matches[0]


def _projection(query, result):
    out = {}
    for item in query.expressions:
        name = item.alias_or_name.casefold()
        if not name:
            if isinstance(query.parent, (exp.CTE, exp.Subquery)) and query.parent.alias:
                raise ValueError("派生表的表达式必须指定别名")
            continue
        if name in out:
            raise ValueError(f"结果列重名 · {name}")
        out[name] = result.columns.get(id(item.unalias().unnest()))
    return out


def _check_aggregation(query, bindings, aggregates):
    """Validate this SELECT independently of every child SELECT's aggregation."""
    group = query.args.get("group")
    if not (aggregates or group or query.args.get("having")):
        return
    keys = {e.unnest() for e in group.expressions} if group else set()

    def column_key(node):
        return bindings[id(node)], node.name.casefold()

    grouped = {column_key(e) for e in keys if isinstance(e, exp.Column)}
    for node in aggregates:
        parent = node.parent
        while parent is not query:
            if isinstance(parent, exp.AggFunc):
                raise ValueError("同层不能嵌套聚合函数")
            if isinstance(parent, (exp.Group, exp.Where, exp.Join)):
                raise ValueError("分组键、WHERE 和 JOIN ON 不能包含聚合函数")
            parent = parent.parent

    # A bare ORDER BY output alias references an already validated projection.
    for root in [*query.expressions, query.args.get("having"), query.args.get("order")]:
        if root is None:
            continue
        for node in root.walk(
            prune=lambda n: isinstance(n, (exp.Select, exp.AggFunc)) or n in keys
        ):
            if (
                isinstance(node, exp.Column)
                and id(node) in bindings
                and column_key(node) not in grouped
            ):
                raise ValueError(f"未分组字段必须置于聚合函数内 · {node.sql()}")


class _Resolver:
    def __init__(self, tables, partitions):
        self.result = Analysis()
        self.tables = tables
        self.names = _index(tables)
        self.partitions = partitions

    def _source(self, node, ctes, scans, alias):
        if isinstance(node, exp.Subquery):
            return self.resolve(node.this, ctes)
        if not isinstance(node, exp.Table) or not isinstance(node.this, exp.Identifier):
            raise ValueError("只支持目录表、CTE 或派生表")
        if not node.catalog and not node.db and node.name.casefold() in ctes:
            return ctes[node.name.casefold()]
        name = ".".join((node.catalog, node.db, node.name))
        fqn = self.names.get(name.casefold())
        if not node.catalog or not node.db or not fqn:
            raise ValueError(f"未知物理表或非三段式表名 · {node.name}")
        self.result.tables.add(fqn)
        scans[alias] = fqn
        return {k: (fqn, v) for k, v in _index(self.tables[fqn]).items()}

    def resolve(self, query, outer):
        ctes = outer.copy()
        for cte in query.ctes:
            key = cte.alias.casefold()
            if not key or key in ctes:
                raise ValueError("CTE 名称缺失或重复")
            ctes[key] = self.resolve(cte.this, ctes)
        source = query.args.get("from_")
        if not source:
            raise ValueError("每层 SELECT 必须有明确来源")
        sources: dict[str, Projection] = {}
        visible = {}
        scans = {}
        bindings = {}
        joins = query.args.get("joins", [])
        for relation in (source.this, *(j.this for j in joins)):
            alias = relation.alias_or_name.casefold()
            if not alias or alias in sources:
                raise ValueError("表别名缺失或重复")
            sources[alias] = self._source(relation, ctes, scans, alias)
            if isinstance(relation.parent, exp.Join):
                visible[id(relation.parent)] = sources.copy()

        # Subqueries in predicates and scalar projections cannot see outer columns.
        order = query.args.get("order")
        ordered = []
        aggregates = []
        for node in query.walk(prune=lambda n: n is not query and isinstance(n, exp.Select)):
            if isinstance(node, exp.Select) and node is not query:
                if not isinstance(node.parent, exp.CTE) and not (
                    isinstance(node.parent, exp.Subquery)
                    and isinstance(node.parent.parent, (exp.From, exp.Join))
                ):
                    self.resolve(node, ctes)
            if isinstance(node, exp.AggFunc):
                aggregates.append(node)
            if not isinstance(node, exp.Column):
                continue
            if (
                isinstance(node.parent, exp.Ordered)
                and node.parent.parent is order
                and not node.table
            ):
                ordered.append(node)
                continue
            local = visible.get(id(node.find_ancestor(exp.Join)), sources) if joins else sources
            alias, origin = _lookup(node, local)
            bindings[id(node)] = alias
            if origin:
                self.result.columns[id(node)] = origin
        projected = _projection(query, self.result)
        for node in ordered:
            name = node.name.casefold()
            if name in projected:
                origin = projected[name]
            else:
                bindings[id(node)], origin = _lookup(node, sources)
            if origin:
                self.result.columns[id(node)] = origin
        _check_aggregation(query, bindings, aggregates)
        check_partitions(query, scans, bindings, self.partitions, self.result)
        return projected


def analyze(
    tree: exp.Select, tables: dict[str, set[str]], partitions: dict[str, set[str]]
) -> Analysis:
    if not isinstance(tree, exp.Select):
        raise ValueError("要求单条 SELECT")
    for star in tree.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count) or star.parent.this is not star:
            raise ValueError("禁止通配符，仅支持 COUNT(*)")
    resolver = _Resolver(tables, partitions)
    try:
        resolver.resolve(tree, {})
    except RecursionError as exc:
        raise ValueError("SQL 嵌套过深") from exc
    return resolver.result
