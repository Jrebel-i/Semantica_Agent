"""Scoped Ossie expressions. The only executable formula is the standard SQL tree."""

import re
import unicodedata
from functools import lru_cache
from graphlib import CycleError, TopologicalSorter

import sqlglot
from sqlglot import exp

from semantica_agent.modules.query.syntax import check_function_token

from .native import Invalid, unique

DIALECTS = ("doris", "presto")
_ROOTS = (exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Count)


@lru_cache(maxsize=1024)
def _parse_cached(text: str, dialect: str) -> tuple[exp.Expression | None, str | None]:
    try:
        nodes = sqlglot.parse(text, read=dialect)
        if (
            len(nodes) == 1
            and nodes[0] is not None
            and not any(n.comments for n in nodes[0].walk())
        ):
            for node in nodes[0].walk():
                try:
                    check_function_token(node, text, dialect, logical=True)
                except ValueError as exc:
                    return None, f"{dialect} · {exc}"
            return nodes[0], None
    except (sqlglot.errors.SqlglotError, RecursionError):
        pass
    return None, f"{dialect} 表达式无法核验"


def parse(text, dialect, path):
    if isinstance(text, str) and isinstance(dialect, str):
        cached, err = _parse_cached(text, dialect)
        if err is not None:
            raise Invalid(path, err)
        if cached is not None:
            return cached.copy()
    raise Invalid(path, f"{dialect} 表达式无法核验")


def blocked_dialects(expression):
    blocked = []
    for alt in expression.get("nonportable_dialects", []):
        dialect = alt["dialect"].lower()
        try:
            if (
                parse(alt["expression"], dialect, "").sql()
                == parse(expression["sql"], dialect, "").sql()
            ):
                continue
        except Invalid:
            pass
        blocked.append(dialect)
    return blocked


def check_dialects(expr, path):
    seen = set()
    for alt in expr.nonportable_dialects:
        name = alt.dialect.lower()
        if name not in DIALECTS:
            raise Invalid(path, "仅支持 Doris 或 Presto")
        unique(seen, name, path)


def predicate(text, fields, path, *, window=False):
    from .validator import _UNSAFE_SQL_RE, _valid_predicate

    if _UNSAFE_SQL_RE.search(text) or not _valid_predicate(text):
        raise Invalid(path, "须为逻辑字段比较")
    for dialect in DIALECTS:
        node = parse(text, dialect, path)
        columns = list(node.find_all(exp.Column))
        if not columns or any(c.table or c.name not in fields for c in columns):
            raise Invalid(path, "筛选须引用本数据集逻辑字段")
        if node.find(exp.Placeholder) and not (
            window
            and re.fullmatch(
                r"\s*[a-zA-Z_]\w*\s+BETWEEN\s+:start_day\s+AND\s+:end_day\s*", text, re.I
            )
        ):
            raise Invalid(path, "日期窗口须为 BETWEEN :start_day AND :end_day")


def _check_unqualified_column(node, declared, path):
    node = node.unnest()
    # Physical operands retain their qualifiers until pinned source resolution.
    if declared is None and isinstance(node, exp.Column):
        return
    if (
        not isinstance(node, exp.Column)
        or len(node.parts) != 1
        or node.table
        or node.db
        or node.catalog
        or node.this.quoted
        or node.name not in declared
    ):
        raise Invalid(path, "逻辑聚合只能引用未限定的数据集逻辑字段")


def _literal_comparison(node, left, right, path):
    if left.is_string and right.is_string and isinstance(node, (exp.EQ, exp.NEQ)):
        return False, True
    if all(
        item.is_number and re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", item.this) for item in (left, right)
    ):
        return False, True
    raise Invalid(path, "条件聚合常量比较类型或运算符无效")


