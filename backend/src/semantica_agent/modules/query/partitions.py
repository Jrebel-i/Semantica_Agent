"""Prove a finite filter for every partitioned scan using only its own WHERE."""

from sqlglot import exp


def _literal(node):
    if isinstance(node, exp.Cast) and node.to.this.name == "DATE":
        node = node.this
    return isinstance(node, exp.Literal) and bool(node.this.strip())


def _bounds(node, applies, predicates):
    """Return guaranteed bounds, intersecting alternative branches conservatively."""
    node = node.unnest()
    if isinstance(node, (exp.And, exp.Or)):
        start = len(predicates)
        a = _bounds(node.this, applies, predicates)
        b = _bounds(node.expression, applies, predicates)
        if isinstance(node, exp.Or):
            del predicates[start:]
            if "equal" in a and "equal" in b:
                predicates.append(node)
                return {"equal"}
            return set()
        return a | b
    if (
        isinstance(node, exp.Between)
        and applies(node.this)
        and _literal(node.args["low"])
        and _literal(node.args["high"])
    ):
        predicates.append(node)
        return {"low", "high"}
    if (
        isinstance(node, exp.In)
        and applies(node.this)
        and node.expressions
        and all(map(_literal, node.expressions))
    ):
        predicates.append(node)
        return {"equal"}
    if isinstance(node, (exp.EQ, exp.LT, exp.LTE, exp.GT, exp.GTE)):
        normal = applies(node.this) and _literal(node.expression)
        if not normal and not (applies(node.expression) and _literal(node.this)):
            return set()
        predicates.append(node)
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

            predicates = []
            bounds = _bounds(where.this, applies, predicates) if where else set()
            if "equal" in bounds or {"low", "high"} <= bounds:
                # An OR supersedes all its child proofs. Render only surviving roots.
                result.pruned.append(
                    " AND ".join(
                        f"({p.sql()})" if isinstance(p, exp.Or) else p.sql() for p in predicates
                    )
                )
            else:
                result.partition_errors.append(
                    f"{table} ({alias}) 缺少 {key} 的有效 WHERE 分区过滤"
                )
