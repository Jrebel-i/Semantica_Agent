"""Prove a finite filter for every partitioned scan using only its own WHERE."""

from sqlglot import exp


def is_plain_date_cast(node) -> bool:
    """Allow only bare CAST(expr AS DATE) with no extra cast or datatype modifiers."""
    if type(node) is not exp.Cast:
        return False
    if any(
        v is not None and v is not False for k, v in node.args.items() if k not in ("this", "to")
    ):
        return False
    target = node.to
    if type(target) is not exp.DataType or target.this != exp.DataType.Type.DATE:
        return False
    if target.args.get("expressions") is not None:
        return False
    if any(
        v is not None and v != [] and v is not False
        for k, v in target.args.items()
        if k != "this"
    ):
        return False
    return not any(node.find_all(exp.Column))


def _literal(node):
    node = node.unnest()
    if is_plain_date_cast(node):
        node = node.this.unnest()
    return isinstance(node, exp.Literal) and bool(node.this.strip())


def _bounds(node, applies, predicates):
    """Return guaranteed bounds, intersecting alternative branches conservatively."""
    roots = []
    bounds, _ = _prove(node, applies, roots)
    predicates.extend(term for term, _, _ in roots)
    return bounds


def _prove(node, applies, roots):
    """Track purity separately from pruning for one local scan and key."""
    node = node.unnest()
    if isinstance(node, (exp.And, exp.Or)):
        start = len(roots)
        a, left_pure = _prove(node.this, applies, roots)
        b, right_pure = _prove(node.expression, applies, roots)
        pure = left_pure and right_pure
        if isinstance(node, exp.And):
            return a | b, pure
        # No child of an OR is independently guaranteed, even for a mixed OR
        # whose branches both prove pruning.
        del roots[start:]
        bounds = a & b & {"equal"}
    else:
        bounds = _leaf(node, applies)
        pure = bool(bounds)
    if bounds:
        roots.append((node, bounds, pure))
    return bounds, pure and bool(bounds)


def _leaf(node, applies):
    if (
        isinstance(node, exp.Between)
        and applies(node.this)
        and _literal(node.args["low"])
        and _literal(node.args["high"])
    ):
        return {"low", "high"}
    if (
        isinstance(node, exp.In)
        and applies(node.this)
        and node.expressions
        and all(map(_literal, node.expressions))
    ):
        return {"equal"}
    if isinstance(node, (exp.EQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        normal = applies(node.this) and _literal(node.expression)
        if not normal and not (applies(node.expression) and _literal(node.this)):
            return set()
        if isinstance(node, exp.EQ):
            return {"equal"}
        return {"low" if normal == isinstance(node, (exp.GT, exp.GTE)) else "high"}
    return set()


def check_partitions(query, scans, bindings, partitions, result):
    where = query.args.get("where")
    for alias, table in scans.items():
        for key in sorted(partitions.get(table, ())):

            def applies(node, alias=alias, key=key):
                return bindings.get(id(node)) == alias and node.name.casefold() == key.casefold()

            roots = []
            bounds, _ = _prove(where.this, applies, roots) if where else (set(), False)
            if "equal" in bounds or {"low", "high"} <= bounds:
                for term, local, pure in roots:
                    if pure and all(applies(c) for c in term.find_all(exp.Column)):
                        result.record_partition(query, alias, table, key, term, local)
                # An OR supersedes all its child proofs. Render only surviving roots.
                result.pruned.append(
                    " AND ".join(
                        f"({p.sql()})" if isinstance(p, exp.Or) else p.sql() for p, _, _ in roots
                    )
                )
            else:
                result.partition_errors.append(
                    f"{table} ({alias}) 缺少 {key} 的有效 WHERE 分区过滤"
                )
