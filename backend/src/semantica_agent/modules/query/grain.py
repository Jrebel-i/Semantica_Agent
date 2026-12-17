"""Check JOINs against an already authenticated, runtime-filtered S07 release."""

from datetime import UTC, datetime
from types import SimpleNamespace

from sqlglot import exp

from semantica_agent.modules.semantics.join_proofs import Report, scope


def _require(ok, reason):
    if not ok:
        raise ValueError("fanout_grain_check · " + reason)


def _eligible(view, ref):
    row = view["evidence"][ref]
    _require(
        ref not in view["quarantine"]
        and row["sql_eligible"] is True
        and row["batch_id"] == view["b_version"],
        "关联或映射未获同版许可",
    )
    return row


def _dataset(view, join, side, table):
    # S07 publishes each field separately. Rebuild the exact mapping S06 hashed.
    name = join[side]
    ds = _eligible(view, "dataset:" + name)["payload"]
    prefix = "field:" + name + "."
    fields = {
        k[len(prefix) :]: v["payload"] for k, v in view["evidence"].items() if k.startswith(prefix)
    }
    ref = "table:" + table
    physical = next((n["payload"] for n in view["graph"] if n["id"] == ref), None)
    _require(
        physical
        and ref not in view["quarantine"]
        and physical["query_policy"] == "queryable"
        and ds["table_ref"] == table,
        "物理表或映射不可用",
    )
    pairs = list(join["join_keys"])
    alignment = join.get("partition_alignment")
    partitions = [fields[alignment[side]]["column"]] if alignment else []
    _require(pairs and partitions == physical["partition_columns"], "分区未对齐")
    if alignment:
        pairs.append(alignment)
    keys = set()
    for pair in pairs:
        field = _eligible(view, prefix + pair[side])
        _require(field["column"] == fields[pair[side]]["column"], "物理键不一致")
        keys.add(field["column"])
    _require(len(keys) == len(pairs), "重复关联键")
    if side == "to" or join["cardinality"] == "OneToOne":
        grain = {fields[key]["column"] for key in ds["grain"]}
        _require(grain and grain <= keys, "关联键未覆盖唯一侧粒度")
    return SimpleNamespace(payload=dict(ds, fields=fields))


def _proof(view, left, right, model):
    choices = [
        ref
        for ref, proof in view.get("join_proofs", {}).items()
        if proof["scope"]["tables"] == [left, right]
        and (model is None or view["evidence"][ref]["payload"]["model"] == model)
    ]
    _require(len(choices) == 1, "未找到唯一且方向一致的已审路径")
    ref = choices[0]
    proof = view["join_proofs"][ref]
    row = _eligible(view, ref)
    join = row["payload"]
    review = view["reviews"][row["file_path"]]
    _require(
        join["is_default_join"] is True
        and join["quality_report_sha256"] == proof["report_sha256"]
        and proof["decision_id"]
        and proof["reviewer_user_id"]
        and proof["proposal_id"]
        and proof["revision"] > 0
        and proof["manifest_sha256"]
        and proof["commit"] == review["commit"]
        and proof["evidence_sha256"] == review["evidence_sha256"]
        and review["b_snapshot"] == view["b_version"],
        "关联缺少同版审批",
    )
    datasets = {
        "dataset:" + join[side]: _dataset(view, join, side, table)
        for side, table in (("from", left), ("to", right))
    }
    batch = SimpleNamespace(
        project_id=view["project_id"],
        batch_id=view["b_version"],
        manifest_sha256=view["manifest_sha256"],
    )
    expected = scope(batch, SimpleNamespace(ref=ref, payload=join), datasets)
    _require(expected == proof["scope"], "关联与已审映射或来源不符")
    report = Report.model_validate({k: v for k, v in proof.items() if k in Report.model_fields})
    _require(
        datetime.fromisoformat(report.verified_at)
        <= datetime.now(UTC)
        < datetime.fromisoformat(report.expires_at),
        "关联证明已过期或未生效",
    )
    _require(expected["cardinality"] in ("OneToOne", "ManyToOne"), "不支持的关联基数")
    for side in [report.right] + ([report.left] if expected["cardinality"] == "OneToOne" else []):
        _require(
            side
            and side.rows == side.distinct_keys
            and not side.null_keys
            and not side.overlapping_intervals,
            "关联键不唯一或时间重叠",
        )
    return expected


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


def _check_join(join, analysis, view, model):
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
    proof = _proof(view, left, right, model)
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


def check_grain(tree, analysis, manifest, *, model=None) -> set[str]:
    try:
        for query in tree.find_all(exp.Select):
            if query is tree or isinstance(query.parent, exp.CTE):
                continue
            _require(
                isinstance(query.parent, exp.Subquery)
                and isinstance(query.parent.parent, (exp.From, exp.Join)),
                "无法验证谓词或标量子查询的关联路径，请使用已审 JOIN",
            )
        return {_check_join(join, analysis, manifest, model) for join in tree.find_all(exp.Join)}
    except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
        if str(exc).startswith("fanout_grain_check"):
            raise
        raise ValueError("fanout_grain_check · 无法核对关联键或审批依据") from exc
