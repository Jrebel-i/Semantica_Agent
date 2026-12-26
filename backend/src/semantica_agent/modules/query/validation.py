"""The three public checks run against one verified, runtime-filtered release."""

from sqlglot import exp
from sqlglot.errors import SqlglotError

from .grain import check_grain
from .syntax import analyze, parse_readonly
from .targets import dependencies, refusal


def validate(view, sql, dialect, selected_refs, *, physical_scope=None, collect_scope=False):
    from .mapping import check_mapping

    syntax = dict(passed=False, detail="尚未校验")
    catalog = dict(passed=False, tables_verified=[], missing_objects=[])
    partition = dict(passed=False, partitions_pruned=[])
    checks = dict(syntax_readonly=syntax, catalog_schema=catalog, partition_filter=partition)
    errors = []
    result = dict(valid=False, dialect=dialect, normalized_sql=None, checks=checks, errors=errors)
    refs = set()
    try:
        tree = parse_readonly(sql, dialect)
        normalized = tree.sql(dialect=dialect.lower(), comments=False)
        # Every dialect rewrite must pass the grammar again. An unchanged string
        # was already checked, and sqlglot renders from a copy of the parsed tree.
        if normalized != sql:
            tree = parse_readonly(normalized, dialect)
        syntax.update(passed=True, detail=f"{dialect} 单条只读 SELECT")
        tables = {
            n["payload"]["table_fqn"]: n["payload"]
            for n in view["graph"]
            if n["zone"] == "B"
            and n["kind"] == "table"
            and n["id"] not in view["quarantine"]
            and n["payload"]["query_policy"] == "queryable"
        }
        analysis = analyze(
            tree,
            {t: {c["name"] for c in b["columns"]} for t, b in tables.items()},
            {t: set(b["partition_columns"]) for t, b in tables.items()},
        )
        catalog["tables_verified"] = sorted(analysis.tables)
        partition.update(passed=not analysis.partition_errors, partitions_pruned=analysis.pruned)
        errors.extend(analysis.partition_errors)
        if physical_scope is not None or collect_scope:
            columns = {table: set() for table in analysis.tables}
            for table, column in analysis.columns.values():
                columns[table].add(column)
            scope = [dict(table=t, columns=sorted(columns[t])) for t in sorted(columns)]
            if tree.find(exp.Alias) is not None or not scope:
                scope = None
            if physical_scope is not None:
                expected = physical_scope if isinstance(physical_scope, list) else [physical_scope]
                if scope != expected:
                    raise ValueError("请仅核查本人指定的物理表列，不得另命名结果")
            elif scope:
                result["verified_scope"] = scope
        if reason := refusal(view, selected_refs):
            raise ValueError(reason)
        models = {view["evidence"][r]["payload"]["model"] for r in selected_refs}
        if len(models) > 1:
            raise ValueError("不能混用不同模型的口径")
        refs = check_grain(tree, analysis, view, model=next(iter(models), None))
        hits = set()
        refs.update(
            check_mapping(
                tree, analysis, view, selected_refs, dialect=dialect, joins=refs, hits=hits
            )
        )
        result["dependency_digest"] = dependencies(view, refs | selected_refs)
        catalog.update(
            passed=True,
            detail=" · ".join(["已核对指定口径与映射", *sorted(hits)])
            if selected_refs
            else "仅核对物理列与映射，未指定业务口径",
        )
        if not errors:
            result.update(valid=True, normalized_sql=normalized)
    except (ValueError, KeyError, TypeError, RecursionError, OverflowError, SqlglotError) as exc:
        reason = str(exc) if isinstance(exc, ValueError) else "无法核验 SQL 或同版映射"
        if syntax["passed"]:
            catalog["missing_objects"].append(reason)
        else:
            syntax["detail"] = reason
        errors.append(reason)
    return result, sorted(refs)
