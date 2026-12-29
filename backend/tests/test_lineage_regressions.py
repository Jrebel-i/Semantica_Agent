"""Regression checks for the static parser and snapshot graph."""

import json
from dataclasses import asdict
from itertools import product

from hypothesis import given, settings
from hypothesis import strategies as st

from semantica_agent.modules.warehouse.lineage_parser import (
    SnapshotRefCatalog,
    build_lineage_graph_view,
    extract_shell_statements,
    parse_sql_statement_static,
    parse_zone_b_lineage,
    split_sql_statements,
)
from semantica_agent.modules.warehouse.parser import parse_zone_b_tables


def test_no_sensitive_previews_in_task_or_statement():
    result = parse_zone_b_lineage(
        project_id="demo",
        parsed_tables=[],
        raw_task_rows=[
            dict(
                task_id="1",
                task_type="spark_sql",
                task_src=(
                    "SET secret='x''demo-private-escaped'; "
                    'SET contact="demo-private@example.org"; '
                    "SET api_key='demo-private-setting'; SELECT 1; "
                    "-- Authorization: Bearer demo-private-auth"
                ),
            ),
            dict(
                task_id="2",
                task_type="shell",
                task_src="""export API_KEY="demo-private-shell"
export COPY=$API_KEY
DB=warehouse
CMD=$(helper demo-private-command)
mysql -e "SELECT '$COPY' AS label FROM $DB.t"
""",
            ),
        ],
    )
    assert len(result.tasks) == 2
    for task in result.tasks:
        assert "demo-private" not in str(asdict(task))
    shell = next(t for t in result.tasks if t.task_id == "2")
    assert shell.resolved_variables["DB"] == "warehouse"
    assert shell.unresolved_variables
    assert "<REDACTED:" in str(shell.b3_statements)


@settings(derandomize=True, max_examples=40)
@given(
    key=st.sampled_from(["API_KEY", "PASSWORD", "APP_SECRET", "TOKEN", "ACCESS_KEY"]),
    suffix=st.text(alphabet="abcdefgh0123456789", min_size=4, max_size=32),
)
def test_all_task_previews_redact_values_before_recording_derived_fields(key, suffix):
    marker = "demo-private-" + suffix
    sql = f"SET {key}='{marker}'; SELECT a.id FROM db.a"
    shell = f'export {key}="{marker}"\nCOPY=${key}\nmysql -e "SELECT a.id FROM db.a"'
    result = parse_zone_b_lineage(
        project_id="demo",
        parsed_tables=[],
        raw_task_rows=[
            dict(task_id="1", task_type="spark_sql", task_src=sql),
            dict(task_id="2", task_type="shell", task_src=shell),
        ],
    )
    assert len(result.tasks) == 2
    for task in result.tasks:
        assert marker not in str(asdict(task))
        assert any("db.a" in s["source_raw_refs"] for s in task.b3_statements)


@settings(derandomize=True, max_examples=20)
@given(st.integers(min_value=0, max_value=10000))
def test_shell_entrypoints_preserve_sql_order_locations_and_first_unresolved_reference(value):
    prefix = "DB=wh\nSRC='${DB}.t'\n"
    sql = f"SELECT id FROM $SRC; SELECT ${{EMPTY:-{value}}}, $M, $M FROM `wh.t`"
    for command, dialect in (
        ('mysql -e "{}"', "mysql"),
        ('beeline --execute="{}"', "hive"),
        ('submit_sql_and_wait("{}")', "spark"),
        ("mysql <<EOF\n{}\nEOF", "mysql"),
        ("beeline <<EOF\n{}\nEOF", "hive"),
        ("submit_sql_and_wait <<EOF\n{}\nEOF", "spark"),
        ("read <<EOF\n{}\nEOF", "sql"),
    ):
        script = prefix + command.format(sql)
        statements, _, unresolved, _, diagnostics = extract_shell_statements(script)
        line = 4 if "<<" in command else 3
        assert [(s.statement_index, s.start_line, s.end_line, s.dialect) for s in statements] == [
            (i, line, line, dialect) for i in (1, 2)
        ]
        assert [s.redacted_sql for s in statements] == [
            "SELECT id FROM wh.t",
            f"SELECT {value}, $M, $M FROM `wh.t`",
        ]
        assert statements[1].macros == unresolved == ["$M"]
        assert [(d["variable"], d["line"]) for d in diagnostics] == [("$M", 3)]


