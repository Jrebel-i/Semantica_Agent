"""Regression checks for the static parser and snapshot graph."""

from dataclasses import asdict

from semantica_agent.modules.warehouse.lineage_parser import (
    parse_zone_b_lineage,
)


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
        conn.execute(
            """INSERT INTO zone_b_task_snapshots
        (snapshot_task_id,project_id,batch_id,task_id,task_identity_key,raw_static_hash,created_at,
        resolved_variables_json,b3_statements_json,b3_redacted_sql)
        VALUES ('s','p','b','1','k','h',CURRENT_TIMESTAMP,?,?,?)""",
            (
                '{"API_KEY":"demo-private-shell","DB":"warehouse"}',
                """[{"macros":["SET api_key='demo-private-setting'",
                              "SET contact='demo-private@example.org'"]}]""",
                "SELECT 'demo-private-shell' AS value",
            ),
        )
    # Verify the scrub at its historical boundary. The PG-only head rejects
    # databases that still contain a legacy storage registration.
    command.upgrade(cfg, "0022_scrub_b3_previews")
    with sqlite3.connect(db) as conn:
        row = conn.execute("SELECT * FROM zone_b_task_snapshots").fetchone()
    assert "demo-private" not in str(row)
    assert "warehouse" in str(row)
    import pytest

    with pytest.raises(RuntimeError, match="PostgreSQL-only upgrade blocked"):
        command.upgrade(cfg, "head")


def _parse(sql):
    from semantica_agent.modules.warehouse.lineage_parser import parse_sql_statement_static

    return parse_sql_statement_static(
        statement_index=1, start_line=1, end_line=1, dialect="spark", extractor="spark", raw_sql=sql
    )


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
    for literal in ("'a.def'", '"a.def"', "'hello ''a.def'''"):
        stmt = _parse(f"SELECT {literal} AS label,concat({literal},a.name) AS greeting FROM db.a")
        assert [
            (p.source_raw_ref, p.source_column) for p in stmt.projections if p.source_column
        ] == [("db.a", "name")]


def _graph(pairs):
    from semantica_agent.modules.warehouse.lineage_parser import build_lineage_graph_view

    return build_lineage_graph_view(
        root_table_fqn="R",
        root_column=None,
        direction="both",
        hops=5,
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


def test_parallel_task_evidence_keeps_versions_and_statement_indices():
    pairs = [("R", "A", "task-v1", 1), ("R", "A", "task-v2", 1), ("R", "A", "task-v2", 2)]
    graph = _graph([*pairs, pairs[0]])
    assert [(e["task_identity_key"], e["statement_index"]) for e in graph["edges"]] == [
        (k, i) for _, _, k, i in pairs
    ]
    assert len({e["edge_id"] for e in graph["edges"]}) == 3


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
