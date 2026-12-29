"""Tests for S05.2 Zone B catalog tree, B1 schema parser, partitions, policy, and diagnostics."""

from __future__ import annotations

from collections.abc import Callable
from itertools import permutations, product
from pathlib import Path

import yaml
from test_zone_b_publication import warehouse as warehouse
from warehouse_gateway_helpers import (
    MetadataGateway,
    bind_metadata_source,
    metadata_clients,
    metadata_column,
    pull_metadata,
)

from semantica_agent.config import Settings
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.warehouse.parser import (
    evaluate_table_query_policy,
    map_tabular_rows_by_headers,
    normalize_table_coordinates,
    parse_zone_b_tables,
)

PROJECT_PULL_SECRET = "dtb-pull-proj-dw-key-2026"


def test_catalog_and_detail_share_live_coverage_after_physical_drift(warehouse):
    from sqlalchemy import event
    from test_alignment import SCAN, data
    from test_build_sources import prepare_warehouse
    from test_join_proofs import release
    from test_zone_b_publication import CATALOG
    from warehouse_build_helpers import SALES, _next

    client, gateway, _, _ = warehouse
    prepare_warehouse(warehouse)
    release(warehouse)
    path = CATALOG.replace("catalog-tree", f"tables/{SALES}")
    assert client.get(path).json()["data"]["declared_coverage"] is True
    row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    row["column_name"] = "new_refund"
    _next(warehouse)
    statements = []

    @event.listens_for(client.app.state.engine, "before_cursor_execute")
    def record_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement.lower())

    detail = data(client.get(path))
    assert detail["declared_coverage"] is True and detail["live_risk_codes"] is None
    assert not any("knowledge_disables" in sql or "table_diff" in sql for sql in statements)
    event.remove(client.app.state.engine, "before_cursor_execute", record_sql)
    report = data(client.post(SCAN, json={"reconcile_side": "c_live"}))
    assert report["coverage_complete"]
    detail = client.get(path).json()["data"]
    tree = client.get(CATALOG, params={"q": SALES}).json()["data"]
    entry = tree["catalogs"][0]["databases"][0]["tables"][0]
    assert entry["declared_coverage"] is detail["declared_coverage"] is True
    assert entry["live_risk_codes"] == detail["live_risk_codes"]
    assert "b1_missing_column" in detail["live_risk_codes"]

    _next(warehouse)
    refreshed = data(client.get(path))
    assert refreshed["declared_coverage"] is True and refreshed["live_risk_codes"] is None


