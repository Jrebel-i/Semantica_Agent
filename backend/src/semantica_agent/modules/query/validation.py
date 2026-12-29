"""The three public checks run against one verified, runtime-filtered release."""

from sqlglot import exp
from sqlglot.errors import SqlglotError

from .grain import check_grain
from .live_schema import aggregate_error, catalog_from_manifest, check_physical_drift
from .syntax import analyze, parse_readonly
from .targets import dependencies, refusal


def validate(
    view, sql, dialect, selected_refs, *,
    physical_scope=None, collect_scope=False, live_schema=None,
    allow_manifest_fallback: bool = False,
    release_id: str | None = None, published_digest: str | None = None,
):
    from .mapping import check_mapping

    syntax = dict(passed=False, detail="尚未校验")
    catalog = dict(passed=False, tables_verified=[], missing_objects=[])
    partition = dict(passed=False, partitions_pruned=[])
    checks = dict(syntax_readonly=syntax, catalog_schema=catalog, partition_filter=partition)
    errors = []
    result = dict(valid=False, dialect=dialect, normalized_sql=None, checks=checks, errors=errors)
    warnings = []
    refs = set()
    try:
        tree = parse_readonly(sql, dialect)
        normalized = tree.sql(dialect=dialect.lower(), comments=False)
        # Every dialect rewrite must pass the grammar again. An unchanged string
        # was already checked, and sqlglot renders from a copy of the parsed tree.
        if normalized != sql:
            tree = parse_readonly(normalized, dialect)
        syntax.update(passed=True, detail=f"{dialect} 单条只读 SELECT")
        schema = live_schema
        if schema is None:
            if allow_manifest_fallback is not True:
                raise ValueError("缺少最新已交付数仓快照，无法核验物理表列。")
            schema = catalog_from_manifest(view)
        try:
            analysis = analyze(tree, schema.table_columns(), schema.table_partitions())
        except ValueError as exc:
            # The SQL resolver sees a dropped column before Mapping.origin can diagnose it.
            if str(exc).startswith(("未知物理表", "未知或有歧义的字段")):
                unknown = str(exc).rsplit(" · ", 1)[-1].rsplit(".", 1)[-1].strip('`"')
                for finding in check_physical_drift(view, selected_refs, schema):
                    name = finding["column"] or finding["table_fqn"].split(".")[-1]
                    if name.casefold() == unknown.casefold():
                        raise ValueError(finding["message"]) from exc
            raise
        catalog["tables_verified"] = sorted(analysis.tables)
        for table_name in catalog["tables_verified"]:
            table_schema = schema.get_table(table_name)
            if table_schema and table_schema.partition_error:
                raise ValueError(table_schema.partition_error)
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
        refs = check_grain(
            tree, analysis, view, model=next(iter(models), None),
            live_schema=schema, warnings=warnings,
        )
        hits = set()
        physical = (physical_scope is not None or collect_scope) and not selected_refs
        if physical:
            for agg in tree.find_all((exp.Sum, exp.Avg)):
                for col in agg.find_all(exp.Column):
                    if col.find_ancestor(exp.Cast) is not None:
                        continue
                    if origin := analysis.columns.get(id(col)):
                        if reason := aggregate_error(schema.get_table(origin[0]), origin[1]):
                            raise ValueError(reason)
            refs.update("table:" + table for table in analysis.tables)
            evidence = view.get("evidence", {})
            models = {
                evidence[ref]["payload"]["model"] for ref in selected_refs | refs if ref in evidence
            }
            if len(models) > 1:
                raise ValueError("不能混用不同模型的关联")
        else:
            refs.update(
                check_mapping(
                    tree, analysis, view, selected_refs, dialect=dialect, joins=refs, hits=hits,
                    live_schema=schema,
                )
            )
        result["dependency_digest"] = dependencies(
            view, refs | selected_refs, live_schema=schema,
            release_id=release_id, published_digest=published_digest,
        )
        catalog.update(
            passed=True,
            detail=" · ".join(["已核对指定口径与映射", *sorted(hits)])
            if selected_refs
            else "仅核对指定物理表列" if physical else "仅核对物理列与映射，未指定业务口径",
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
    if warnings:
        result["warnings"] = warnings
    return result, sorted(refs)