def test_upgrade_scrubs_historical_task_previews(tmp_path):
    import sqlite3

    from alembic import command

    from semantica_agent.db.migrate import build_alembic_config

    db = tmp_path / "legacy.db"
    cfg = build_alembic_config(f"sqlite:///{db}")
    command.upgrade(cfg, "0021_zone_b_lineage_and_b3")
    with sqlite3.connect(db) as conn:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("""INSERT INTO projects
            (project_id,name,project_type,neo4j_db,milvus_collection,status,
             provision_state_json,owner_token,created_at,updated_at)
            VALUES ('p','fixture','warehouse','p','p','active','{}','p',
                    CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        conn.execute("""INSERT INTO dtb_pull_batches
            (batch_id,project_id,trigger_mode,triggered_by_user_id,status,current_stage,
             scope_snapshot_json,scope_hash,deadline_at,started_at,created_at,updated_at)
            VALUES ('b','p','manual','fixture','succeeded','done','{}','hash',
                    CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP,CURRENT_TIMESTAMP)""")
        # Raw values may be inherited by other tasks, a table or an edge in the same batch.
        labels = ("API_KEY", "APP_SECRET", "TOKEN")
        previews = []
        for index, label in enumerate(labels):
            suffix = f"-{index}" if index else ""
            shell = f"demo-private{suffix}-shell"
            command_text = f"$(helper demo-private-{index})"
            macros = [
                f"SET api_key='demo-private{suffix}-setting'",
                f"SET contact='demo-private{suffix}@example.org'",
            ]
            preview = f"SELECT '{shell}' AS value"
            previews.extend([preview, command_text, *macros])
            conn.execute(
                """INSERT INTO zone_b_task_snapshots
                (snapshot_task_id,project_id,batch_id,task_id,task_identity_key,raw_static_hash,
                 created_at,resolved_variables_json,unresolved_variables_json,b3_statements_json,
                 b3_redacted_sql,diagnostics_json,temp_views_json)
                VALUES (?,'p','b',?,?,'h',CURRENT_TIMESTAMP,?,?,?,?,?,?)""",
                (
                    index,
                    index,
                    index,
                    json.dumps({label: shell, "DB": "warehouse"}),
                    json.dumps([command_text]),
                    json.dumps([{"macros": macros}]),
                    preview,
                    json.dumps([{"message": command_text}]),
                    json.dumps({"v": preview}),
                ),
            )
        all_values = "\n".join(previews)
        copies = json.dumps([{"message": all_values}])
        conn.execute(
            """INSERT INTO zone_b_table_snapshots
            (snapshot_table_id,project_id,batch_id,catalog_name,database_name,table_name,
             table_fqn,query_policy,b1_ossie_yaml,b1_sha256,schema_core_hash,schema_meta_hash,
             created_at,b3_etl_sql,b2_lineage_json,lineage_diagnostics_json)
            VALUES ('t','p','b','c','d','t','c.d.t','allow','','h','h','h',
                    CURRENT_TIMESTAMP,?,?,?)""",
            (all_values, copies, copies),
        )
        conn.execute(
            """INSERT INTO zone_b_lineage_edges
            (edge_id,project_id,batch_id,edge_level,evidence_source,source_raw_ref,target_raw_ref,
             created_at,expression_redacted,resolution_warning)
            VALUES ('e','p','b','table','sql','a','b',CURRENT_TIMESTAMP,?,?)""",
            (all_values, all_values),
        )
    # Verify the scrub at its historical boundary. The PG-only head rejects
    # databases that still contain a legacy storage registration.
    command.upgrade(cfg, "0022_scrub_b3_previews")
    with sqlite3.connect(db) as conn:
        rows = conn.execute("SELECT * FROM zone_b_task_snapshots").fetchall()
        assert len(rows) == len(labels)
        for row in rows:
            assert "demo-private" not in str(row)
            assert "warehouse" in str(row)
            assert str(row).count("<REDACTED:") == 7
        for query in (
            "SELECT b3_etl_sql,b2_lineage_json,lineage_diagnostics_json "
            "FROM zone_b_table_snapshots",
            "SELECT expression_redacted,resolution_warning FROM zone_b_lineage_edges",
        ):
            (row,) = conn.execute(query).fetchall()
            for value in row:
                assert "demo-private" not in value
                assert value.count("<REDACTED:") == len(previews)
    import pytest

    with pytest.raises(RuntimeError, match="PostgreSQL-only upgrade blocked"):
        command.upgrade(cfg, "head")


def _parse(sql, **kwargs):
    return parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=1,
        dialect="spark",
        extractor="spark",
        raw_sql=sql,
        **kwargs,
    )


def test_statement_boundaries_keep_comments_and_original_code_lines():
    for comment, value, newline in product(
        ("", "-- ; ignored", "/* ;\n' ; */", "/* one */ -- two;"),
        ("'a;b'", '"a;b"', "'it''s;ok'", "'a\\';b'", '"a\\\n;\nb"', "a /* ; */"),
        ("\n", "\r\n"),
    ):
        prefix = newline + comment + newline
        first = prefix + f"SELECT {value}"
        start, end = prefix.count("\n") + 1, first.count("\n") + 1
        for closing in ("", ";"):
            assert split_sql_statements(first + ";" + newline + "SELECT 2" + closing) == [
                (start, end, first.strip()),
                (end + 1, end + 1, "SELECT 2"),
            ]
        for unfinished in ("'x;y", '"x;y', "/*x;y", "--x;y"):
            rest = "SELECT " + unfinished
            assert split_sql_statements(first + ";" + rest)[-1] == (end, end, rest)


def test_repeated_view_aliases_expand_each_physical_source_once():
    class Sources(list):
        scans = 0

        def __iter__(self):
            self.scans += 1
            return super().__iter__()

    for size in (1, 4, 96):
        script = "\n".join(
            f'spark.table("dw.t{i}").createOrReplaceTempView("v")' for i in range(size)
        )
        script += '\noption("dbtable","dw.first")\n' + script
        _, _, _, views, _ = extract_shell_statements(script)
        assert views == {"v": [f"dw.t{size - 1}"]}
        # Exercise the independent multi-source expansion bound with explicit bindings.
        expected = ["dw.first", *(f"dw.t{i}" for i in range(size))]
        sources = Sources(expected)
        aliases = " JOIN ".join(f"v x{i}" for i in range(size))
        stmt = _parse(f"SELECT x0.id, x{size - 1}.qty FROM {aliases}", temp_views={"v": sources})
        assert stmt.source_raw_refs == expected
        assert [(p.source_raw_ref, p.source_column) for p in stmt.projections] == [
            (expected[-1], "id"),
            (expected[-1], "qty"),
        ]
        assert sources.scans <= 1


def test_join_without_alias_does_not_consume_join_keyword():
    for sources in ("db.a JOIN db.b", "db.a a JOIN db.b AS b"):
        stmt = _parse(f"INSERT INTO db.t SELECT a.id,b.qty FROM {sources} ON a.id=b.id")
        assert stmt.source_raw_refs == ["db.a", "db.b"]
        assert [(p.source_raw_ref, p.source_column) for p in stmt.projections] == [
            ("db.a", "id"),
            ("db.b", "qty"),
        ]
    unknown = _parse("SELECT missing.qty FROM db.a")
    assert not any(p.source_raw_ref for p in unknown.projections)


def test_string_literals_do_not_create_column_dependencies():
    for literal in ("'a.def'", '"a.def"', "'hello ''a.def'''", "'(a.def, FROM'", '"a.def, )"'):
        stmt = _parse(f"SELECT {literal} AS label,concat({literal},a.name) AS greeting FROM db.a")
        assert [
            (p.source_raw_ref, p.source_column) for p in stmt.projections if p.source_column
        ] == [("db.a", "name")]


def test_aliases_and_quoted_constants_leave_join_dependencies_unchanged():
    for (left, a), (right, b), join, literal in product(
        (("", "a"), (" a", "a"), (" AS a", "a"), (" x", "x"), (" AS x", "x")),
        (("", "b"), (" b", "b"), (" AS b", "b"), (" y", "y"), (" AS y", "y")),
        ("JOIN", "LEFT JOIN", "INNER JOIN"),
        ("'{a}.fake'", '"{b}.other"', "'{a}.id ''{b}.id'''"),
    ):
        statement = _parse(
            f"SELECT {a}.id,concat({literal.format(a=a, b=b)},{b}.qty) AS label "
            f"FROM db.a{left} {join} db.b{right} ON {a}.id={b}.id"
        )
        assert statement.source_raw_refs == ["db.a", "db.b"]
        assert [(p.source_raw_ref, p.source_column) for p in statement.projections] == [
            ("db.a", "id"),
            ("db.b", "qty"),
        ]


def _graph(pairs, direction="both", hops=5):
    return build_lineage_graph_view(
        root_table_fqn="R",
        root_column=None,
        direction=direction,
        hops=hops,
        edges=[
            dict(
                source_table_fqn=x,
                target_table_fqn=y,
                edge_level="table",
                evidence_source="sql",
                task_identity_key=key,
                statement_index=index,
                source_resolution_status="resolved",
                target_resolution_status="resolved",
            )
            for x, y, key, index in pairs
        ],
        tasks_by_key={},
        tables_by_fqn={k: {} for k in "RABC"},
    )


def test_cycle_between_sibling_nodes_and_acyclic_diamond():
    root = [("R", "A", "k", 1), ("R", "B", "k", 2)]
    graph = _graph(root + [("A", "B", "k", 3), ("B", "A", "k", 4)])
    assert graph["has_cycle"]
    assert graph["cycles"] in ([["A", "B", "A"]], [["B", "A", "B"]])
    assert {e["statement_index"] for e in graph["edges"] if e["is_cycle_edge"]} == {3, 4}
    assert not _graph(root + [("A", "C", "k", 3), ("B", "C", "k", 4)])["has_cycle"]


def test_short_names_jump_only_in_a_unique_snapshot_and_ignore_repeated_rows():
    tables = parse_zone_b_tables(
        whitelist=["hive", "doris"],
        raw_rows=[
            dict(catalog_name=c, database_name=d, table_name="orders", column_name="id", seq_no=1)
            for c, d in product(("hive", "doris"), ("air", "hotel"))
        ],
    )
    for mask in range(1 << len(tables)):
        visible = [t for i, t in enumerate(tables) if mask & (1 << i)]
        catalog = SnapshotRefCatalog([*visible, *reversed(visible)])
        for raw in ("orders", "ORDERS", "Air.orders", "hive.air.orders", "hive.unknown.orders"):
            matches = sorted(
                t.table_fqn for t in visible if ("." + t.table_fqn).endswith("." + raw.lower())
            )
            resolution = catalog.resolve(raw)
            assert resolution.jump_allowed == (len(matches) == 1)
            assert resolution.table_fqn == (matches[0] if len(matches) == 1 else None)
            assert resolution.candidates == (matches if len(matches) > 1 else [])


def test_parallel_task_evidence_keeps_versions_and_statement_indices():
    pairs = [("R", "A", "task-v1", 1), ("R", "A", "task-v2", 1), ("R", "A", "task-v2", 2)]
    graph = _graph([*pairs, pairs[0]])
    assert [(e["task_identity_key"], e["statement_index"]) for e in graph["edges"]] == [
        (k, i) for _, _, k, i in pairs
    ]
    assert len({e["edge_id"] for e in graph["edges"]}) == 3


@settings(derandomize=True, max_examples=50)
@given(records=st.lists(st.tuples(st.integers(1, 4), st.integers(1, 8)), min_size=1, max_size=25))
def test_replaying_edges_never_merges_versions_or_statements(records):
    evidence = [(f"v{version}", index) for version, index in records]
    graph = _graph([("R", "A", key, i) for key, i in evidence + evidence[::-1]])
    assert [(e["task_identity_key"], e["statement_index"]) for e in graph["edges"]] == sorted(
        set(evidence)
    )
    assert len({e["edge_id"] for e in graph["edges"]}) == len(set(evidence))


def test_all_three_table_graphs_preserve_visible_evidence_and_mark_exactly_cycles():
    # Independent oracle: bounded reachability selects edges, transitive closure
    # of just that subgraph determines whether a return path exists.
    arcs = list(product("RAB", repeat=2))
    for mask in range(1 << len(arcs)):
        pairs = [(x, y, "v1", i + 1) for i, (x, y) in enumerate(arcs) if mask & (1 << i)]
        for direction, hops in product(("downstream", "upstream", "both"), (1, 2, 3)):
            graph = _graph(pairs + pairs, direction, hops)
            visible = set()
            for mode in ("upstream", "downstream"):
                if direction not in (mode, "both"):
                    continue
                reached = {"R"}
                for _ in range(hops):
                    step = {
                        (x, y)
                        for x, y, _, _ in pairs
                        if (x if mode == "downstream" else y) in reached
                    }
                    visible.update(step)
                    reached.update(v for edge in step for v in edge)
            closure = visible.copy()
            for via in "RAB":
                closure |= {(a, d) for a, b in closure for c, d in closure if b == via == c}
            assert len(graph["edges"]) == len(visible)
            assert {
                (e["source_node_id"], e["target_node_id"]): e["is_cycle_edge"]
                for e in graph["edges"]
            } == {edge: edge[::-1] in closure for edge in visible}
            assert graph["has_cycle"] == any(a == b for a, b in closure)
            for path in graph["cycles"]:
                assert path[0] == path[-1] and set(zip(path, path[1:], strict=False)) <= visible


def test_column_lookup_pays_for_snapshot_passes_independent_of_fanout():
    class Edges(list):
        passes = 0

        def __iter__(self):
            self.passes += 1
            return super().__iter__()

    for fanout in (1, 10, 100):
        edges = Edges()
        for i in range(fanout):
            for col in ("amount", "quantity"):
                edges.append(
                    dict(
                        source_table_fqn="R",
                        target_table_fqn=str(i),
                        source_column=col,
                        target_column=col,
                        edge_level="column",
                    )
                )
        graph = build_lineage_graph_view(
            root_table_fqn="R",
            root_column="amount",
            direction="both",
            hops=5,
            edges=edges,
            tasks_by_key={},
            tables_by_fqn={},
        )
        assert len(graph["edges"]) == fanout
        assert all(e["source_column"] == "amount" for e in graph["edges"])
        assert edges.passes <= 2


def test_column_fanout_within_one_table_visits_each_dependency_a_bounded_number_of_times():
    class Edge(dict):
        probes = 0

        def get(self, key, default=None):
            if key == "source_column":
                Edge.probes += 1
            return super().get(key, default)

    for size, resolved in product((4, 64, 256), (True, False)):
        edges = []
        middle = "M" if resolved else None
        for i in range(size):
            for src, dst, col, dst_col in (
                ("R", middle, "start", str(i)),
                (middle, "T", str(i), "end"),
            ):
                edges.append(
                    Edge(
                        source_table_fqn=src,
                        target_table_fqn=dst,
                        source_raw_ref=src or "M",
                        target_raw_ref=dst or "M",
                        source_column=col,
                        target_column=dst_col,
                        edge_level="column",
                    )
                )
        edges.insert(
            1,
            Edge(
                source_table_fqn=middle,
                source_raw_ref="M",
                target_table_fqn="U",
                edge_level="table",
                parse_status="unknown",
            ),
        )
        Edge.probes = 0
        graph = build_lineage_graph_view(
            root_table_fqn="R",
            root_column="start",
            direction="downstream",
            hops=2,
            edges=edges,
            tasks_by_key={},
            tables_by_fqn={},
        )
        assert len(graph["edges"]) == 2 * size + int(resolved)
        assert Edge.probes <= 4 * len(edges)


def test_b2_bundles_keep_exactly_incident_edges_and_all_declared_task_versions():
    for destinations in product("ab", repeat=3):
        tables = parse_zone_b_tables(
            whitelist=["hive"],
            raw_rows=[
                dict(
                    catalog_name="hive",
                    database_name="dw",
                    table_name=t,
                    column_name="id",
                    output_task_id="1" if t == "c" else None,
                    seq_no=1,
                )
                for t in "abc"
            ],
        )
        tasks = [
            dict(
                task_id=str(i % 2),
                version_id=str(i),
                task_type="spark_sql",
                task_src=f"INSERT INTO hive.dw.{target} SELECT a.id FROM hive.dw.a a",
            )
            for i, target in enumerate(destinations, 1)
        ]
        result = parse_zone_b_lineage(project_id="p", raw_task_rows=tasks, parsed_tables=tables)
        for table in tables:
            fqn = table.table_fqn
            bundle = json.loads(result.table_bundles[fqn].b2_lineage_json)
            incident = [e for e in result.edges if fqn in (e.source_table_fqn, e.target_table_fqn)]
            expected = {e.task_identity_key for e in incident} | {
                t.task_identity_key
                for t in result.tasks
                if t.output_table_fqn == fqn or t.task_id == table.output_task_id
            }
            assert [t["task_identity_key"] for t in bundle["tasks"]] == sorted(expected)
            assert len(bundle["edges"]) == len(incident)
            for actual, edge in zip(bundle["edges"], incident, strict=True):
                assert actual.pop("source_kind") == "physical"
                assert actual.pop("target_kind") == (
                    "physical" if edge.target_table_fqn else "conflict"
                )
                assert actual == {
                    k: v for k, v in asdict(edge).items() if not k.startswith("proves_")
                }


def test_real_duplicate_suffixes_and_long_versions_never_merge_task_evidence():
    table = "hive.dw.t"
    tables = parse_zone_b_tables(
        raw_rows=[dict(table_fqn=table, column_name="id", seq_no=1)], whitelist=["hive"]
    )
    template = dict(task_id="7", task_type=3, task_src=f"INSERT INTO {table} SELECT 1 AS id")
    for versions in product(("1", "1#dup1", "1#dup2", "1#dup1#dup1"), repeat=3):
        long = dict(source_system="s" * 64, project_name="p" * 128, task_id="i" * 128)
        rows = [dict(template, version_id=v) for v in versions]
        rows.extend([dict(template, **long, version_id="v" * 64)] * 2)
        for i, row in enumerate(rows):
            rows[i] = dict(row, task_name=f"task_{i}")
        args = dict(project_id="proj_dw", raw_task_rows=rows, parsed_tables=tables)
        result = parse_zone_b_lineage(**args)
        keys = [task.task_identity_key for task in result.tasks]
        assert len(set(keys)) == len(rows)
        assert all(0 < len(key) <= 384 for key in keys)
        assert result == parse_zone_b_lineage(**args)
        bundle = result.table_bundles[table]
        tasks = json.loads(bundle.b2_lineage_json)["tasks"]
        assert {t["task_identity_key"]: t["task_name"] for t in tasks} == {
            key: row["task_name"] for key, row in zip(keys, rows, strict=True)
        }
        assert bundle.statement_count == len(rows)


def test_sensitive_literal_inside_sql_variable_preserves_sources():
    result = parse_zone_b_lineage(
        project_id="demo",
        parsed_tables=[],
        raw_task_rows=[
            dict(
                task_id="3",
                task_type="shell",
                task_src="""QUERY="SELECT a.id FROM db.a WHERE a.flag='sk-demotoken123'"
submit_sql_and_wait "$QUERY"
""",
            )
        ],
    )
    task = result.tasks[0]
    assert "demotoken123" not in str(asdict(task))
    assert task.b3_statements[0]["source_raw_refs"] == ["db.a"]


def test_sql_literals_never_declare_sources_aliases_or_clause_boundaries():
    for quote, payload in product(
        ("'", '"'),
        ("JOIN dw.bad a", "FROM dw.bad", "--", "/*abc*/", ");", "ORDER BY x", "UNION SELECT"),
    ):
        for escaped in ("", "a\\" + quote, "a" + quote * 2):
            literal = quote + escaped + payload + quote
            where = f"a.name={literal}"
            on = f"a.id=b.id AND b.flag={literal}"
            sql = (
                f"SELECT a.id, concat({literal}, b.name) AS label "
                f"FROM dw.a a JOIN dw.b b ON {on} WHERE {where}"
            )
            stmt = _parse(sql)
            assert stmt.redacted_sql == sql
            assert stmt.parse_status == "parsed"
            assert stmt.source_raw_refs == ["dw.a", "dw.b"]
            assert [(c.source_raw_ref, c.source_column) for c in stmt.projections] == [
                ("dw.a", "id"),
                ("dw.b", "name"),
            ]
            assert stmt.join_conditions == [on]
            assert stmt.filter_predicates == [where]
            assert stmt.ast_hash != _parse(sql + " AND a.id=3").ast_hash
            sub = f"SELECT a.id FROM dw.a a WHERE {where}"
            for outer in (
                f"WITH x AS ({sub}), y AS (SELECT id FROM x) SELECT id FROM y",
                f"MERGE INTO dw.out t USING ({sub}) src ON t.id=src.id WHEN MATCHED THEN DELETE",
                f"MERGE INTO dw.out t USING (WITH x AS ({sub}) SELECT id FROM x) src "
                "ON t.id=src.id WHEN MATCHED THEN DELETE",
            ):
                parsed = _parse(outer)
                assert parsed.parse_status == "parsed"
                assert parsed.source_raw_refs == ["dw.a"]


def test_alias_markers_inside_quoted_values_do_not_create_projection_bindings():
    for literal in ('"a.id AS x"', '"a.id alias"', '"a.id ""tag"" AS x"', '"plain name"'):
        parsed = _parse(f'SELECT {literal}, a.qty AS "amount" FROM dw.a a')
        assert [(p.source_column, p.target_column) for p in parsed.projections] == [
            ("qty", "amount")
        ]
        expr = f"a.qty + {literal}"
        parsed = _parse(f"INSERT INTO dw.out (label) SELECT {expr} FROM dw.a a")
        assert [
            (p.source_column, p.target_column, p.expression_redacted) for p in parsed.projections
        ] == [("qty", "label", expr)]


def test_comments_and_quoted_names_preserve_statement_boundaries():
    for depth in (1, 2, 20):
        comment = "/*" * depth + " -- ; ' " + "*/" * depth
        sql = f"SELECT id FROM{comment}dw.a"
        assert _parse(sql).source_raw_refs == ["dw.a"]
        assert split_sql_statements(sql + "; SELECT 1") == [(1, 1, sql), (1, 1, "SELECT 1")]
    for name in ("`a; JOIN dw.bad a`", '"a; JOIN dw.bad a"'):
        sql = f"SELECT id FROM {name}"
        assert split_sql_statements(sql + "; SELECT 1") == [(1, 1, sql), (1, 1, "SELECT 1")]
        assert _parse(sql).parse_status == "unknown"
    for sql in (
        "SELECT id FROM dw.a /* open /* nested */",
        "SELECT id FROM `broken",
        "WITH x AS (SELECT id FROM x) SELECT id FROM x",
        "CREATE TEMP VIEW x AS SELECT id FROM x",
    ):
        assert _parse(sql).parse_status == "unknown"
    assert _parse("SELECT id FROM `dw`.`a`").source_raw_refs == ["dw.a"]


def test_temporary_view_chains_follow_definition_order_without_physical_name_collisions():
    for size, command in product((1, 3, 15), ("{}", "submit_sql_and_wait <<EOF\n{}\nEOF")):
        names = [f"t{i}" for i in range(size)]
        tables = parse_zone_b_tables(
            whitelist=["hive"],
            raw_rows=[
                dict(table_fqn=f"hive.dw.{t}", column_name="id", seq_no=1)
                for t in [*names, "a", "b", "out", "bad"]
            ],
        )
        sql = []
        previous = "dw.a"
        for name in names:
            sql.append(
                f"CREATE TEMP VIEW {name} AS SELECT id FROM {previous} WHERE tag=';JOIN dw.bad'"
            )
            previous = name
        sql.extend(
            (
                f"INSERT INTO dw.out SELECT id FROM {previous}",
                f"CREATE OR REPLACE TEMP VIEW {previous} AS SELECT id FROM dw.b",
                f"INSERT INTO dw.out SELECT id FROM {previous}",
            )
        )
        row = dict(
            task_id="1",
            task_name="t",
            task_type="spark" if command == "{}" else "shell",
            task_src=command.format(";\n".join(sql)),
        )
        result = parse_zone_b_lineage(project_id="p", raw_task_rows=[row], parsed_tables=tables)
        task = result.tasks[0]
        assert task.parse_status == "parsed"
        assert task.output_table_fqn == "hive.dw.out"
        assert [s["source_raw_refs"] for s in task.b3_statements] == (
            [["dw.a"]] * (size + 1) + [["dw.b"]] * 2
        )
        assert task.temp_views == {**dict.fromkeys(names, ["dw.a"]), previous: ["dw.b"]}
        assert [
            (e.statement_index, e.source_table_fqn, e.target_table_fqn, e.source_column)
            for e in result.edges
            if e.target_table_fqn and e.source_kind == "physical"
        ] == [
            (index, f"hive.dw.{source}", "hive.dw.out", col)
            for index, source in ((size + 1, "a"), (size + 3, "b"))
            for col in (None, "id")
        ]
        internal = [e for e in result.edges if not e.target_table_fqn and e.source_table_fqn]
        assert [
            (e.source_raw_ref, e.target_raw_ref, e.target_kind)
            for e in result.edges if e.source_kind == "temporary_view"
        ] == [
            *((a, b, "temporary_view") for a, b in zip(names[:-1], names[1:], strict=True)),
            (previous, "hive.dw.out", "physical"),
            (previous, "hive.dw.out", "physical"),
        ]
        assert len(internal) == 2 * (size + 1)
        assert all(e.target_resolution_status == "temporary_view" for e in internal)
        assert {e.target_raw_ref for e in internal} == set(names)
        assert not any(d["code"] == "REF_UNRESOLVED" for d in task.diagnostics)
        assert all(result.table_bundles[f"hive.dw.{v}"].edge_count == 0 for v in names)


def test_replaying_a_spark_script_keeps_version_evidence_independent():
    sql = (
        "CREATE TEMP VIEW v AS SELECT id FROM dw.a;"
        "INSERT INTO dw.out SELECT * FROM v JOIN dw.b b ON v.id=b.id WHERE v.id=$key"
    )
    row = dict(task_name="t", task_id="a", task_type="spark", task_src=sql)
    rows = [dict(row, version_id=str(i)) for i in range(3)]
    result = parse_zone_b_lineage(project_id="p", raw_task_rows=rows, parsed_tables=[])
    first, second, third = result.tasks
    before = asdict(second)
    first.temp_views["v"].append("bad")
    for field in ("source_raw_refs", "macros", "filter_predicates", "join_conditions"):
        first.b3_statements[-1][field].append("bad")
    for diagnostic in first.diagnostics:
        diagnostic["message"] = "bad"
    assert asdict(second) == before
    assert len({t.raw_static_hash for t in result.tasks}) == 3
    assert len({t.etl_ast_hash for t in result.tasks}) == 1
    assert first.b3_redacted_sql != second.b3_redacted_sql != third.b3_redacted_sql
    assert {e.task_identity_key for e in result.edges} == {
        t.task_identity_key for t in result.tasks
    }


def test_ctes_before_or_after_insert_shadow_views_without_hiding_the_target():
    views = {"x": ["dw.bad"]}
    for query, target in product(
        (
            "WITH x AS (SELECT id FROM dw.a) {target} SELECT id FROM x",
            "{target} WITH x AS (SELECT id FROM dw.a) SELECT id FROM x",
            "WITH x AS (WITH x AS (SELECT id FROM dw.a) SELECT id FROM x) "
            "{target} SELECT id FROM x",
        ),
        ("INSERT INTO dw.out", 'INSERT OVERWRITE TABLE dw.out ("id")'),
    ):
        parsed = _parse(query.format(target=target), temp_views=views)
        assert parsed.parse_status == "parsed"
        assert parsed.target_raw_ref == "dw.out"
        assert parsed.source_raw_refs == ["dw.a"]
        assert [
            (p.source_raw_ref, p.source_column, p.target_column) for p in parsed.projections
        ] == [("dw.a", "id", "id")]
    assert views == {"x": ["dw.bad"]}


def test_spark_view_calls_have_distinct_sources_and_ignore_quoted_or_commented_calls():
    fake = 'spark.table("dw.bad").createTempView("v")'
    for sql in (f"SELECT id FROM v WHERE tag='{fake}'", f"/* {fake} */ SELECT id FROM v"):
        result = parse_zone_b_lineage(
            project_id="p",
            parsed_tables=[],
            raw_task_rows=[dict(task_id="1", task_name="t", task_src=sql, task_type="spark")],
        )
        assert result.tasks[0].temp_views == {}
        assert result.tasks[0].b3_statements[0]["source_raw_refs"] == ["v"]
    for size in (2, 9, 64):
        lines = [f'spark.table("dw.t{i}").createOrReplaceTempView("v{i}")' for i in range(size)]
        expected = {f"v{i}": [f"dw.t{i}"] for i in range(size)}
        for order in (lines, reversed(lines)):
            statements, _, _, views, _ = extract_shell_statements("\n".join([f"# {fake}", *order]))
            assert not statements and views == expected


def test_only_declared_columns_cross_sql_views_with_renames_and_joins():
    for qualified, levels in product(("", "v."), (1, 4)):
        script = [
            "CREATE TEMP VIEW v0 AS SELECT a.id AS code, b.qty AS amount "
            "FROM dw.a a JOIN dw.b b ON a.id=b.id"
        ]
        for i in range(1, levels):
            script.append(f"CREATE TEMP VIEW v{i} AS SELECT code, amount FROM v{i - 1}")
        script.append(
            f"INSERT INTO dw.out SELECT {qualified}code, {qualified}amount, {qualified}missing "
            f"FROM v{levels - 1} v"
        )
        result = parse_zone_b_lineage(
            project_id="p",
            parsed_tables=[],
            raw_task_rows=[
                dict(task_id="1", task_name="t", task_type="spark", task_src=";".join(script))
            ],
        )
        assert [
            (e.source_raw_ref, e.source_column, e.target_column)
            for e in result.edges
            if e.statement_index == len(script) and e.edge_level == "column"
        ] == [("dw.a", "id", "code"), ("dw.b", "qty", "amount")]


def test_view_output_positions_exclude_bad_arity_and_indistinguishable_names():
    for definition, expected in (
        ("v(x) AS SELECT a.id", [("dw.a", "id", "x")]),
        ("v(x) AS SELECT a.id AS code", [("dw.a", "id", "x")]),
        ("v(x,y) AS SELECT a.id", []),
        ("v AS SELECT a.id AS x,a.id AS x", []),
        ("v AS SELECT a.id AS x,b.qty AS x", []),
        ("v AS SELECT a.id+b.qty AS x", [("dw.a", "id", "x"), ("dw.b", "qty", "x")]),
    ):
        base = f"CREATE TEMP VIEW {definition} FROM dw.a a JOIN dw.b b ON a.id=b.id"
        for star in ("*", "v.*"):
            row = dict(
                task_id="1",
                task_name="t",
                task_type="spark",
                task_src=f"{base};CREATE TEMP VIEW w AS SELECT {star} FROM v;"
                "CREATE OR REPLACE TEMP VIEW v(y) AS SELECT qty FROM dw.b;"
                "INSERT INTO dw.out SELECT id,code,x,y FROM w;"
                "INSERT INTO dw.out SELECT id,code,x,y,qty FROM v",
            )
            result = parse_zone_b_lineage(project_id="p", raw_task_rows=[row], parsed_tables=[])
            assert [
                (e.statement_index, e.source_raw_ref, e.source_column, e.target_column)
                for e in result.edges
                if e.edge_level == "column" and e.statement_index >= 4
            ] == [(4, *edge) for edge in expected] + [(5, "dw.b", "qty", "y")]


def test_cte_alias_chains_refer_to_the_original_column_in_either_insert_order():
    for alias, prefix in product((" AS ", " "), (False, True)):
        ctes = f"WITH x AS (SELECT id{alias}code FROM dw.a), y AS (SELECT code{alias}qty FROM x)"
        insert = "INSERT INTO dw.out"
        sql = f"{ctes} {insert}" if prefix else f"{insert} {ctes}"
        parsed = _parse(sql + " SELECT qty FROM y")
        assert parsed.target_raw_ref == "dw.out"
        assert parsed.source_raw_refs == ["dw.a"]
        assert [
            (p.source_raw_ref, p.source_column, p.target_column) for p in parsed.projections
        ] == [("dw.a", "id", "qty")]


def test_only_projected_cte_columns_reach_output_edges():
    for body, projected in (
        ("SELECT id FROM dw.a", "id"),
        ("SELECT id AS code FROM dw.a", "code"),
        ('SELECT id AS "code" FROM dw.a', "code"),
        ("WITH x AS (SELECT id AS code FROM dw.a) SELECT code FROM x", "code"),
    ):
        ctes = f"WITH x AS ({body}), y AS (SELECT qty FROM dw.b)"
        for alias, left, right in (("", "x", "y"), (" AS ", "p", "q")):
            a, b = (f"x AS {left}", f"y AS {right}") if alias else ("x", "y")
            sql = (
                f"{ctes} INSERT INTO dw.out SELECT {left}.{projected}, {right}.qty, "
                f"{left}.missing, {right}.id FROM {a} JOIN {b} ON {left}.{projected}={right}.qty"
            )
            result = parse_zone_b_lineage(
                project_id="p",
                parsed_tables=[],
                raw_task_rows=[dict(task_id="1", task_name="t", task_src=sql, task_type="spark")],
            )
            assert result.tasks[0].b3_statements[0]["source_raw_refs"] == ["dw.a", "dw.b"]
            assert [
                (e.source_raw_ref, e.source_column, e.target_column)
                for e in result.edges
                if e.edge_level == "column"
            ] == [("dw.a", "id", projected), ("dw.b", "qty", "qty")]
        for unknown in ("missing", "qty"):
            parsed = _parse(f"WITH x AS ({body}) SELECT {unknown} FROM x")
            assert parsed.source_raw_refs == ["dw.a"]
            assert not any(p.source_column for p in parsed.projections)


def test_cte_chains_keep_only_proven_columns_even_when_selecting_stars():
    for star, predicate in product(("*", "prev.*", "id"), ("", " WHERE flag=1")):
        fields = "SELECT id FROM dw.a" + predicate
        sql = (
            f"WITH v AS ({fields}), w AS (SELECT {star} FROM v prev), "
            "x AS (SELECT id FROM w) SELECT id,missing FROM x"
        )
        parsed = _parse(sql)
        assert parsed.source_raw_refs == ["dw.a"]
        assert [(p.source_raw_ref, p.source_column) for p in parsed.projections] == [
            ("dw.a", "id"),
            (None, None),
        ]
    parsed = _parse("WITH x AS (SELECT * FROM dw.a) SELECT id FROM x")
    assert parsed.source_raw_refs == ["dw.a"]
    assert not any(p.source_column for p in parsed.projections)

    for sources in (["dw.a"], ["dw.a", "dw.b"], []):
        parsed = _parse("WITH x AS (SELECT id FROM v) SELECT id FROM x", temp_views={"v": sources})
        assert parsed.source_raw_refs == sources
        assert [(p.source_raw_ref, p.source_column) for p in parsed.projections] == [
            ("dw.a", "id") if len(sources) == 1 else (None, None)
        ]
