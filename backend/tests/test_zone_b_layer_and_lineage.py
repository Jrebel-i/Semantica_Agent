import json

import pytest
import yaml

from semantica_agent.modules.warehouse import published_lineage
from semantica_agent.modules.warehouse.lineage_parser import (
    parse_zone_b_lineage,
    split_sql_statements,
)
from semantica_agent.modules.warehouse.parser import parse_zone_b_tables


@pytest.mark.parametrize(
    "name, upstream, value, source",
    [
        ("dm.ods_a", " business ", "business", "upstream"),
        ("dm.ods_a", " ", "DM", "database_rule"),
        ("dimensions.a", None, "DIM", "database_rule"),
        ("other.DwD_a", None, "DWD", "naming_rule"),
        ("other.dm2_a", None, "", "unknown"),
    ],
)
def test_layer_is_descriptive_only(name, upstream, value, source):
    (table,) = parse_zone_b_tables(
        raw_rows=[dict(table_fqn=f"hive.{name}", table_layer=upstream, column_name="id")],
        whitelist=["hive"],
    )
    doc = yaml.safe_load(table.b1_ossie_yaml)
    assert doc["table_layer"] == table.table_layer == value
    assert doc["table_layer_source"] == source
    assert not doc["grain_candidates"] and not doc["join_key_uniqueness_proven"]
    if source != "upstream":
        assert "layer:UNSPECIFIED" in table.policy_evidence


def test_previous_columns_do_not_generate_daily_diffs():
    (table,) = parse_zone_b_tables(
        raw_rows=[dict(table_fqn="hive.dm.a", column_name="id")],
        whitelist=["hive"],
        previous_tables_by_fqn={"hive.dm.a": {"columns": [{"column_name": "old"}]}},
    )
    assert table.field_diffs == []


def _parse(script, kind="spark", *, output=("id",), declared=None):
    tables = parse_zone_b_tables(
        raw_rows=[
            dict(table_fqn="hive.dw." + t, column_name=col, seq_no=i)
            for t in ("a", "b", "v", "out")
            for i, col in enumerate(output if t == "out" else ("id",), 1)
        ],
        whitelist=["hive"],
    )
    return parse_zone_b_lineage(
        project_id="p",
        parsed_tables=tables,
        raw_task_rows=[dict(task_id="1", task_name="job", task_type=kind, task_src=script,
                            output_table_name=declared)],
    )


def test_view_evidence_and_missing_dependencies_are_distinct():
    result = _parse(
        "CREATE TEMPORARY VIEW v AS SELECT id FROM dw.a;"
        "INSERT INTO dw.out SELECT v.id FROM v JOIN missing m ON v.id=m.id"
    )
    edges = json.loads(result.table_bundles["hive.dw.a"].b2_lineage_json)["edges"]
    assert {(e["source_kind"], e["target_kind"]) for e in edges} == {
        ("physical", "temporary_view"),
        ("physical", "physical"),
    }
    warnings = [d for d in result.tasks[0].diagnostics if d["code"] == "REF_UNRESOLVED"]
    assert len(warnings) == 1 and "missing" in warnings[0]["message"]
    output = json.loads(result.table_bundles["hive.dw.out"].b2_lineage_json)
    assert any(e["source_kind"] == "unresolved" for e in output["edges"])


@pytest.mark.parametrize("legacy", [False, True])
def test_published_trace_skips_internal_steps(monkeypatch, legacy):
    result = _parse("CREATE TEMP VIEW v AS SELECT id FROM dw.a;INSERT INTO dw.out SELECT id FROM v")
    catalog = {name: {"query_policy": "queryable", "name": name} for name in result.table_bundles}

    def bundle(session, view, entry):
        doc = json.loads(result.table_bundles[entry["name"]].b2_lineage_json)
        if legacy:
            for edge in doc["edges"]:
                edge.pop("source_kind")
                if edge.pop("target_kind") == "temporary_view":
                    edge.update(
                        target_resolution_status="unresolved",
                        resolution_warning="Temporary SQL view",
                    )
        return {"id"}, doc["edges"], {t["task_identity_key"]: t for t in doc["tasks"]}, ""

    monkeypatch.setattr(published_lineage, "_catalog", lambda *_: catalog)
    monkeypatch.setattr(published_lineage, "_bundle", bundle)
    args = dict(table_fqn="hive.dw.a", direction="downstream", include_etl_sql=False)
    trace = published_lineage.trace(None, {}, args)
    assert not trace["truncated"]
    assert [e["target_table_fqn"] for e in trace["edges"]] == ["hive.dw.out"]
    assert "internal_edges" not in trace


def test_unknown_edges_do_not_hide_later_physical_edges(monkeypatch):
    result = _parse("INSERT INTO dw.out SELECT id FROM dw.a")
    doc = json.loads(result.table_bundles["hive.dw.out"].b2_lineage_json)
    edge = doc["edges"][0]
    links = [
        dict(edge, source_raw_ref=f"missing{i}", source_table_fqn=None,
             source_resolution_status="unresolved", source_kind="unresolved")
        for i in range(110)
    ]
    links.append(edge)
    catalog = {name: {"query_policy": "queryable"} for name in result.table_bundles}
    tasks = {t["task_identity_key"]: t for t in doc["tasks"]}
    monkeypatch.setattr(published_lineage, "_catalog", lambda *_: catalog)
    monkeypatch.setattr(published_lineage, "_bundle", lambda *_: ({"id"}, links, tasks, ""))
    trace = published_lineage.trace(None, {}, dict(table_fqn="hive.dw.out", include_etl_sql=False))
    assert trace["truncated"]
    assert [e["source_table_fqn"] for e in trace["edges"]] == ["hive.dw.a"]