def test_header_mapping_normalization_policy_and_b1_determinism() -> None:
    """Verify header mapping, non-double FQN, name downgrade rule, and deterministic B1 YAML."""
    expected = dict(
        seq_no=1,
        column_name="net_amt",
        table_name="hive.air_dw.orders",
        database_name="air_dw",
        catalog_name="hive",
    )
    for headers in permutations(expected):
        mapped, header_diags = map_tabular_rows_by_headers(
            headers, [[expected[key] for key in headers], [None, "unknown_col"]]
        )
        assert mapped == [expected, {headers[0]: None, headers[1]: "unknown_col"}]
        assert len(header_diags) == 1
        assert header_diags[0]["code"] == "SHORT_ROW_DETECTED"
        assert header_diags[0]["row_index"] == 1

    cat, db, tbl, fqn, already_qualified = normalize_table_coordinates(
        "hive", "air_dw", "hive.air_dw.orders"
    )
    assert (cat, db, tbl, fqn, already_qualified) == (
        "hive",
        "air_dw",
        "orders",
        "hive.air_dw.orders",
        True,
    )

    # Name pattern CANNOT grant queryable when explicit policy denies it
    pol_denied, _r1, _ev1, _d1 = evaluate_table_query_policy(
        catalog_name="hive",
        database_name="air_dw",
        table_name="dws_air_ticket_sales_1d",
        table_layer="DWS",
        whitelist=["hive"],
        explicit_policy="lineage_only",
    )
    assert pol_denied == "lineage_only"

    # Temp table name DOES downgrade otherwise authorized table
    pol_tmp, _r2, ev2, d2 = evaluate_table_query_policy(
        catalog_name="hive",
        database_name="air_dw",
        table_name="tmp_orders_stage",
        table_layer="DWD",
        whitelist=["hive"],
    )
    assert pol_tmp == "lineage_only"
    assert "name_rule:temp_or_staging" in ev2
    assert any(d["code"] == "LINEAGE_ONLY_DOWNGRADED_BY_NAME_RULE" for d in d2)

    # Repeat conversion produces identical B1 SHA and omits cross-table relationships
    orders = "hive.air_dw.orders"
    sample_rows = [
        metadata_column(
            orders,
            "day_num",
            "STRING",
            seq_no=10001,
            qualified=True,
            column_comment="分区日期",
            column_business_comment="备用注释",
            candidate_relationships=[
                {"to_table": "hive.air_dw.dim_user", "join_keys": ["user_id"]}
            ],
        ),
        metadata_column(
            orders,
            "mystery_col",
            "STRING",
            seq_no=None,
            qualified=True,
            column_comment="",
            column_business_comment="业务补充说明",
        ),
    ]
    parsed1 = parse_zone_b_tables(raw_rows=sample_rows, whitelist=["hive"])
    parsed2 = parse_zone_b_tables(raw_rows=sample_rows, whitelist=["hive"])
    assert len(parsed1) == 1
    t1, t2 = parsed1[0], parsed2[0]
    assert t1.b1_sha256 == t2.b1_sha256
    assert t1.partition_columns == ["day_num"]
    assert t1.unknown_seq_columns == ["mystery_col"]
    assert any(d["code"] == "PARTITION_UNKNOWN_FROM_SEQ" for d in t1.diagnostics)
    col_map = {c["column_name"]: c for c in t1.columns}
    assert col_map["day_num"]["comment"] == "分区日期"
    assert col_map["mystery_col"]["comment"] == "业务补充说明"
    assert col_map["mystery_col"]["partition_status"] == "unknown"

    parsed_yaml = yaml.safe_load(t1.b1_ossie_yaml)
    assert "relationships" not in parsed_yaml
    assert parsed_yaml["join_key_uniqueness_proven"] is False
    assert len(t1.cross_table_candidates) == 1
    assert t1.cross_table_candidates[0]["uniqueness_proven"] is False


def test_partition_lists_follow_the_last_definition_of_each_column():
    table = "hive.air_dw.orders"
    for explicit, seq in product((True, False), (None, False, -1, "x", 0, 10000, 10001, "10002")):
        rows = [
            metadata_column(
                table,
                "dt",
                "INT",
                seq_no=1,
                grain=["k", "dt"],
                partition_columns=["dt"] if explicit else [],
            ),
            metadata_column(table, "dt", "STRING", seq_no=seq, grain=["dt", "x"]),
        ]
        (result,) = parse_zone_b_tables(raw_rows=rows, whitelist=["hive"])
        partition = explicit or seq in (10001, "10002")
        unknown = not partition and (seq is None or seq is False or seq in (-1, "x"))
        assert result.partition_columns == (["dt"] if partition else [])
        assert result.unknown_seq_columns == (["dt"] if unknown else [])
        assert result.grain_candidates == ["k", "dt", "x"]
        assert result.columns[0]["data_type"] == "STRING"


