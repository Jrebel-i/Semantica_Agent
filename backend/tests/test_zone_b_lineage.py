"""Tests for S05.3 static B2/B3 SQL lineage parser, redaction, cycles, ambiguity & API."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

from sqlalchemy import select
from warehouse_gateway_helpers import (
    MetadataGateway,
    bind_metadata_source,
    configure_metadata,
    metadata_clients,
    metadata_column,
    pull_metadata,
)

from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.warehouse.lineage_parser import (
    decode_merge_onself_conf,
    decode_tasks_json_bytes,
    parse_sql_statement_static,
    parse_zone_b_lineage,
)
from semantica_agent.modules.warehouse.models import (
    ZoneBLineageEdge,
    ZoneBTableSnapshot,
    ZoneBTaskSnapshot,
)
from semantica_agent.modules.warehouse.parser import parse_zone_b_tables

PROJECT_PULL_SECRET = "dtb-pull-lineage-secret-2026"


def _task(project, task_id, name, *, source="dtb", version="1", kind=3, **fields):
    return dict(
        source_system=source,
        project_name=project,
        task_id=task_id,
        version_id=version,
        task_name=name,
        task_type=kind,
        **fields,
    )


def test_static_spark_shell_merge_onself_determinism_redaction_and_hash_sensitivity() -> None:
    """Verify BOM JSON, Shell/Spark/Merge-onself parsing, non-execution & AST hashes."""
    # 1) UTF-8 BOM JSON with missing required column (`task_name`) and short positional row
    bom_payload = {
        "columns": [{"name": "task_id"}, {"name": "task_type"}, {"name": "task_src"}],
        "data": [[101, 3]],  # short row: missing task_src & task_name header
    }
    raw_bom_bytes = b"\xef\xbb\xbf" + json.dumps(bom_payload).encode("utf-8")
    decoded_rows, header_diags = decode_tasks_json_bytes(raw_bom_bytes)
    assert len(decoded_rows) == 1
    assert any(d["code"] == "MISSING_TASK_COLUMNS" for d in header_diags)
    assert any(d["code"] == "SHORT_ROW_DETECTED" for d in header_diags)

    # 2) Merge-onself 4-layer nested JSON vs invalid 5-layer JSON
    nested4 = json.dumps(json.dumps(json.dumps({"params": {"table": "hive.air_dw.orders"}})))
    nested4 = json.dumps(nested4)
    tbl4, _, err4 = decode_merge_onself_conf(nested4)
    assert tbl4 == "hive.air_dw.orders"
    assert err4 is None

    nested5 = json.dumps(nested4)
    tbl5, _, err5 = decode_merge_onself_conf(nested5)
    assert tbl5 is None
    assert err5 is not None and err5["code"] == "TASK_CONF_PARSE_FAILED"

    # 3) SQL AST hash changes on macro, dialect, OR filter value, and fails safely on broken SQL
    def parse(*, status="PAID", dialect="spark", extractor="spark_sql", macro="biz_dt"):
        return parse_sql_statement_static(
            statement_index=1,
            start_line=1,
            end_line=3,
            dialect=dialect,
            extractor=extractor,
            raw_sql=(
                "INSERT OVERWRITE TABLE hive.air_dws.sales_summary "
                "SELECT o.amount AS gross_amt FROM hive.air_dw.orders o "
                f"WHERE o.status = '{status}' AND o.dt = '${{{macro}}}'"
            ),
        )

    base_stmt = parse()
    diff_filter = parse(status="REFUNDED")
    diff_dialect = parse(dialect="hive", extractor="shell_beeline")
    diff_macro = parse(macro="other_dt")
    assert base_stmt.parse_status == "parsed"
    assert base_stmt.ast_hash is not None
    assert base_stmt.ast_hash != diff_filter.ast_hash
    assert base_stmt.ast_hash != diff_dialect.ast_hash
    assert base_stmt.ast_hash != diff_macro.ast_hash

    broken_stmt = parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=1,
        dialect="spark",
        extractor="spark_sql",
        raw_sql="INSERT OVERWRITE TABLE hive.air_dw.orders SELECT (a, FROM",
    )
    assert broken_stmt.parse_status == "unknown"
    assert broken_stmt.ast_hash is None
    assert broken_stmt.can_prove_synonym is False
    assert broken_stmt.can_prove_online_join is False
    assert any(d["code"] == "SQL_PARSE_FAILED" for d in broken_stmt.diagnostics)

    # 4) Full static task parse: Spark CTE + Shell (Livy, Beeline, MySQL -e & heredoc, non-exec!)
    sentinel_file = Path("/tmp/semantica_issue37_must_never_execute.txt")
    if sentinel_file.exists():
        sentinel_file.unlink()

    shell_script = (
        f"INJECTED=$(touch {sentinel_file})\n"
        'SRC_DB="air_ods"\n'
        'SRC_TBL="hive.${SRC_DB}.raw_orders"\n'
        'spark.read.option("dbtable", "hive.air_ods.raw_orders")'
        '.createOrReplaceTempView("tmp_raw_view")\n'
        'SQL_LIVY="INSERT OVERWRITE TABLE hive.air_dw.orders \\\n'
        "SELECT r.raw_amt AS net_amt, '${RUNTIME_UNDEF}' AS tag \\\n"
        "FROM tmp_raw_view r WHERE r.secret_token = 'SecretPass_9988' "
        "AND r.phone = '13900139000'\"\n"
        'submit_sql_and_wait "$SQL_LIVY"\n'
        "beeline -u jdbc:hive2://host/db -e "
        "\"SELECT amount FROM hive.air_dw.orders WHERE api_key='sk-1234567890abcdef'\"\n"
        'mysql -h 127.0.0.1 -u etl -pMySecretPwd -e "SELECT 1 AS ping FROM hive.air_dw.orders"\n'
        "mysql -h 127.0.0.1 <<EOF\n"
        "SELECT COUNT(*) AS cnt FROM hive.air_dw.orders WHERE email = 'user@corp.example';\n"
        "EOF\n"
    )

    tables = parse_zone_b_tables(
        raw_rows=[
            metadata_column("hive.air_ods.raw_orders", "raw_amt"),
            metadata_column("hive.air_dw.orders", "net_amt", output_task_id="201"),
            metadata_column("hive.air_dws.sales_summary", "total_amt", output_task_id="202"),
        ],
        whitelist=["hive"],
    )

    raw_tasks = [
        _task(
            "air_dw",
            "201",
            "shared_task_name",
            kind=1,  # shell
            task_src=shell_script,
            modified_time="2026-12-14T10:00:00Z",
        ),
        _task(
            "air_dw",
            "201",
            "shared_task_name",
            version="2",
            kind="shell",  # version tie on same modified_time
            task_src=(
                'beeline -e "INSERT OVERWRITE TABLE hive.air_dw.orders '
                'SELECT * FROM hive.air_ods.raw_orders"'
            ),
            modified_time="2026-12-14T10:00:00Z",
        ),
        _task(
            "air_dws",
            "202",
            "shared_task_name",
            source="dolphinscheduler",
            kind="spark_sql",  # same task_name from different source/project
            upstream_tasks=["201"],
            output_table_name="hive.air_dws.sales_summary",
            task_src=(
                "WITH base_ord AS (SELECT net_amt FROM hive.air_dw.orders)\n"
                "INSERT OVERWRITE TABLE hive.air_dws.sales_summary\n"
                "SELECT b.net_amt AS total_amt FROM base_ord b;"
            ),
        ),
        _task(
            "air_dw",
            "203",
            "merge_orders",
            kind=2,  # merge_onself
            task_conf=json.dumps(
                json.dumps({"params": {"table": "hive.air_dw.orders"}, "table": "ignored.tbl"})
            ),
        ),
    ]

    res1 = parse_zone_b_lineage(project_id="proj_dw", raw_task_rows=raw_tasks, parsed_tables=tables)
    res2 = parse_zone_b_lineage(project_id="proj_dw", raw_task_rows=raw_tasks, parsed_tables=tables)

    # Static analysis NEVER executed shell $(touch ...)
    assert not sentinel_file.exists()

    # Every field of both runs, including B2/B3 hashes and redacted SQL, must agree.
    assert res1 == res2

    # Same-name tasks preserved separately by source, project, task_id, and version
    assert len(res1.tasks) == 4
    assert len({t.task_identity_key for t in res1.tasks}) == 4

    sh_task_v1 = next(t for t in res1.tasks if t.task_id == "201" and t.version_id == "1")
    assert any(d["code"] == "TASK_VERSION_TIE" for d in sh_task_v1.diagnostics)
    assert any(d["code"] == "UNRESOLVED_VARIABLE" for d in sh_task_v1.diagnostics)
    assert "${RUNTIME_UNDEF}" in sh_task_v1.unresolved_variables
    extractors = {s["extractor"] for s in sh_task_v1.b3_statements}
    assert {"shell_livy", "shell_beeline", "shell_mysql_e", "shell_mysql_heredoc"} <= extractors

    # Secrets & PII redacted in BOTH B3 statements & task bundle SQL
    b3_text = res1.table_bundles["hive.air_dw.orders"].b3_etl_sql
    assert "SecretPass_9988" not in b3_text
    assert "13900139000" not in b3_text
    assert "sk-1234567890abcdef" not in b3_text
    assert "user@corp.example" not in b3_text
    assert "<REDACTED:" in b3_text

    # Merge-onself emits self-edge, uses params.table, and NEVER invents B3 SQL statements
    m_task = next(t for t in res1.tasks if t.task_id == "203")
    assert m_task.output_table_fqn == "hive.air_dw.orders"
    assert m_task.b3_statements == []
    assert any(
        e.evidence_source == "merge_onself"
        and e.source_table_fqn == "hive.air_dw.orders"
        and e.target_table_fqn == "hive.air_dw.orders"
        for e in res1.edges
    )


def test_zone_b_lineage_graph_api_hops_cycles_ambiguity_conflict_and_rbac(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Verify /lineage-graph E2E: column upstream->B3 SQL, cycles, cross-catalog ambiguity, RBAC."""
    fake_gw = MetadataGateway()
    with metadata_clients(migrated_settings_factory, fake_gw) as context:
        client, settings, admin_h, maint_h, viewer_h, _ = context
        bind_metadata_source(client, admin_h, maint_h, PROJECT_PULL_SECRET)
        fake_gw.tables_rows = [
            metadata_column("hive.air_ods.raw_orders", "raw_amt", table_layer="ODS"),
            metadata_column(
                "hive.air_dw.orders", "net_amt", table_layer="DWD", output_task_id="8001"
            ),
            metadata_column(
                "doris.air_dw.orders", "net_amt", table_layer="ADS", query_policy="lineage_only"
            ),
            metadata_column(
                "hive.air_dws.sales_summary", "total_amt", table_layer="DWS", output_task_id="8002"
            ),
            metadata_column(
                "hive.air_ads.board_metrics", "kpi_amt", table_layer="ADS", output_task_id="8003"
            ),
            metadata_column("hive.air_dws.cycle_a", "val", "INT", output_task_id="8010"),
            metadata_column("hive.air_dws.cycle_b", "val", "INT", output_task_id="8011"),
            metadata_column("hive.air_ads.conflict_tbl", "c1", "INT", output_task_id="8099"),
        ]

        fake_gw.tasks_rows = [
            _task(
                "air_dw",
                "8001",
                "load_dwd_orders",
                kind=1,
                task_src=(
                    'export API_KEY="demo-private-shell"\n'
                    'submit_sql_and_wait "INSERT OVERWRITE TABLE hive.air_dw.orders '
                    "SELECT r.raw_amt AS net_amt FROM hive.air_ods.raw_orders r "
                    "WHERE r.token = 'RawSecretToken999'\""
                ),
            ),
            _task(
                "air_dws",
                "8002",
                "build_sales_summary",
                version="3",
                upstream_tasks=["8001"],
                output_table_name="hive.air_dws.sales_summary",
                task_src=(
                    "SET api_key='demo-private-setting'; "
                    "INSERT OVERWRITE TABLE hive.air_dws.sales_summary "
                    "SELECT o.net_amt AS total_amt "
                    "FROM hive.air_dw.orders o "
                    "LEFT JOIN air_dw.orders amb ON o.net_amt = amb.net_amt "
                    "LEFT JOIN hive.ext_missing.other_tbl ext ON 1 = 1;"
                ),
            ),
            _task(
                "air_ads",
                "8003",
                "build_board_metrics",
                version="2",
                upstream_tasks=["8002"],
                output_table_name="hive.air_ads.board_metrics",
                task_src=(
                    "INSERT OVERWRITE TABLE hive.air_ads.board_metrics "
                    "SELECT s.total_amt AS kpi_amt FROM hive.air_dws.sales_summary s;"
                ),
            ),
            _task(
                "air_dws",
                "8010",
                "cycle_step_a",
                task_src=(
                    "INSERT OVERWRITE TABLE hive.air_dws.cycle_a "
                    "SELECT val FROM hive.air_dws.cycle_b;"
                ),
            ),
            _task(
                "air_dws",
                "8011",
                "cycle_step_b",
                task_src=(
                    "INSERT OVERWRITE TABLE hive.air_dws.cycle_b "
                    "SELECT val FROM hive.air_dws.cycle_a;"
                ),
            ),
            _task(
                "air_ads",
                "8099",
                "conflict_task",
                output_table_name="hive.air_dw.orders",  # conflicts with output_task_id=8099
                task_src="INSERT OVERWRITE TABLE hive.air_dw.orders SELECT 1 AS c1;",
            ),
        ]

        batch_id = pull_metadata(client, maint_h, json={})["batch_id"]

        # Verify zero business-row reads on DTB gateway
        for submitted_sql in fake_gw.submitted_sqls:
            assert "mysql.data_tool_box_emr." in submitted_sql
            assert "dimensions" not in submitted_sql.lower()

        # Verify DB persistence of tasks, edges, and table B2/B3 columns
        check_eng = create_db_engine(settings.database_url)
        try:
            with create_session_factory(check_eng)() as session:
                from semantica_agent.modules.warehouse.usecases import migration_lineage

                facts = [
                    dict(
                        reason="column_exists",
                        table="hive.air_dw.orders",
                        column="net_amt",
                        line=8,
                        batch=batch_id,
                    )
                ]
                deps = migration_lineage(session, settings, "proj_dw", facts)
                assert any(row["source"] == "hive.air_ods.raw_orders.raw_amt" for row in deps)
                assert not migration_lineage(
                    session, settings, "proj_dw", [dict(facts[0], batch="stale")]
                )
                assert not migration_lineage(session, settings, "another", facts)
                scope = dict(project_id="proj_dw", batch_id=batch_id)
                persisted_tasks = session.scalars(
                    select(ZoneBTaskSnapshot).filter_by(**scope)
                ).all()
                persisted_edges = session.scalars(select(ZoneBLineageEdge).filter_by(**scope)).all()
                orders_row = session.scalar(
                    select(ZoneBTableSnapshot).filter_by(**scope, table_fqn="hive.air_dw.orders")
                )
                assert len(persisted_tasks) == 6
                for task in persisted_tasks:
                    assert "demo-private" not in task.resolved_variables_json
                    assert "demo-private" not in task.b3_statements_json
                assert len(persisted_edges) >= 8
                assert orders_row is not None
                assert orders_row.lineage_collected is True
                assert "RawSecretToken999" not in orders_row.b3_etl_sql
                assert "<REDACTED:" in orders_row.b3_etl_sql
        finally:
            check_eng.dispose()

        orders = "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders/lineage-graph"
        assert client.get(orders, headers=viewer_h).status_code == 403
        kb_orders = orders.replace("proj_dw", "proj_kb")
        assert client.get(kb_orders, headers=admin_h).status_code == 422
        for param, status in (("hops=6", 422), ("hops=0", 422), ("column_name=missing_col", 404)):
            assert client.get(f"{orders}?{param}", headers=maint_h).status_code == status

        # Multi-hop column upstream trace from board_metrics.kpi_amt -> raw_orders.raw_amt
        r_col = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_ads.board_metrics/lineage-graph"
            "?column_name=kpi_amt&direction=upstream&hops=3",
            headers=maint_h,
        )
        assert r_col.status_code == 200
        assert "demo-private" not in r_col.text
        g_col = r_col.json()["data"]
        node_fqns = {n["table_fqn"] for n in g_col["nodes"] if n["table_fqn"]}
        assert {
            "hive.air_ads.board_metrics",
            "hive.air_dws.sales_summary",
            "hive.air_dw.orders",
            "hive.air_ods.raw_orders",
        } <= node_fqns
        all_b3 = "\n".join(s["redacted_sql"] for s in g_col["b3_statements"])
        assert "hive.air_ods.raw_orders" in all_b3
        assert "RawSecretToken999" not in all_b3
        assert "<REDACTED:" in all_b3

        # Cross-catalog ambiguity & out-of-snapshot blocking (must NOT jump to doris/hive orders!)
        r_tbl = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dws.sales_summary/lineage-graph"
            "?direction=upstream&hops=2",
            headers=maint_h,
        )
        assert r_tbl.status_code == 200
        g_tbl = r_tbl.json()["data"]
        nodes_by_raw = {n["raw_ref"]: n for n in g_tbl["nodes"]}
        assert "air_dw.orders" in nodes_by_raw
        amb_node = nodes_by_raw["air_dw.orders"]
        assert amb_node["table_fqn"] is None
        assert amb_node["jump_status"] == "ambiguous"
        assert amb_node["jump_allowed"] is False
        assert "doris.air_dw.orders" in (amb_node["jump_warning"] or "")
        ext_node = nodes_by_raw["hive.ext_missing.other_tbl"]
        assert ext_node["jump_allowed"] is False
        assert ext_node["jump_status"] == "out_of_snapshot"

        # Cycle detection visible & terminated safely
        r_cyc = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dws.cycle_a/lineage-graph"
            "?direction=upstream&hops=5",
            headers=maint_h,
        )
        assert r_cyc.status_code == 200
        g_cyc = r_cyc.json()["data"]
        assert g_cyc["has_cycle"] is True
        assert len(g_cyc["cycles"]) >= 1
        assert any(e["is_cycle_edge"] for e in g_cyc["edges"])

        # ID vs FQN conflict diagnostic surfaced & output_table_fqn blocked from wrong jump
        r_conf = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_ads.conflict_tbl/lineage-graph",
            headers=maint_h,
        )
        assert r_conf.status_code == 200
        g_conf = r_conf.json()["data"]
        assert any(d["code"] == "REF_ID_FQN_CONFLICT" for d in g_conf["diagnostics"])

        configure_metadata(client, maint_h, include_lineage=False, confirm_scope_change=True)
        pull_metadata(client, maint_h, json={})
        r_no_lin = client.get(orders, headers=maint_h)
        assert r_no_lin.status_code == 200
        g_no_lin = r_no_lin.json()["data"]
        assert g_no_lin["lineage_collected"] is False
        assert any(d["code"] == "LINEAGE_COLLECTION_DISABLED" for d in g_no_lin["diagnostics"])