def test_spark_api_rebinds_only_its_receiver():
    result = _parse(
        'spark.table("dw.b");spark.table("dw.a").createOrReplaceTempView("v");'
        "INSERT INTO dw.out SELECT id FROM v;"
        'spark.table("dw.b").createOrReplaceTempView("v");'
        "INSERT INTO dw.out SELECT id FROM v"
    )
    assert [e.source_table_fqn for e in result.edges if e.target_table_fqn and e.source_column] == [
        "hive.dw.a",
        "hive.dw.b",
    ]
    assert result.tasks[0].temp_views == {"v": ["dw.b"]}


@pytest.mark.parametrize(
    "kind, wrapper", [("spark", 'spark.sql("{}")'), ("shell", 'submit_sql_and_wait "{}"')]
)
def test_spark_calls_and_wrapped_sql_share_ordered_bindings(kind, wrapper):
    script = "\n".join(
        [
            'spark.sql("SELECT id AS code FROM dw.a").createOrReplaceTempView("v")',
            wrapper.format("INSERT INTO dw.out SELECT code AS id FROM v"),
            'spark.read.option("dbtable", "dw.b").load().createOrReplaceTempView("v")',
            wrapper.format("INSERT INTO dw.out SELECT * FROM v"),
        ]
    )
    result = _parse(script, kind)
    assert result.tasks[0].parse_status == "parsed"
    assert [
        (e.source_table_fqn, e.source_column)
        for e in result.edges
        if e.target_table_fqn and e.source_column
    ] == [
        ("hive.dw.a", "id"),
        ("hive.dw.b", "id"),
    ]


def test_nested_star_aliases_reach_physical_columns():
    result = _parse(
        "CREATE TEMPORARY VIEW v AS SELECT * FROM dw.a;"
        "INSERT INTO dw.out SELECT n.code AS id FROM (SELECT id AS code FROM v) n"
    )
    assert [
        (e.source_column, e.target_column)
        for e in result.edges if e.target_table_fqn and e.source_kind == "physical"
    ] == [
        (None, None),
        ("id", "id"),
    ]


@pytest.mark.parametrize("quote", ["'", '"'])
def test_raw_trailing_backslash_does_not_expose_following_literals(quote):
    sql = r"SELECT r'abc;\', 'first@example.org', 'two@example.org'; SELECT 1".replace("'", quote)
    task = _parse(sql).tasks[0]
    assert len(task.b3_statements) == 2 and task.parse_status == "parsed"
    assert "example.org" not in task.b3_redacted_sql


@pytest.mark.parametrize("kind", ["spark", "shell"])
@pytest.mark.parametrize("receiver, expected", [
    ("spark.table('dw.b').select('id')", ["dw.b"]),
    ("spark.table('dw.b').transform(fn)", []),
    ("spark.sql('SELECT (id FROM dw.b')", []),
    ("unknown_df", []),
])
def test_complex_rebinding_never_reuses_old_view_or_physical_namesake(kind, receiver, expected):
    write = "INSERT INTO dw.out SELECT id FROM V"
    if kind == "shell":
        write = f'submit_sql_and_wait "{write}"'
    result = _parse(
        "spark.table('dw.a').createOrReplaceTempView('v')\n"
        f"{receiver}.createOrReplaceTempView('v')\n{write}", kind
    )
    assert result.tasks[0].temp_views == {"v": expected}
    assert len(result.tasks[0].b3_statements) == 3
    assert result.tasks[0].b3_statements[-1]["source_raw_refs"] == expected
    assert [e.source_table_fqn for e in result.edges if e.target_table_fqn and e.source_column] == [
        "hive." + source for source in expected
    ]


@pytest.mark.parametrize("definition", [
    "CREATE GLOBAL TEMP VIEW v AS SELECT id FROM dw.a",
    "spark.table('dw.a').createOrReplaceGlobalTempView('v')",
])
def test_global_local_and_physical_views_are_distinct(definition):
    result = _parse(
        definition + ";INSERT INTO dw.out SELECT id FROM v;"
        "CREATE TEMP VIEW v AS SELECT id FROM dw.b;"
        "INSERT INTO dw.out SELECT id FROM global_temp.v;INSERT INTO dw.out SELECT id FROM v"
    )
    assert result.tasks[0].temp_views == {"v": ["dw.b"], "global_temp.v": ["dw.a"]}
    assert [e.source_table_fqn for e in result.edges if e.target_table_fqn and e.source_column] == [
        "hive.dw.v", "hive.dw.a", "hive.dw.b"
    ]