def _check_conditional_predicate(node, declared, path):
    node = node.unnest()
    if isinstance(node, exp.And):
        left = _check_conditional_predicate(node.this, declared, path)
        right = _check_conditional_predicate(node.expression, declared, path)
        return left[0] or right[0], left[1] or right[1]
    if isinstance(node, exp.Or):
        left = _check_conditional_predicate(node.this, declared, path)
        right = _check_conditional_predicate(node.expression, declared, path)
        if left[1] or right[1]:
            raise Invalid(path, "常量比较只能出现在条件聚合的正向合取中")
        return left[0] or right[0], False
    if isinstance(node, exp.Not):
        result = _check_conditional_predicate(node.this, declared, path)
        if result[1]:
            raise Invalid(path, "常量比较不能出现在条件聚合的否定中")
        return result[0], False
    if isinstance(node, exp.Is):
        if not isinstance(node.expression, exp.Null):
            raise Invalid(path, "条件聚合仅支持 IS NULL / IS NOT NULL")
        _check_unqualified_column(node.this, declared, path)
        return True, False
    if isinstance(node, exp.In):
        if node.args.get("query") is not None or not node.expressions:
            raise Invalid(path, "条件聚合 IN 仅支持常量值列表")
        _check_unqualified_column(node.this, declared, path)
        for item in node.expressions:
            item = item.unnest()
            if not (isinstance(item, exp.Literal) and (item.is_string or item.is_number)):
                raise Invalid(path, "条件聚合 IN 仅支持常量值列表")
        return True, False
    if isinstance(node, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        left, right = node.this.unnest(), node.expression.unnest()
        if isinstance(left, exp.Column) and isinstance(right, exp.Literal):
            _check_unqualified_column(left, declared, path)
            return True, False
        if isinstance(right, exp.Column) and isinstance(left, exp.Literal):
            _check_unqualified_column(right, declared, path)
            return True, False
        if isinstance(left, exp.Literal) and isinstance(right, exp.Literal):
            return _literal_comparison(node, left, right, path)
        raise Invalid(path, "条件聚合比较仅支持逻辑字段与常量比较")
    raise Invalid(path, "不支持的条件聚合谓词")


def _is_zero_literal(node) -> bool:
    if isinstance(node, exp.Neg):
        node = node.this
    return (
        isinstance(node, exp.Literal)
        and node.is_number
        and bool(re.fullmatch(r"0(?:\.0+)?", node.this))
    )


def _check_aggregate_arg(node, declared, path):
    if node is None:
        raise Invalid(path, "条件聚合 THEN 分支缺少值")
    node = node.unnest()
    if isinstance(node, exp.Column):
        _check_unqualified_column(node, declared, path)
        return
    if isinstance(node, exp.Literal) and node.is_number:
        return
    if isinstance(node, exp.Neg):
        return _check_aggregate_arg(node.this, declared, path)
    if type(node) in (exp.Add, exp.Sub, exp.Mul, exp.Div):
        _check_aggregate_arg(node.this, declared, path)
        _check_aggregate_arg(node.expression, declared, path)
        return
    if isinstance(node, exp.Nullif):
        if node.expression is None or node.expressions or not _is_zero_literal(node.expression):
            raise Invalid(path, "NULLIF 仅支持第二个参数为 0")
        return _check_aggregate_arg(node.this, declared, path)
    if isinstance(node, exp.Coalesce):
        if len(node.expressions) != 1 or not _is_zero_literal(node.expressions[0]):
            raise Invalid(path, "COALESCE 仅支持第二个参数为 0")
        return _check_aggregate_arg(node.this, declared, path)
    if isinstance(node, exp.Case):
        if node.this is not None:
            raise Invalid(path, "条件聚合仅支持标准 CASE WHEN ... THEN ... ELSE 0 END")
        ifs = list(node.args.get("ifs") or ())
        if not ifs or node.args.get("default") is None:
            raise Invalid(path, "条件聚合 CASE 必须包含 WHEN 和 ELSE 0")
        for branch in ifs:
            has_field, has_constant = _check_conditional_predicate(branch.this, declared, path)
            if has_constant and not has_field:
                raise Invalid(path, "常量比较必须与逻辑字段条件共同出现")
            _check_aggregate_arg(branch.args.get("true"), declared, path)
        if not _is_zero_literal(node.args["default"]):
            raise Invalid(path, "条件聚合 ELSE 分支必须显式为 0")
        return
    raise Invalid(path, "受限逻辑聚合包含不支持的值表达式")


def _check_aggregate_node(node, declared, path):
    if list(node.iter_expressions()) != [node.this] or not node.find(exp.Column):
        raise Invalid(path, "聚合必须包含一个引用数据集字段的参数")
    _check_aggregate_arg(node.this, declared, path)


def _known_integer(node):
    """Recognize integral results independent of the physical column types."""
    node = node.unnest()
    if isinstance(node, exp.Count):
        return True
    if isinstance(node, exp.Literal):
        return node.is_int
    if isinstance(node, (exp.Neg, exp.Sum, exp.Min, exp.Max, exp.Round, exp.Nullif)):
        return _known_integer(node.this)
    if isinstance(node, (exp.Add, exp.Sub, exp.Mul, exp.Coalesce)):
        return all(_known_integer(child) for child in node.iter_expressions())
    if isinstance(node, exp.Case):
        return _known_integer(node.args["default"]) and all(
            _known_integer(branch.args["true"]) for branch in node.args["ifs"]
        )
    return False


def _check_division(division):
    # Physical column types still need verification against the pinned schema.
    divisor = division.expression.unnest()
    literal = divisor.this if isinstance(divisor, exp.Neg) else divisor
    if isinstance(literal, exp.Literal) and literal.is_number:
        if not re.search(r"[1-9]", literal.this):
            raise ValueError("除数不得为零")
    elif not isinstance(divisor, exp.Nullif) or not _is_zero_literal(divisor.expression):
        raise ValueError("除数须显式使用 NULLIF(..., 0)")
    if _known_integer(division.this) and _known_integer(divisor):
        raise ValueError("整数除法在 Doris 与 Presto 下语义不同")


def _canonical_ast(node, *, require_division_guard: bool = False):
    comparison = node.copy()
    for division in comparison.find_all(exp.Div):
        if require_division_guard:
            _check_division(division)
        # Compare syntax without transpiling or changing the source AST.
        division.args.pop("typed", None)
        division.args.pop("safe", None)
    return comparison.dump()


def validate_logical_aggregate(text, fields, path):
    """Validate one restricted single-root aggregate over one logical dataset."""
    return _validate_dataset_metric_expression(text, fields, path, single=True)


def _validate_dataset_lexical(text, path):
    if not isinstance(text, str) or not text.strip() or len(text) > 2000:
        raise Invalid(path, "不支持的逻辑聚合表达式")
    if unicodedata.normalize("NFKC", text) != text:
        raise Invalid(path, "逻辑聚合不得使用兼容字符")
    if any(
        (
            unicodedata.category(char) in {"Cf", "Cc", "Mn", "Cs", "Co", "Cn", "Zl", "Zp"}
            or char in "\u115f\u1160\u17b4\u17b5\u2800"
        )
        and char not in "\t\r\n"
        for char in text
    ):
        raise Invalid(path, "逻辑聚合不得包含隐形或控制字符")
    quote = False
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                raise Invalid(path, "逻辑聚合字符串不得使用反斜杠转义")
            if char == "'":
                if index + 1 < len(text) and text[index + 1] == "'":
                    index += 2
                    continue
                quote = False
            index += 1
            continue
        if char == "'":
            quote = True
        elif not char.isascii():
            raise Invalid(path, "逻辑聚合字符串外仅支持 ASCII 字符")
        elif char in {'"', "`"}:
            raise Invalid(path, "逻辑聚合不得使用引号或反引号标识符")
        elif text.startswith(("--", "/*", "*/"), index) or char == ";":
            raise Invalid(path, "逻辑聚合不得包含注释或多条语句")
        index += 1
    if quote:
        raise Invalid(path, "逻辑聚合字符串未闭合")


def _parse_dataset_metric_expression(
    text, fields, path, *, single=False, require_division_guard: bool = False
):
    from semantica_agent.modules.distillation.formula_syntax import (
        _bounded_dataset_tokens,
        _check_dataset_operands,
    )

    _validate_dataset_lexical(text, path)
    try:
        tokens = _bounded_dataset_tokens(text)
    except ValueError as exc:
        raise Invalid(path, "指标包含不支持的表达式") from exc
    declared = None if fields is None else {name for name in fields if isinstance(name, str)}
    previous = None
    for dialect in DIALECTS:
        node = parse(text, dialect, path)
        if single and not isinstance(node, _ROOTS):
            raise Invalid(path, "受限逻辑聚合须为单根聚合")
        if node.find(exp.Distinct, exp.Window, exp.Filter):
            raise Invalid(path, "逻辑聚合不支持 DISTINCT、窗口或 FILTER")
        try:
            operands = _check_dataset_operands(tokens, node, executable=True)
            canonical = (
                _canonical_ast(node, require_division_guard=require_division_guard),
                operands,
            )
        except (ValueError, RecursionError, OverflowError) as exc:
            raise Invalid(path, "指标包含不支持的表达式") from exc
        aggregates = list(node.find_all(*_ROOTS))
        if not aggregates:
            raise Invalid(path, "缺少合法聚合输入")
        for aggregate in aggregates:
            _check_aggregate_node(aggregate, declared, path)
        if previous is not None and previous != canonical:
            raise Invalid(path, "指标在不同方言下解析不一致")
        previous = canonical
    return node, operands


def _validate_dataset_metric_expression(text, fields, path, *, single=False):
    if fields is None:
        raise Invalid(path, "缺少数据集逻辑字段")
    _, operands = _parse_dataset_metric_expression(text, fields, path, single=single)
    return operands if single else set()


def _check_dataset_expression(text, fields, path):
    _validate_dataset_metric_expression(text, fields, path)


def formula(text, names, fields, path):
    """Allow arithmetic over aggregates, with explicit null and rounding semantics."""
    if fields is not None:
        return _validate_dataset_metric_expression(text, fields, path)
    if not re.fullmatch(r"[a-zA-Z_0-9.,()+*/\s-]+", text):
        raise Invalid(path, "不支持的指标表达式")
    refs = set()

    def visit(node):
        if isinstance(node, exp.Literal) and node.is_number:
            return
        if isinstance(
            node,
            (
                exp.Add,
                exp.Sub,
                exp.Mul,
                exp.Div,
                exp.Paren,
                exp.Neg,
                exp.Nullif,
                exp.Coalesce,
                exp.Round,
            ),
        ):
            for child in node.iter_expressions():
                visit(child)
            return
        if not isinstance(node.this, exp.Column) or list(node.iter_expressions()) != [node.this]:
            raise Invalid(path, "指标只能通过聚合引用字段或指标")
        c = node.this
        if fields is None:
            key = c.table, c.name
            if not isinstance(node, exp.Agg) or len(c.parts) != 2 or key not in names:
                raise Invalid(path, f"须用 AGG 引用同模型数据集指标，无法解析 {c.sql()}")
            refs.add(names[key])
        elif (
            not isinstance(node, (exp.Sum, exp.Avg, exp.Count, exp.Min, exp.Max))
            or len(c.parts) != 1
            or c.name not in fields
        ):
            raise Invalid(path, "只能聚合本数据集的逻辑字段")

    for dialect in DIALECTS:
        node = parse(text, dialect, path)
        try:
            visit(node)
        except RecursionError as exc:
            raise Invalid(path, "表达式嵌套过深") from exc
        if not node.find(exp.Column):
            raise Invalid(path, "缺少聚合输入")
    return refs


def check_model(model, refs):
    from .native import check_expression

    datasets = {}
    names = {}
    seen = set()
    for i, ds in enumerate(model.datasets):
        path = f"datasets[{i}]"
        unique(seen, ds.name.casefold(), path + ".name")
        fields = datasets[ds.name] = {f.name for f in ds.fields}
        local = set()
        for j, f in enumerate(ds.fields):
            p = f"{path}.fields[{j}]"
            unique(local, f.name.casefold(), p + ".name")
            check_expression(f, p + ".expression.sql")
            check_dialects(f.expression, p + ".expression.nonportable_dialects")
        if ds.nonportable_extensions:
            grain = ds.nonportable_extensions[0].data.grain
            if len(set(grain)) != len(grain) or set(grain) - fields:
                raise Invalid(
                    path + ".nonportable_extensions[0].data.grain", "粒度须为不重复的已声明字段"
                )
        for j, m in enumerate(ds.metrics):
            unique(local, m.name.casefold(), f"{path}.metrics[{j}].name")
            names[ds.name, m.name] = m.nonportable_extensions[0].data.ref
    joins = set()
    for i, join in enumerate(model.relationships):
        p = f"relationships[{i}]"
        data = join.nonportable_extensions[0].data
        unique(joins, join.name, p + ".name")
        unique(refs, data.ref, p + ".nonportable_extensions[0].data.ref")
        if join.left == join.to or len(join.from_columns) != len(join.to_columns):
            raise Invalid(p, "关联方向或键对不完整")
        for side, ds, keys in [
            ("from", join.left, join.from_columns),
            ("to", join.to, join.to_columns),
        ]:
            if data.partition_alignment:
                keys = keys + [data.partition_alignment.model_dump(by_alias=True)[side]]
            if ds not in datasets or set(keys) - datasets[ds] or len(set(keys)) != len(keys):
                raise Invalid(p + "." + side, "关联数据集或键不存在或重复")
    scopes = [
        (f"datasets[{i}].", ds.metrics, datasets[ds.name]) for i, ds in enumerate(model.datasets)
    ]
    for prefix, metrics, fields in [*scopes, ("", model.metrics, None)]:
        local = set()
        for i, m in enumerate(metrics):
            p = f"{prefix}metrics[{i}]"
            ext = p + ".nonportable_extensions[0].data"
            data = m.nonportable_extensions[0].data
            unique(local, m.name.casefold(), p + ".name")
            unique(refs, data.ref, ext + ".ref")
            check_dialects(m.expression, p + ".expression.nonportable_dialects")
            if fields is None:
                formula(m.expression.sql, names, fields, p + ".expression.sql")
            else:
                _check_dataset_expression(m.expression.sql, fields, p + ".expression.sql")
            if fields is None and (data.required_filters or data.metric_variants):
                raise Invalid(ext, "模型级指标须从数据集指标继承过滤和变体")
            if fields is not None and data.depends_on_metrics:
                raise Invalid(ext + ".depends_on_metrics", "数据集指标不能引用其他指标")
            for key in (
                "depends_on_metrics",
                "required_filters",
                "supported_dimensions",
                "unsupported_dimensions",
            ):
                values = getattr(data, key)
                if len(set(values)) != len(values):
                    raise Invalid(ext + "." + key, "重复声明")
            if set(data.supported_dimensions) & set(
                data.unsupported_dimensions
            ) or data.dimension_roles.keys() - set(data.supported_dimensions):
                raise Invalid(ext, "维度或角色声明冲突")
            for j, text in enumerate(data.required_filters):
                predicate(text, fields, f"{ext}.required_filters[{j}]", window=True)
            variants = set()
            for j, v in enumerate(data.metric_variants):
                unique(variants, v.name, f"{ext}.metric_variants[{j}].name")
                if fields is None:
                    formula(v.sql, names, fields, f"{ext}.metric_variants[{j}].sql")
                else:
                    _check_dataset_expression(v.sql, fields, f"{ext}.metric_variants[{j}].sql")


def check_dimensions(items):
    from .extensions import DimensionPaths

    paths = DimensionPaths(
        (i.payload for i in items.values() if i.kind == "binding"),
        (i.payload for i in items.values() if i.kind == "join"),
    )
    for ref, item in items.items():
        if item.kind != "metric":
            continue
        data = item.payload
        for dim in data.get("unsupported_dimensions", []):
            if dim not in items:
                yield ref, f"禁用维度不存在 {dim}"
        for dim in data.get("supported_dimensions", []):
            selected = data.get("dimension_roles", {}).get(dim)
            roles = set()
            for leaf in data.get("expression_dependencies", [ref]):
                source = items[leaf]
                role = source.payload.get("dimension_roles", {}).get(dim)
                choices = paths.choices(source.dataset, dim, role)
                if dim not in source.payload.get("supported_dimensions", []) or len(choices) != 1:
                    yield ref, f"维度 {dim} 未绑定或角色路径不唯一"
                    return
                roles.add(choices[0][0])
            if len(roles) != 1 or selected and selected not in roles:
                yield ref, f"派生维度 {dim} 的角色不一致"


def metric_index(items):
    index = {"dataset": {}, "model": {}, "by_ref": {}}
    for ref, item in items.items():
        if item.kind != "metric":
            continue
        data = item.payload
        scope = "dataset" if item.dataset else "model"
        key = (item.dataset or data["model"]) + "." + data["name"]
        if key in index[scope]:
            raise ValueError("重复指标名称")
        index[scope][key] = ref
        index["by_ref"][ref] = [scope, key]
    return index


def _matches_expansion(tree, nested, direct, dialect):
    # Collapse whole subtrees only. A stray atomic reference outside a matched
    # subtree must itself be a declared business dependency.
    patterns = {}
    for item in nested:
        node = parse(item.payload["expression"]["sql"], dialect, "")
        patterns[node] = (node.sql(), item.ref)
    if len(patterns) != len(nested):
        return False
    used = set()
    pending = [tree]
    while pending:
        node = pending.pop()
        match = patterns.get(node)
        if match and match[0] == node.sql():
            used.add(match[1])
        elif isinstance(node, exp.Agg):
            used.add((node.this.table, node.this.name))
        else:
            pending.extend(node.iter_expressions())
    return used == {item.ref for item in nested} | direct


def check_expansion(items, pending=None):
    """Verify an already expanded candidate without inventing a second formula language."""
    metrics = {r: i for r, i in items.items() if i.kind == "metric"}
    graph = {r: set(i.payload.get("depends_on_metrics", [])) for r, i in metrics.items()}
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        yield exc.args[1][0], "业务依赖成环"
        return
    for ref in order:
        if ref not in metrics:
            continue
        item = metrics[ref]
        data = item.payload
        if item.dataset:
            continue
        deps = graph[ref]
        if any(d not in metrics or metrics[d].payload["model"] != data["model"] for d in deps):
            yield ref, "待绑定、缺失或跨模型的上游指标"
            continue
        leaves = set(data["expression_dependencies"])
        expected = set()
        nested = []
        for d in deps:
            upstream = metrics[d]
            if upstream.dataset:
                expected.add(d)
            else:
                nested.append(upstream)
                expected.update(upstream.payload["expression_dependencies"])
        if expected != leaves:
            yield ref, "业务依赖与展开后的表达式依赖不一致"
            continue
        if not nested:
            continue
        reason = _expansion_issue(items, metrics, data, deps, leaves, nested)
        if reason:
            if pending is None:
                yield ref, "留审 · " + reason
            else:
                pending.append(
                    dict(ref=ref, depends_on_metrics=data["depends_on_metrics"], reason=reason)
                )


def _expansion_issue(items, metrics, data, deps, leaves, nested):
    inputs = [metrics[d] for d in leaves]
    if len({i.dataset for i in inputs}) != 1 or any(
        i.payload.get("metric_variants") or not items["dataset:" + i.dataset].payload["grain"]
        for i in inputs
    ):
        return "无法证明聚合粒度、变体与关联路径一致"
    guards = (
        "required_filters",
        "supported_dimensions",
        "unsupported_dimensions",
        "dimension_roles",
    )
    if any(i.payload.get(k) != inputs[0].payload.get(k) for i in inputs for k in guards) or any(
        i.payload.get(k) != data.get(k) for i in nested for k in guards[1:]
    ):
        return "无法证明过滤、维度角色或时间窗口一致"
    direct = {
        (metrics[d].dataset.split(".")[1], metrics[d].payload["name"])
        for d in deps
        if metrics[d].dataset
    }
    for dialect in DIALECTS:
        tree = parse(data["expression"]["sql"], dialect, "")
        if not _matches_expansion(tree, nested, direct, dialect):
            return "未完整保留上游公式，无法证明空值与舍入语义一致"
