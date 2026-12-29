"""Check SQL JOINs against committed paths and current physical keys."""

from sqlglot import exp

from semantica_agent.modules.semantics.physical import matches_value_type

from .live_schema import blocked_reason, catalog_from_manifest


def _require(ok, reason):
    if not ok:
        raise ValueError("fanout_grain_check · " + reason)


def types_compatible(left: str, right: str) -> bool:
    a, b = (value.partition("(")[0].strip().lower() for value in (left, right))
    if not a or not b or "unknown" in (a, b):
        return False
    return a == b or (matches_value_type(a, "Integer") and matches_value_type(b, "Integer"))


_compatible = types_compatible


def declared_join(view, left, right, model, *, live_schema=None):
    schema = live_schema or catalog_from_manifest(view)
    evidence = view["evidence"]
    sides = ("from", "to")
    choices = []
    for ref, row in evidence.items():
        if not ref.startswith("join:") or blocked_reason(view, ref):
            continue
        join = row["payload"]
        if join.get("is_default_join") is not True:
            continue
        if model is not None and join.get("model") != model:
            continue
        datasets = ["dataset:" + join[side] for side in sides]
        tables = [evidence.get(ds, {}).get("payload", {}).get("table_ref") for ds in datasets]
        if tables == [left, right] and not any(blocked_reason(view, ds) for ds in datasets):
            choices.append((ref, join))
    _require(len(choices) == 1, "未找到唯一且方向一致的默认关联路径")
    ref, join = choices[0]
    _require(join["cardinality"] in ("OneToOne", "ManyToOne"), "不支持的关联基数")
    _require(join["join_keys"], "缺少关联键")
    alignment = join.get("partition_alignment")
    pairs = [*join["join_keys"], *([alignment] if alignment else [])]
    columns = []
    types = []
    for side, name in zip(sides, (left, right), strict=True):
        table = schema.get_table(name)
        _require(table and not blocked_reason(view, "table:" + name), "物理表或映射不可用")
        types.append(table.column_types)
        keys = []
        for pair in pairs:
            field = f"field:{join[side]}.{pair[side]}"
            _require(field in evidence and not blocked_reason(view, field), "关联字段不可用")
            row = evidence[field]
            column = row["payload"]["column"]
            _require(
                column in table.column_names and row.get("column", column) == column
                and row.get("table_ref") in (None, name),
                "物理键不一致",
            )
            keys.append(column)
        _require(len(set(keys)) == len(keys), "重复关联键")
        _require(table.partition_columns == ((keys[-1],) if alignment else ()), "分区未对齐")
        columns.append(keys)
    keys = [list(pair) for pair in zip(*columns, strict=True)]
    for a, b in keys:
        _require(types_compatible(types[0].get(a, ""), types[1].get(b, "")), "关联键类型不兼容")
    aligned = keys.pop() if alignment else None
    return dict(
        ref=ref, direction=[join[side] for side in sides], tables=[left, right],
        keys=keys, alignment=aligned, cardinality=join["cardinality"],
    )


_proof = declared_join


def _keys(condition, left, right, columns):
    node = condition.unnest()
    if isinstance(node, exp.And):
        return _keys(node.this, left, right, columns) + _keys(node.expression, left, right, columns)
    _require(isinstance(node, exp.EQ), "仅允许完整等值关联")
    a, b = (columns[id(arg.unnest())] for arg in (node.this, node.expression))
    if a[0] == right:
        a, b = b, a
    _require((a[0], b[0]) == (left, right), "关联键必须直接来自两端")
    return [[a[1], b[1]]]


def _relation(node, analysis):
    """A join input can only project one physical source, optionally grouped by plain keys."""
    group = None
    seen = set()
    while not (isinstance(node, exp.Table) and node.catalog and node.db):
        _require(id(node) not in seen, "不支持递归关联")
        seen.add(id(node))
        if isinstance(node, exp.Subquery):
            query = node.this
        else:
            name = node.name.casefold()
            owner = node.find_ancestor(exp.Select)
            query = None
            while owner and query is None:
                query = next((cte.this for cte in owner.ctes if cte.alias.casefold() == name), None)
                owner = owner.find_ancestor(exp.Select)
        _require(
            isinstance(query, exp.Select) and not query.args.get("joins"),
            "关联输入必须来自单一数据集",
        )
        grouping = query.args.get("group")
        if grouping:
            _require(group is None, "不能推断多层聚合的公共粒度")
            group = [analysis.columns[id(e.unnest())] for e in grouping.expressions]
        node = query.args["from_"].this
    name = ".".join((node.catalog, node.db, node.name)).casefold()
    (table,) = (t for t in analysis.tables if t.casefold() == name)
    return table, group


def _check_join(join, analysis, view, model, schema):
    query = join.parent
    _require(
        isinstance(query, exp.Select)
        and join.side in {"", "LEFT"}
        and join.kind in {"", "OUTER", "INNER"}
        and not join.method,
        "只支持已核准的直接关联",
    )
    source = query.args["from_"].this
    left, lgroup = _relation(source, analysis)
    right, rgroup = _relation(join.this, analysis)
    _require(left != right, "不支持自关联")
    proof = declared_join(view, left, right, model, live_schema=schema)
    expected = list(proof["keys"])
    if proof["alignment"]:
        expected.append(proof["alignment"])
    on = join.args["on"]
    aliases = {source.alias_or_name.casefold(), join.this.alias_or_name.casefold()}
    _require(
        all(
            (not c.table and len(query.args["joins"]) == 1) or c.table.casefold() in aliases
            for c in on.find_all(exp.Column)
        ),
        "关联只能使用当前路径的两端",
    )
    _require(
        sorted(_keys(on, left, right, analysis.columns)) == sorted(expected),
        "关联键或分区对齐不完整",
    )
    facts = {
        row["payload"].get("dataset")
        for ref, row in view["evidence"].items()
        if ref.startswith("metric:")
    }
    if all(ds in facts for ds in proof["direction"]) or lgroup is not None or rgroup is not None:
        for i, (table, group) in enumerate(((left, lgroup), (right, rgroup))):
            keys = [(table, key[i]) for key in expected]
            _require(group and sorted(group) == sorted(keys), "跨事实表请在两端先按完整公共键聚合")
    elif proof["cardinality"] == "ManyToOne":
        # Right-hand measures repeat for each matching left row, even without a metric asset.
        for aggregate in query.root().find_all(exp.AggFunc):
            for column in aggregate.find_all(exp.Column):
                origin = analysis.columns.get(id(column))
                _require(origin and origin[0] != right, "右侧度量可能重复，请按公共键预聚合")
    return proof["ref"]


def check_grain(
    tree, analysis, manifest, *, model=None, live_schema=None, warnings=None
) -> set[str]:
    try:
        for query in tree.find_all(exp.Select):
            if query is tree or isinstance(query.parent, exp.CTE):
                continue
            _require(
                isinstance(query.parent, exp.Subquery)
                and isinstance(query.parent.parent, (exp.From, exp.Join)),
                "无法验证谓词或标量子查询的关联路径，请使用已审 JOIN",
            )
        schema = live_schema or catalog_from_manifest(manifest)
        refs = {_check_join(j, analysis, manifest, model, schema) for j in tree.find_all(exp.Join)}
        warning = "关联唯一性尚未核验"
        if warnings is not None and warning not in warnings and refs.difference(
            manifest.get("join_proofs") or {}
        ):
            warnings.append(warning)
        return refs
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        if str(exc).startswith("fanout_grain_check"):
            raise
        raise ValueError("fanout_grain_check · 无法核对关联键或声明") from exc