def test_only_reachable_ctes_contribute_edges_and_diagnostics():
    result = _parse(
        "WITH spare AS (SELECT id FROM dw.a), bad AS (SELECT id FROM missing), "
        "x AS (SELECT id FROM dw.b), y AS (SELECT id FROM x) INSERT INTO dw.out SELECT id FROM y"
    )
    assert result.tasks[0].b3_statements[0]["source_raw_refs"] == ["dw.b"]
    assert not any(d["code"] == "REF_UNRESOLVED" for d in result.tasks[0].diagnostics)
    assert {(e.source_raw_ref, e.source_kind, e.target_raw_ref, e.target_kind)
            for e in result.edges if e.edge_level == "table"} == {
        ("hive.dw.b", "physical", "x", "cte"), ("x", "cte", "y", "cte"),
        ("y", "cte", "hive.dw.out", "physical"),
        ("hive.dw.b", "physical", "hive.dw.out", "physical"),
    }


def test_nested_cte_does_not_activate_a_shadowed_outer_definition():
    result = _parse(
        "WITH x AS (SELECT id FROM missing), y AS ("
        "WITH x AS (SELECT id FROM dw.b) SELECT id FROM x) "
        "INSERT INTO dw.out SELECT id FROM y"
    )
    assert result.tasks[0].b3_statements[0]["source_raw_refs"] == ["dw.b"]
    assert not any(e.source_kind == "unresolved" for e in result.edges)


def test_independent_read_does_not_inherit_insert_target():
    result = _parse(
        "spark.sql('WITH x AS (SELECT id FROM dw.a) SELECT id FROM x')\n"
        "spark.sql('INSERT INTO dw.out SELECT id FROM dw.b')"
    )
    assert {e.source_table_fqn for e in result.edges if e.target_table_fqn} == {"hive.dw.b"}


def test_derived_alias_takes_precedence_over_physical_short_name():
    result = _parse("INSERT INTO dw.out SELECT a.id FROM (SELECT id FROM dw.b) a "
                    "JOIN dw.a p ON a.id=p.id")
    assert [e.source_table_fqn for e in result.edges if e.source_column] == ["hive.dw.b"]


@pytest.mark.parametrize("output, expected", [(("code",), ["code"]), (("code", "id"), [])])
def test_insert_view_star_requires_matching_target_positions(output, expected):
    result = _parse("CREATE TEMP VIEW v AS SELECT id FROM dw.a;INSERT INTO dw.out SELECT * FROM v",
                    output=output)
    assert [
        e.target_column for e in result.edges if e.target_table_fqn and e.source_column
    ] == expected
    codes = {d["code"] for d in result.tasks[0].diagnostics}
    assert ("STAR_PROJECTION_COLUMN_UNKNOWN" in codes) == (not expected)


@pytest.mark.parametrize("positions", [(None, None), (1, 1), (2, 1)])
def test_star_uses_only_verified_target_order(positions):
    tables = parse_zone_b_tables(
        raw_rows=[
            dict(table_fqn="hive.dw.out", column_name=name, seq_no=seq)
            for name, seq in zip(("id", "code"), positions, strict=True)
        ] + [dict(table_fqn="hive.dw.a", column_name="id", seq_no=1)],
        whitelist=["hive"],
    )
    sql = "CREATE TEMP VIEW v AS SELECT id, id AS code FROM dw.a;INSERT INTO dw.out SELECT * FROM v"
    result = parse_zone_b_lineage(
        project_id="p", parsed_tables=tables,
        raw_task_rows=[dict(task_id="1", task_name="job", task_type="spark", task_src=sql)],
    )
    columns = [e.target_column for e in result.edges if e.target_table_fqn and e.source_column]
    assert columns == (["code", "id"] if positions == (2, 1) else [])


def test_derived_filters_and_joins_affect_outer_digest():
    tasks = [_parse(f"INSERT INTO dw.out SELECT d.id FROM (SELECT a.id FROM dw.a a "
                    f"JOIN dw.b b ON a.id=b.id+{join} WHERE a.id={value}) d").tasks[0]
             for join, value in [(1, 1), (1, 2), (2, 1)]]
    assert len({t.etl_ast_hash for t in tasks}) == 3
    assert tasks[0].b3_statements[0]["filter_predicates"] == ["a.id=1"]


def _output_columns(result):
    return [
        (e.source_table_fqn, e.source_column, e.target_column)
        for e in result.edges if e.target_table_fqn == "hive.dw.out" and e.edge_level == "column"
    ]


@pytest.mark.parametrize("comment", ["/* don't */", "/* /* it's */ ok */", "-- don't\n"])
def test_raw_string_and_comment_cannot_hide_following_email(comment):
    sql = rf"SELECT r'abc\', {comment} 'first@example.org' AS id FROM dw.a"
    task = _parse(sql).tasks[0]
    assert task.parse_status == "parsed"
    assert "first@example.org" not in task.b3_redacted_sql
    assert "<REDACTED:42f21dec>" in task.b3_statements[0]["redacted_sql"]


@pytest.mark.parametrize("kind", ["spark", "shell"])
@pytest.mark.parametrize("argument", ["'v',", "name='v'", "name = 'v',"])
@pytest.mark.parametrize("known", [True, False])
def test_rebinding_with_optional_call_syntax(kind, argument, known):
    receiver = "spark.table('dw.b').select('id')" if known else "unknown_df"
    write = "INSERT INTO dw.out SELECT id FROM v"
    call = f"spark.sql('{write}')" if kind == "spark" else f'submit_sql_and_wait "{write}"'
    result = _parse(
        "spark.table('dw.a').createOrReplaceTempView('v')\n"
        f"{receiver}.createOrReplaceTempView({argument})\n{call}", kind
    )
    assert result.tasks[0].temp_views == {"v": ["dw.b"] if known else []}
    assert _output_columns(result) == ([("hive.dw.b", "id", "id")] if known else [])