def test_zone_b_catalog_detail_and_guards_end_to_end(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Verify catalog isolation, snapshot updates, corrupted-batch fallback and RBAC."""
    fake_gw = MetadataGateway()
    fake_gw.tasks_rows = [
        {
            "task_id": 7001,
            "version_id": 1,
            "task_name": "etl_orders",
            "task_type": 3,
            "status": 2,
            "project_name": "air_dw",
        }
    ]
    with metadata_clients(migrated_settings_factory, fake_gw) as context:
        client, settings, admin_h, maint_h, viewer_h, _ = context

        # RBAC & project-type gates
        assert (
            client.get(
                "/api/v1/knowledge/proj_dw/zone-b/catalog-tree", headers=viewer_h
            ).status_code
            == 403
        )
        r_kb = client.get("/api/v1/knowledge/proj_kb/zone-b/catalog-tree", headers=admin_h)
        assert r_kb.status_code == 422
        assert r_kb.json()["code"] == "PROJECT_NO_WAREHOUSE_ZONE"

        bind_metadata_source(client, admin_h, maint_h, PROJECT_PULL_SECRET)

        # Same table name across two catalogs and two databases.
        orders = "hive.air_dw.orders"
        fake_gw.tables_rows = [
            metadata_column(
                orders,
                "amount",
                "INT",
                table_layer="DWD",
                table_comment="Hive 订单明细",
                output_task_id="7001",
                column_comment="订单金额",
            ),
            metadata_column(orders, "dt", "STRING", seq_no=10001, column_comment="分区日期"),
            metadata_column(orders, "unmapped_seq_col", "STRING", seq_no=None),
            metadata_column(
                "doris.air_dw.orders",
                "dws_metric_amt",
                "BIGINT",
                qualified=True,
                table_layer="ADS",
                query_policy="lineage_only",
                column_comment="Doris 指标表(显式仅血缘)",
            ),
            metadata_column("hive.air_ads.orders", "ads_amt", table_layer="ADS"),
        ]
        assert pull_metadata(client, maint_h, json={})["status"] == "succeeded"

        from semantica_agent.modules.warehouse.usecases import migration_columns

        with create_session_factory(client.app.state.engine)() as session:
            matches = list(
                migration_columns(
                    session,
                    settings,
                    "proj_dw",
                    ["air_dw.orders", "hive.air_dw.orders", "doris.air_dw.orders"],
                    {"amount", "missing"},
                )
            )
            assert [(t, c) for t, c, _ in matches] == [("hive.air_dw.orders", "amount")]
            assert not list(
                migration_columns(
                    session, settings, "other_project", ["hive.air_dw.orders"], {"amount"}
                )
            )

        # Maintainer without personal DTB Dev Key reads tree & details seamlessly
        r_tree = client.get("/api/v1/knowledge/proj_dw/zone-b/catalog-tree", headers=maint_h)
        assert r_tree.status_code == 200
        tree_d = r_tree.json()["data"]
        assert tree_d["personal_key_required"] is False
        assert tree_d["total_tables"] == 3
        assert {c["catalog_name"] for c in tree_d["catalogs"]} == {"doris", "hive"}

        # Cross-catalog & cross-db lookups resolve distinctly without double prefixing
        def detail(fqn):
            result = client.get(f"/api/v1/knowledge/proj_dw/zone-b/tables/{fqn}", headers=maint_h)
            assert result.status_code == 200, result.text
            return result.json()["data"]

        d_hive = detail(orders)
        assert "field_diffs" not in d_hive
        assert d_hive["declared_coverage"] is None and d_hive["live_risk_codes"] is None
        assert d_hive["query_policy"] == "queryable"
        assert d_hive["partition_columns"] == ["dt"]
        assert d_hive["unknown_seq_columns"] == ["unmapped_seq_col"]

        assert detail("doris.air_dw.orders")["query_policy"] == "lineage_only"
        assert detail("hive.air_ads.orders")["columns"][0]["column_name"] == "ads_amt"

        # Batch 2 updates the type and comment of the amount column.
        fake_gw.tables_rows[0] = {
            **fake_gw.tables_rows[0],
            "data_type": "BIGINT",
            "column_comment": "订单实付金额",
        }
        b2_id = pull_metadata(client, maint_h, json={})["batch_id"]
        d_hive_v2 = detail(orders)
        assert d_hive_v2["batch_id"] == b2_id
        amount = next(c for c in d_hive_v2["columns"] if c["column_name"] == "amount")
        assert amount["data_type"] == "BIGINT"
        assert amount["comment"] == "订单实付金额"

        # Batch 3 corrupted (truncated) fails and NEVER replaces batch 2 snapshot
        fake_gw.corrupt_tables = True
        fake_gw.tables_rows = [metadata_column(orders, "broken", "STRING")]
        assert pull_metadata(client, maint_h, json={})["status"] == "failed"
        assert detail(orders)["batch_id"] == b2_id

        # Invalid FQN (422) & missing FQN (404)
        assert (
            client.get(
                "/api/v1/knowledge/proj_dw/zone-b/tables/only_two.parts", headers=maint_h
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.missing_tbl",
                headers=maint_h,
            ).status_code
            == 404
        )