@pytest.mark.parametrize("source", [
    "global_temp.v", "global_temp.v JOIN dw.v p ON v.id=p.id",
    "dw.v p JOIN global_temp.v ON v.id=p.id",
])
def test_global_view_short_qualifier_precedes_physical_fallback(source):
    result = _parse("CREATE GLOBAL TEMP VIEW v AS SELECT id FROM dw.a;"
                    f"INSERT INTO dw.out SELECT v.id FROM {source}")
    assert _output_columns(result) == [("hive.dw.a", "id", "id")]


@pytest.mark.parametrize("query", [
    "SELECT (SELECT max(id) FROM x) AS id FROM dw.v",
    "SELECT x.id FROM dw.v, x",
])
def test_cte_in_scalar_projection_or_comma_join(query):
    result = _parse("WITH x AS (SELECT id FROM dw.b) INSERT INTO dw.out " + query)
    assert {e.source_table_fqn for e in result.edges if e.target_table_fqn and e.source_table_fqn
            and e.edge_level == "table"} == {"hive.dw.b", "hive.dw.v"}
    assert any(e.source_kind == "cte" and e.source_raw_ref == "x" for e in result.edges)
    assert _output_columns(result) == [("hive.dw.b", "id", "id")]


def test_scalar_without_output_name_does_not_invent_a_field():
    result = _parse("WITH x AS (SELECT id FROM dw.b) INSERT INTO dw.out "
                    "SELECT (SELECT max(id) FROM x) FROM dw.v")
    assert set(result.tasks[0].b3_statements[0]["source_raw_refs"]) == {"dw.b", "dw.v"}
    assert not _output_columns(result)


def test_merge_projection_comma_keeps_following_from_source():
    result = _parse("MERGE INTO dw.out t USING (SELECT id, id FROM dw.a) src "
                    "ON t.id=src.id WHEN MATCHED THEN DELETE")
    assert result.tasks[0].b3_statements[0]["source_raw_refs"] == ["dw.a"]


def test_non_relation_commas_do_not_activate_unused_ctes():
    result = _parse("WITH x AS (SELECT id FROM dw.b) INSERT INTO dw.out "
                    "SELECT id FROM dw.v WHERE id IN (1, x) ORDER BY id, x")
    assert result.tasks[0].b3_statements[0]["source_raw_refs"] == ["dw.v"]


@pytest.mark.parametrize("control", ["SET spark.foo=true", "USE dw", "CACHE TABLE dw.b"])
def test_only_data_statements_count_for_declared_output(control):
    script = f"{control}; SELECT id FROM dw.a;"
    result = _parse(script, declared="dw.out")
    assert _output_columns(result) == [("hive.dw.a", "id", "id")]
    assert [e.source_table_fqn for e in result.edges if e.edge_level == "table"] == ["hive.dw.a"]
    assert not _parse(script + "SELECT id FROM dw.b", declared="dw.out").edges
    write = _parse(script + "INSERT INTO dw.out SELECT id FROM dw.b", declared="dw.out")
    assert _output_columns(write) == [("hive.dw.b", "id", "id")]


def test_constant_derived_alias_shadows_physical_short_name():
    result = _parse("INSERT INTO dw.out SELECT a.id FROM (SELECT 1 AS id) a "
                    "JOIN dw.a p ON a.id=p.id")
    assert result.tasks[0].parse_status == "parsed"
    assert not _output_columns(result)


@pytest.mark.parametrize("output", [("id",), ("left_id", "right_id")])
def test_star_counts_both_instances_of_one_view(output):
    result = _parse("CREATE TEMP VIEW v AS SELECT id FROM dw.a;"
                    "INSERT INTO dw.out SELECT * FROM v x JOIN v y ON x.id=y.id", output=output)
    expected = [("hive.dw.a", "id", name) for name in output] if len(output) == 2 else []
    assert _output_columns(result) == expected
    codes = {d["code"] for d in result.tasks[0].diagnostics}
    assert ("STAR_PROJECTION_COLUMN_UNKNOWN" in codes) == (not expected)


def test_star_preserves_order_across_physical_and_derived_inputs():
    result = _parse("INSERT INTO dw.out SELECT * FROM dw.b x "
                    "JOIN (SELECT id FROM dw.a) y ON x.id=y.id", output=("first", "second"))
    assert _output_columns(result) == [
        ("hive.dw.b", "id", "first"), ("hive.dw.a", "id", "second")
    ]


@pytest.mark.parametrize("predicate", ["WHERE id={}", "JOIN dw.v p ON p.id={}"])
def test_digest_preserves_subquery_predicate_ownership(predicate):
    sql = ("INSERT INTO dw.out SELECT t.id FROM (SELECT id FROM dw.a {} ) t "
           "JOIN (SELECT id FROM dw.b {} ) u ON t.id<>u.id")
    clause = predicate.format(1)
    hashes = [_parse(sql.format(left, right)).tasks[0].etl_ast_hash for left, right in [
        (clause, predicate.format(2)), (predicate.format(2), clause), (clause, ""), ("", clause)
    ]]
    assert None not in hashes and len(set(hashes)) == 4


def test_spark_raw_regex_comments_and_escaped_quotes():
    sql = r"""SELECT regexp_replace(id, r'[;()]\\', 'it\'s;(') AS id FROM dw.a /* '; */"""
    for statement in (sql, r"SELECT r'abc\' AS val FROM dw.a -- ( ;" + "\n"):
        script = statement + "; SELECT 1"
        assert len(split_sql_statements(script)) == 2
        assert _parse(script).tasks[0].parse_status == "parsed"
    shell = r'''submit_sql_and_wait "INSERT INTO dw.out SELECT 'it\'s;(' AS tag, id FROM dw.a"'''
    task = _parse(shell, "shell").tasks[0]
    assert task.parse_status == "parsed"
    assert task.b3_statements[0]["source_raw_refs"] == ["dw.a"]
    assert _parse("SELECT id FROM dw.a; -- '; (").tasks[0].parse_status == "parsed"
    for broken in ("SELECT (id FROM dw.a", "SELECT 'broken", "SELECT 1 /* open"):
        assert _parse(broken).tasks[0].parse_status == "unknown"


def test_comment_redaction_isolation_with_raw_strings_and_apostrophes():
    sql1 = r"SELECT r'abc\', /* don't 'first@example.org' */ id FROM dw.a"
    res1 = _parse(sql1)
    assert res1.tasks[0].parse_status == "parsed"
    assert "first@example.org" not in res1.tasks[0].b3_statements[0]["redacted_sql"]
    assert "<REDACTED:" in res1.tasks[0].b3_statements[0]["redacted_sql"]

    sql2 = r"SELECT r'abc\', /* password=' */ 'first@example.org' AS id FROM dw.a"
    res2 = _parse(sql2)
    assert res2.tasks[0].parse_status == "parsed"
    assert "first@example.org" not in res2.tasks[0].b3_statements[0]["redacted_sql"]


@pytest.mark.parametrize("kind", ["spark", "shell"])
@pytest.mark.parametrize(
    "rebind",
    [
        "spark.sql('TABLE dw.b').createOrReplaceTempView(name='v',)",
        "unknown_df.createOrReplaceTempView(name=r'v',)",
    ],
)
def test_unknown_rebind_clears_previous_temp_view(kind, rebind):
    script = "\n".join(
        [
            "spark.table('dw.a').createOrReplaceTempView('v')",
            rebind,
            "spark.sql('INSERT INTO dw.out SELECT id FROM v')",
        ]
    )
    res = _parse(script, kind)
    assert not _output_columns(res)
    assert res.tasks[0].temp_views.get("v") == []


def test_global_temp_view_alias_and_case_precedence():
    aliased = _parse(
        "CREATE GLOBAL TEMP VIEW v AS SELECT id FROM dw.a;"
        "INSERT INTO dw.out SELECT v.id FROM global_temp.v g JOIN dw.v ON g.id=v.id"
    )
    assert _output_columns(aliased) == [("hive.dw.v", "id", "id")]

    unaliased = _parse(
        "CREATE GLOBAL TEMP VIEW v AS SELECT id FROM dw.a;"
        "INSERT INTO dw.out SELECT V.id FROM global_temp.v JOIN dw.V p ON global_temp.v.id=p.id"
    )
    assert _output_columns(unaliased) == [("hive.dw.a", "id", "id")]


def test_predicate_subquery_isolates_alias_and_preserves_cte():
    sql = (
        "WITH x AS (SELECT id FROM dw.b) "
        "INSERT INTO dw.out SELECT v.id FROM dw.v v "
        "WHERE v.id=(SELECT max(v.id) FROM dw.a v, x WHERE v.id=x.id)"
    )
    res = _parse(sql)
    assert res.tasks[0].parse_status == "parsed"
    assert _output_columns(res) == [("hive.dw.v", "id", "id")]
    sources = {
        e.source_table_fqn
        for e in res.edges
        if e.edge_level == "table" and e.target_table_fqn == "hive.dw.out"
    }
    assert {"hive.dw.v", "hive.dw.a", "hive.dw.b"} <= sources


def test_spark_sql_trailing_comma_prevents_stale_backfill():
    script = (
        "spark.sql('SELECT id FROM dw.a')\n"
        "spark.sql('INSERT INTO dw.out SELECT id FROM dw.b',)\n"
    )
    res = _parse(script, "spark", declared="dw.out")
    assert res.tasks[0].parse_status == "parsed"
    assert _output_columns(res) == [("hive.dw.b", "id", "id")]

    dynamic = "spark.sql('SELECT id FROM dw.a')\nspark.sql(dynamic_sql)\n"
    res2 = _parse(dynamic, "spark", declared="dw.out")
    assert not _output_columns(res2)


def test_derived_alias_case_and_using_star_expansion():
    const_sql = (
        "INSERT INTO dw.out SELECT A.id FROM (SELECT 1 AS id) A JOIN dw.A p ON A.id=p.id"
    )
    res1 = _parse(const_sql)
    assert res1.tasks[0].parse_status == "parsed"
    assert not _output_columns(res1)

    using_sql = (
        "CREATE TEMP VIEW v AS SELECT id FROM dw.a;"
        "INSERT INTO dw.out SELECT * FROM v x JOIN v y USING (id)"
    )
    res2 = _parse(using_sql, output=("left_id", "right_id"))
    assert not _output_columns(res2)
    assert any(d["code"] == "STAR_PROJECTION_COLUMN_UNKNOWN" for d in res2.tasks[0].diagnostics)


def test_ast_digest_binds_subquery_predicates_to_sources():
    sql_ab = (
        "INSERT INTO dw.out SELECT count(*) AS id "
        "FROM (SELECT id FROM dw.a WHERE id=1) t "
        "JOIN (SELECT id FROM dw.b WHERE id=2) u ON t.id<>u.id"
    )
    sql_ba = (
        "INSERT INTO dw.out SELECT count(*) AS id "
        "FROM (SELECT id FROM dw.b WHERE id=1) t "
        "JOIN (SELECT id FROM dw.a WHERE id=2) u ON t.id<>u.id"
    )
    h1 = _parse(sql_ab).tasks[0].etl_ast_hash
    h2 = _parse(sql_ba).tasks[0].etl_ast_hash
    assert h1 and h2 and h1 != h2


def test_r4_structural_root_causes():
    # B1: comment between secret key and value
    for secret_sql in (
        "SET password=/*pin*/NotForDisplay; INSERT INTO dw.out SELECT id FROM dw.a;",
        "SET password=/* don't */'NotForDisplay'; INSERT INTO dw.out SELECT id FROM dw.a;",
    ):
        res = _parse(secret_sql)
        assert res.tasks[0].parse_status == "parsed"
        assert "NotForDisplay" not in res.tasks[0].b3_redacted_sql

    # B2: multiline comment, u-prefix, and CREATE TEMP VIEW AS TABLE rebinds
    for kind in ("spark", "shell"):
        for rebind in (
            "unknown_df.createOrReplaceTempView(name=r'v', # name\n)",
            "unknown_df.createOrReplaceTempView(name=u'v',)",
            "spark.sql('CREATE OR REPLACE TEMP VIEW v AS TABLE dw.b')",
        ):
            script = (
                "spark.table('dw.a').createOrReplaceTempView('v')\n"
                + rebind
                + "\nspark.sql('INSERT INTO dw.out SELECT id FROM v')"
            )
            res = _parse(script, kind)
            assert not _output_columns(res), (kind, rebind)
            assert res.tasks[0].temp_views.get("v") == [], (kind, rebind)

    # B3: backticked explicit alias hides implicit short name
    bt = _parse(
        "CREATE GLOBAL TEMP VIEW v AS SELECT id FROM dw.a;"
        "INSERT INTO dw.out SELECT v.id FROM global_temp.v AS `g` JOIN dw.v ON g.id=v.id"
    )
    assert _output_columns(bt) == [("hive.dw.v", "id", "id")]

    # B4: derived table inside WHERE predicate subquery cannot pollute outer alias
    nested = _parse(
        "WITH x AS (SELECT id FROM dw.b) INSERT INTO dw.out SELECT v.id FROM dw.v v "
        "WHERE v.id=(SELECT max(v.id) FROM (SELECT id FROM dw.a) v, x WHERE v.id=x.id)"
    )
    assert _output_columns(nested) == [("hive.dw.v", "id", "id")]
    sources = {
        e.source_table_fqn
        for e in nested.edges
        if e.edge_level == "table" and e.target_table_fqn == "hive.dw.out"
    }
    assert {"hive.dw.v", "hive.dw.a", "hive.dw.b"} <= sources

    # B5: spaced spark.sql, shell dynamic spark.sql, and spark.sql CACHE TABLE
    for kind in ("spark", "shell"):
        spaced = (
            "spark.sql('SELECT id FROM dw.a')\n"
            "spark.sql ('INSERT INTO dw.out SELECT id FROM dw.b',)\n"
        )
        res = _parse(spaced, kind, declared="dw.out")
        assert _output_columns(res) == [("hive.dw.b", "id", "id")]
        dyn = "spark.sql('SELECT id FROM dw.a')\nspark.sql(dynamic_sql)\n"
        assert not _output_columns(_parse(dyn, kind, declared="dw.out"))
    cache_ok = _parse(
        "spark.sql('SELECT id FROM dw.a')\nspark.sql('CACHE TABLE dw.b')\n",
        "spark",
        declared="dw.out",
    )
    assert _output_columns(cache_ok) == [("hive.dw.a", "id", "id")]

    # B6: nested USING/NATURAL diagnostics and LEFT SEMI/ANTI JOIN star safety
    for join_sql in (
        "CREATE TEMP VIEW v AS SELECT id FROM dw.a;"
        "INSERT INTO dw.out SELECT t.id FROM (SELECT * FROM v x JOIN v y USING(id)) t",
        "CREATE TEMP VIEW v AS SELECT id FROM dw.a;"
        "INSERT INTO dw.out SELECT t.id FROM (SELECT * FROM v x NATURAL JOIN v y) t",
    ):
        res = _parse(join_sql)
        assert any(d["code"] == "STAR_PROJECTION_COLUMN_UNKNOWN" for d in res.tasks[0].diagnostics)
    for semi in ("LEFT SEMI JOIN", "LEFT ANTI JOIN"):
        res = _parse(
            f"CREATE TEMP VIEW v AS SELECT id FROM dw.a;"
            f"INSERT INTO dw.out SELECT * FROM v x {semi} v y ON x.id=y.id",
            output=("left_id", "right_id"),
        )
        assert not _output_columns(res)
        assert any(d["code"] == "STAR_PROJECTION_COLUMN_UNKNOWN" for d in res.tasks[0].diagnostics)

    # B7: multi-table subquery alias->table binding affects AST hash
    q1 = (
        "INSERT INTO dw.out SELECT count(*) AS id "
        "FROM (SELECT id FROM dw.v WHERE id=3) t "
        "JOIN (SELECT x.id FROM dw.a x JOIN dw.b y ON x.id<>y.id WHERE x.id=1) u ON t.id=u.id"
    )
    q2 = q1.replace("dw.a x JOIN dw.b y", "dw.b x JOIN dw.a y")
    r1, r2 = _parse(q1), _parse(q2)
    assert r1.tasks[0].etl_ast_hash != r2.tasks[0].etl_ast_hash
    b1 = r1.table_bundles["hive.dw.out"].etl_ast_hash
    b2 = r2.table_bundles["hive.dw.out"].etl_ast_hash
    assert b1 != b2


def test_r5_edge_cases():
    # B1: Bearer after comment between key and value
    for kind in ("spark", "shell"):
        sql = (
            "SET authorization=/*pin*/Bearer NotForDisplay; "
            "INSERT INTO dw.out SELECT id FROM dw.a;"
        )
        if kind == "shell":
            sql = f'submit_sql_and_wait "{sql}"'
        res = _parse(sql, kind)
        assert "NotForDisplay" not in res.tasks[0].b3_redacted_sql
        assert "Bearer <REDACTED:" in res.tasks[0].b3_redacted_sql

    # B2: leading comment before CREATE TEMP VIEW AS TABLE and comment paren in shell
    for kind in ("spark", "shell"):
        for rebind in (
            "spark.sql('/* refresh */ CREATE OR REPLACE TEMP VIEW v AS TABLE dw.b')",
            "unknown_df.createOrReplaceTempView( # name )\n    name=u'v'\n)",
        ):
            script = (
                "spark.table('dw.a').createOrReplaceTempView('v')\n"
                + rebind
                + "\nspark.sql('INSERT INTO dw.out SELECT id FROM v')"
            )
            res = _parse(script, kind)
            assert not _output_columns(res), (kind, rebind)
            assert res.tasks[0].temp_views.get("v") == [], (kind, rebind)

    # B3: backticked keyword alias hides implicit short name
    for kw in ("left", "order", "group"):
        res = _parse(
            f"CREATE GLOBAL TEMP VIEW v AS SELECT id FROM dw.a;"
            f"INSERT INTO dw.out SELECT v.id FROM global_temp.v AS `{kw}` "
            f"JOIN dw.v ON `{kw}`.id=v.id"
        )
        assert _output_columns(res) == [("hive.dw.v", "id", "id")], kw

    # B5: same-line, assignment, and unknown-receiver tempview prevent stale backfill
    dyn_view = (
        "spark.sql('SELECT id FROM dw.a')\n"
        "spark.sql(dynamic_sql).createOrReplaceTempView('v')"
    )
    for kind, script in (
        ("shell", "spark.sql('SELECT id FROM dw.a'); spark.sql(dynamic_sql)"),
        ("shell", "spark.sql('SELECT id FROM dw.a')\nresult = spark.sql(dynamic_sql)"),
        ("spark", dyn_view),
        ("shell", dyn_view),
    ):
        assert not _output_columns(_parse(script, kind, declared="dw.out")), (kind, script)

    # B7: multi-table subquery over derived tables binds physical sources in AST digest
    q1 = (
        "INSERT INTO dw.out SELECT count(*) AS id "
        "FROM (SELECT id FROM dw.v WHERE id=3) t "
        "JOIN (SELECT x.id FROM (SELECT id FROM dw.a) x "
        "JOIN (SELECT id FROM dw.b) y ON x.id<>y.id WHERE x.id=1) u ON t.id=u.id"
    )
    q2 = q1.replace("dw.a) x JOIN (SELECT id FROM dw.b) y", "dw.b) x JOIN (SELECT id FROM dw.a) y")
    r1, r2 = _parse(q1), _parse(q2)
    assert r1.tasks[0].etl_ast_hash != r2.tasks[0].etl_ast_hash
    assert (
        r1.table_bundles["hive.dw.out"].etl_ast_hash
        != r2.table_bundles["hive.dw.out"].etl_ast_hash
    )


def test_r6_edge_cases():
    # B1: Bearer separated by comment from its secret token
    for kind in ("spark", "shell"):
        sql = (
            "SET authorization=/*pin*/Bearer/*scope*/NotForDisplay; "
            "INSERT INTO dw.out SELECT id FROM dw.a;"
        )
        if kind == "shell":
            sql = f'submit_sql_and_wait "{sql}"'
        res = _parse(sql, kind)
        assert "NotForDisplay" not in res.tasks[0].b3_redacted_sql

    # B2: triple-quoted spark.sql rebind clears stale mapping
    for kind in ("spark", "shell"):
        script = (
            "spark.table('dw.a').createOrReplaceTempView('v')\n"
            "spark.sql('''/* refresh */ CREATE OR REPLACE TEMP VIEW v AS TABLE dw.b''')\n"
            "spark.sql('INSERT INTO dw.out SELECT id FROM v')"
        )
        res = _parse(script, kind)
        assert not _output_columns(res), kind
        assert res.tasks[0].temp_views.get("v") == [], kind

    # B3: AS directly followed by backticked keyword alias
    for kw in ("left", "order", "group"):
        res = _parse(
            f"CREATE GLOBAL TEMP VIEW v AS SELECT id FROM dw.a;"
            f"INSERT INTO dw.out SELECT v.id FROM global_temp.v AS`{kw}` "
            f"JOIN dw.v ON `{kw}`.id=v.id"
        )
        assert _output_columns(res) == [("hive.dw.v", "id", "id")], kw

    # B5: Python comment with unmatched paren after dynamic spark.sql still blocks backfill
    for kind in ("spark", "shell"):
        for script in (
            "spark.sql('SELECT id FROM dw.a')\nresult = spark.sql(dynamic_sql) # )",
            "spark.sql('SELECT id FROM dw.a'); spark.sql(dynamic_sql) # )",
        ):
            assert not _output_columns(_parse(script, kind, declared="dw.out")), (kind, script)

    # B7: multi-source derived table without local predicate still binds projection source
    q1 = (
        "INSERT INTO dw.out SELECT count(*) AS id "
        "FROM (SELECT id FROM dw.v WHERE id=3) t "
        "JOIN (SELECT d.id FROM (SELECT x.id FROM dw.a x CROSS JOIN dw.b y) d "
        "WHERE d.id=1) u ON t.id=u.id"
    )
    q2 = q1.replace("dw.a x CROSS JOIN dw.b y", "dw.b x CROSS JOIN dw.a y")
    r1, r2 = _parse(q1), _parse(q2)
    assert r1.tasks[0].etl_ast_hash != r2.tasks[0].etl_ast_hash
    assert (
        r1.table_bundles["hive.dw.out"].etl_ast_hash
        != r2.table_bundles["hive.dw.out"].etl_ast_hash
    )


def test_r7_closed_edge_cases():
    # B1: literal value "beArEr" after Bearer or password is still redacted
    for kind in ("spark", "shell"):
        for sql in (
            "SET authorization=/*pin*/Bearer/*scope*/beArEr; "
            "INSERT INTO dw.out SELECT id FROM dw.a;",
            "SET password=/*pin*/beArEr; INSERT INTO dw.out SELECT id FROM dw.a;",
        ):
            src = f'submit_sql_and_wait "{sql}"' if kind == "shell" else sql
            res = _parse(src, kind)
            assert "beArEr" not in res.tasks[0].b3_redacted_sql, (kind, sql)

    # B2: multiline triple-quoted with comment paren in Shell and static f-string
    for kind in ("spark", "shell"):
        for rebind in (
            "spark.sql('''\n/* refresh ) */\nCREATE OR REPLACE TEMP VIEW v AS TABLE dw.b\n''')",
            'spark.sql("""\n/* refresh ) */\nCREATE OR REPLACE TEMP VIEW v AS TABLE dw.b\n""")',
            "spark.sql(f'''CREATE OR REPLACE TEMP VIEW v AS TABLE dw.b''')",
        ):
            script = (
                "spark.table('dw.a').createOrReplaceTempView('v')\n"
                + rebind
                + "\nspark.sql('INSERT INTO dw.out SELECT id FROM v')"
            )
            res = _parse(script, kind)
            assert not _output_columns(res), (kind, rebind)
            assert res.tasks[0].temp_views.get("v") == [], (kind, rebind)

    # B3: unquoted keyword alias after explicit AS hides implicit short name
    for kw in ("order", "group"):
        res = _parse(
            f"CREATE GLOBAL TEMP VIEW v AS SELECT id FROM dw.a;"
            f"INSERT INTO dw.out SELECT v.id FROM global_temp.v AS {kw} "
            f"JOIN dw.v ON `{kw}`.id=v.id"
        )
        assert _output_columns(res) == [("hive.dw.v", "id", "id")], kw

    # B5: multiline commented dynamic spark.sql blocks backfill in Spark & Shell
    for kind in ("spark", "shell"):
        script = "spark.sql('SELECT id FROM dw.a')\n(spark.sql # )\n (dynamic_sql)) # )"
        assert not _output_columns(_parse(script, kind, declared="dw.out")), kind

    # B7: qualified star in multi-source derived table still distinguishes swapped sources
    q1 = (
        "INSERT INTO dw.out SELECT count(*) AS id "
        "FROM (SELECT id FROM dw.v WHERE id=3) t "
        "JOIN (SELECT d.id FROM (SELECT x.* FROM dw.a x CROSS JOIN dw.b y) d "
        "WHERE d.id=1) u ON t.id=u.id"
    )
    q2 = q1.replace("dw.a x CROSS JOIN dw.b y", "dw.b x CROSS JOIN dw.a y")
    r1, r2 = _parse(q1), _parse(q2)
    assert r1.tasks[0].etl_ast_hash != r2.tasks[0].etl_ast_hash
    assert (
        r1.table_bundles["hive.dw.out"].etl_ast_hash
        != r2.table_bundles["hive.dw.out"].etl_ast_hash
    )
