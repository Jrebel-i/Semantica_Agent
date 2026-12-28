"""Regression and performance tests for BC4: Zone B catalog/grain perf and slimmed payloads."""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime

from fastapi.testclient import TestClient
from sqlalchemy import event
from test_dtb_pull import PROJECT_PULL_SECRET, FakeDtbGatewayClient
from test_zone_b_lineage import _task
from warehouse_gateway_helpers import (
    MetadataGateway,
    bind_metadata_source,
    configure_metadata,
    metadata_clients,
    metadata_column,
    pull_metadata,
)

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import resolve_job_actor
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.warehouse import usecases as warehouse_usecases
from semantica_agent.modules.warehouse.grain import list_grain_declarations
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot

PULL = "/api/v1/builds/proj_dw/dtb-pull"
CATALOG = "/api/v1/knowledge/proj_dw/zone-b/catalog-tree"
GRAIN = "/api/v1/knowledge/proj_dw/zone-b/grain-declarations"


def _seed_202_tables(session, batch_id: str) -> None:
    now = datetime(2026, 1, 2, tzinfo=UTC)
    rows = []
    for idx in range(202):
        db_name = "air_dw" if idx < 101 else "hotel_dw"
        tbl_name = f"orders_{idx:03d}"
        fqn = f"hive.{db_name}.{tbl_name}"
        policy = "queryable" if idx % 3 != 0 else "lineage_only"
        cols = [
            {"column_name": "order_id" if idx == 42 else f"col_{idx}_a", "data_type": "STRING"},
            {"column_name": "amount", "data_type": "BIGINT"},
        ]
        sql = (
            "INSERT OVERWRITE TABLE hive.air_dw.orders_042 "
            "SELECT order_id, amount FROM hive.air_dw.raw GROUP BY order_id, amount"
            if idx == 42
            else "SELECT order_id, amount FROM hive.air_dw.raw"
        )
        rows.append(
            ZoneBTableSnapshot(
                snapshot_table_id=f"snap_{idx:04d}",
                project_id="proj_dw",
                batch_id=batch_id,
                catalog_name="hive",
                database_name=db_name,
                table_name=tbl_name,
                table_fqn=fqn,
                table_layer="DWD",
                table_comment="特殊订单表" if idx == 42 else f"Comment {idx}",
                query_policy=policy,
                policy_reason="whitelist",
                policy_evidence_json='["whitelist:hive"]',
                columns_json=json.dumps(cols),
                partition_columns_json="[]",
                unknown_seq_columns_json="[]",
                grain_candidates_json="[]",
                field_diffs_json="[]",
                diagnostics_json="[]",
                b1_ossie_yaml="x" * 2048,
                b1_sha256="a" * 64,
                schema_core_hash="b" * 64,
                schema_meta_hash="c" * 64,
                cross_table_candidates_json="[]",
                lineage_collected=True,
                b2_lineage_json='{"edges": [], "tasks": []}',
                b3_etl_sql=sql,
                lineage_diagnostics_json="[]",
                created_at=now,
            )
        )
    session.add_all(rows)


def test_p2_10_catalog_tree_filters_before_json_deserialization(
    migrated_settings_factory, monkeypatch
):
    gateway = FakeDtbGatewayClient()
    with metadata_clients(migrated_settings_factory, gateway) as (
        client,
        _,
        admin,
        maint,
        *_,
    ):
        bind_metadata_source(client, admin, maint, PROJECT_PULL_SECRET)
        batch = pull_metadata(client, maint, json={})
        engine = client.app.state.engine
        sessions = create_session_factory(engine)
        with sessions.begin() as db:
            db.query(ZoneBTableSnapshot).filter_by(batch_id=batch["batch_id"]).delete()
            _seed_202_tables(db, batch["batch_id"])

        parse_calls = 0
        real_loads = warehouse_usecases._safe_json_loads

        def counting_loads(raw, default):
            nonlocal parse_calls
            parse_calls += 1
            return real_loads(raw, default)

        monkeypatch.setattr(warehouse_usecases, "_safe_json_loads", counting_loads)

        # Filter by column name on 202 tables: only the matched row's columns_json is parsed.
        res = client.get(CATALOG, params={"q": "order_id"}, headers=maint)
        assert res.status_code == 200, res.text
        data = res.json()["data"]
        assert data["total_tables"] == 202
        assert data["queryable_count"] == 134
        assert data["lineage_only_count"] == 68
        assert [
            t["table_fqn"] for c in data["catalogs"] for d in c["databases"] for t in d["tables"]
        ] == ["hive.air_dw.orders_042"]
        assert parse_calls == 1

        # Filter by non-ASCII table_comment and policy: zero full-batch JSON parsing.
        parse_calls = 0
        res_comment = client.get(
            CATALOG,
            params={"q": "特殊订单", "query_policy": "lineage_only"},
            headers=maint,
        )
        assert res_comment.status_code == 200
        assert res_comment.json()["data"]["total_tables"] == 202
        assert [
            t["table_fqn"]
            for c in res_comment.json()["data"]["catalogs"]
            for d in c["databases"]
            for t in d["tables"]
        ] == ["hive.air_dw.orders_042"]
        assert parse_calls == 1


def test_grain_declarations_202_tables_perf_and_sql_projection(migrated_settings_factory):
    gateway = FakeDtbGatewayClient()
    with metadata_clients(migrated_settings_factory, gateway) as (
        client,
        _,
        admin,
        maint,
        *_,
    ):
        bind_metadata_source(client, admin, maint, PROJECT_PULL_SECRET)
        batch = pull_metadata(client, maint, json={})
        engine = client.app.state.engine
        sessions = create_session_factory(engine)
        with sessions.begin() as db:
            db.get(DtbPullBatch, batch["batch_id"]).snapshot_status = "imported"
            db.query(ZoneBTableSnapshot).filter_by(batch_id=batch["batch_id"]).delete()
            _seed_202_tables(db, batch["batch_id"])

        statements: list[str] = []

        def trace(conn, cursor, sql, params, context, many):
            if "zone_b_" in sql:
                statements.append(sql)

        event.listen(engine, "before_cursor_execute", trace)
        try:
            with sessions() as db:
                actor = resolve_job_actor(
                    db, user_id="usr_maint", project_id="proj_dw", job_id="perf"
                )
                t0 = time.perf_counter()
                result = list_grain_declarations(
                    db,
                    project_id="proj_dw",
                    actor=actor,
                    database="air_dw",
                    table_name="orders_",
                    state=None,
                    page=1,
                    page_size=200,
                )
                elapsed = time.perf_counter() - t0
        finally:
            event.remove(engine, "before_cursor_execute", trace)

        assert result["total"] == 101
        assert result["total_pages"] == 1
        assert len(result["items"]) == 101
        row_42 = next(
            item for item in result["items"] if item["table_fqn"] == "hive.air_dw.orders_042"
        )
        assert row_42["inferred_grain_candidates"] == [["order_id"], ["order_id", "amount"]]
        # Bounded SQL queries (no N+1 per-table queries) and heavy unused blobs excluded.
        assert len(statements) <= 4
        assert not any("b1_ossie_yaml" in s or "b2_lineage_json" in s for s in statements)
        assert elapsed < 1.0


def test_p2_14_dtb_pull_pagination_validation_and_total_pages(migrated_settings_factory):
    gateway = FakeDtbGatewayClient()
    with metadata_clients(migrated_settings_factory, gateway) as (
        client,
        _,
        admin,
        maint,
        *_,
    ):
        with TestClient(client.app, raise_server_exceptions=False, headers=maint) as api:
            # Empty history -> total_pages == 0
            empty_res = api.get(PULL)
            assert empty_res.status_code == 200, empty_res.text
            empty_data = empty_res.json()["data"]
            assert empty_data["total"] == 0
            assert empty_data["total_pages"] == 0
            assert empty_data["page"] == 1
            assert empty_data["page_size"] == 10

            # Invalid bounds -> 422 VALIDATION_ERROR instead of silent clamping
            for params in (
                {"page": 0},
                {"page": -3},
                {"page": 10**18},
                {"page_size": 0},
                {"page_size": -1},
                {"page_size": 101},
            ):
                bad = api.get(PULL, params=params)
                assert bad.status_code == 422, (params, bad.text)
                assert bad.json()["code"] == "VALIDATION_ERROR"

            bind_metadata_source(client, admin, maint, PROJECT_PULL_SECRET)
            for _ in range(3):
                assert pull_metadata(client, maint, json={})["status"] == "succeeded"

            p1 = api.get(PULL, params={"page": 1, "page_size": 2})
            assert p1.status_code == 200
            d1 = p1.json()["data"]
            assert (d1["total"], d1["total_pages"], d1["page"], d1["page_size"]) == (3, 2, 1, 2)
            assert len(d1["items"]) == 2

            p2 = api.get(PULL, params={"page": 2, "page_size": 2})
            assert p2.status_code == 200
            d2 = p2.json()["data"]
            assert (d2["total"], d2["total_pages"], len(d2["items"])) == (3, 2, 1)

            p3 = api.get(PULL, params={"page": 3, "page_size": 2})
            assert p3.status_code == 200
            d3 = p3.json()["data"]
            assert (d3["total"], d3["total_pages"], d3["items"]) == (3, 2, [])


def test_lineage_graph_slimming_and_max_nodes_bound(migrated_settings_factory):
    fake_gw = MetadataGateway()
    fake_gw.tables_rows = [
        metadata_column("hive.air_ods.raw_orders", "raw_amt", "DOUBLE", table_layer="ODS"),
        metadata_column(
            "hive.air_dw.orders", "amt", "DOUBLE", table_layer="DWD", output_task_id="101"
        ),
        metadata_column(
            "hive.air_dws.summary", "kpi", "DOUBLE", table_layer="DWS", output_task_id="102"
        ),
    ]
    fake_gw.tasks_rows = [
        _task(
            "air_dw",
            101,
            "load_orders",
            task_src=(
                "INSERT OVERWRITE TABLE hive.air_dw.orders "
                "SELECT raw_amt AS amt FROM hive.air_ods.raw_orders;"
            ),
        ),
        _task(
            "air_dws",
            102,
            "build_summary",
            task_src=(
                "INSERT OVERWRITE TABLE hive.air_dws.summary "
                "SELECT amt AS kpi FROM hive.air_dw.orders;"
            ),
        ),
    ]
    with metadata_clients(migrated_settings_factory, fake_gw) as (
        client,
        _,
        admin,
        maint,
        *_,
    ):
        bind_metadata_source(client, admin, maint, PROJECT_PULL_SECRET)
        configure_metadata(client, maint, include_lineage=True, confirm_scope_change=True)
        pull_metadata(client, maint, json={})

        url = "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dws.summary/lineage-graph"
        slim_res = client.get(url, params={"direction": "upstream", "hops": 2}, headers=maint)
        assert slim_res.status_code == 200, slim_res.text
        slim_data = slim_res.json()["data"]
        assert slim_data["b2_lineage_json"] == ""
        assert slim_data["b3_etl_sql"] == ""
        assert all(t["b3_redacted_sql"] == "" for t in slim_data["tasks"])
        assert len(slim_data["nodes"]) == 3
        assert len(slim_data["b3_statements"]) >= 1
        assert slim_data["truncated"] is False

        full_res = client.get(
            url,
            params={"direction": "upstream", "hops": 2, "include_details": True},
            headers=maint,
        )
        assert full_res.status_code == 200
        full_data = full_res.json()["data"]
        assert full_data["b2_lineage_json"] != ""
        assert full_data["b3_etl_sql"] != ""
        assert any(t["b3_redacted_sql"] != "" for t in full_data["tasks"])
        assert len(slim_res.text) < len(full_res.text)

        capped_res = client.get(
            url,
            params={"direction": "upstream", "hops": 2, "max_nodes": 2},
            headers=maint,
        )
        assert capped_res.status_code == 200
        capped_data = capped_res.json()["data"]
        assert capped_data["truncated"] is True
        assert len(capped_data["nodes"]) == 2
        kept_ids = {n["node_id"] for n in capped_data["nodes"]}
        assert all(
            e["source_node_id"] in kept_ids and e["target_node_id"] in kept_ids
            for e in capped_data["edges"]
        )

        assert client.get(url, params={"max_nodes": 0}, headers=maint).status_code == 422
        assert client.get(url, params={"max_nodes": 501}, headers=maint).status_code == 422


def test_build_jobs_include_details_false_slims_payload(migrated_settings_factory, tmp_path):
    from test_zone_c_git_commit import _bootstrap_admin_headers

    from semantica_agent.app import create_app

    settings, _ = migrated_settings_factory()
    settings = settings.model_copy(update={"zone_c_git_root": tmp_path / "git"})
    app = create_app(settings)
    with TestClient(app) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        client.headers.update(headers)
        res = client.post(
            "/api/v1/projects",
            json={
                "id": "proj_slim",
                "name": "proj_slim",
                "type": "knowledge_only",
                "initial_members": [{"user_id": uid, "role_id": "admin"}],
            },
        )
        assert res.status_code == 201
        job_id = client.post(
            "/api/v1/builds/proj_slim/jobs",
            json={"mode": "full", "trigger_reason": "首次构建"},
        ).json()["data"]["job_id"]
        assert run_claimed_job(app.state.engine, job_id, settings=settings) == "succeeded"

        full = client.get("/api/v1/builds/proj_slim/jobs")
        assert full.status_code == 200
        assert full.json()["data"]["current"]["job_id"] == job_id

        slim = client.get("/api/v1/builds/proj_slim/jobs", params={"include_details": False})
        assert slim.status_code == 200
        slim_data = slim.json()["data"]
        assert slim_data["report"] is None
        assert slim_data["impacts"] == []
        assert slim_data["current"]["job_id"] == job_id
        assert len(slim_data["items"]) == 1
        assert (
            client.get(
                "/api/v1/builds/proj_slim/jobs",
                params={"include_details": False, "job_id": "missing_job"},
            ).status_code
            == 404
        )


def test_b1_catalog_tree_special_chars_and_unicode_case_differential(migrated_settings_factory):
    """Compare SQL-prefiltered catalog-tree against full-scan Python reference for tricky inputs."""
    gateway = FakeDtbGatewayClient()
    with metadata_clients(migrated_settings_factory, gateway) as (
        client,
        _,
        admin,
        maint,
        *_,
    ):
        bind_metadata_source(client, admin, maint, PROJECT_PULL_SECRET)
        batch = pull_metadata(client, maint, json={})
        engine = client.app.state.engine
        sessions = create_session_factory(engine)
        now = datetime(2026, 1, 2, tzinfo=UTC)
        special_cases = [
            ("hive.air_dw.tbl_abc", "ABC comment", ["col_abc_1"]),
            ("hive.air_dw.tbl_cn", "订单主表", ["订单编号"]),
            ("hive.air_dw.tbl_like", "prefix A_%/ suffix", ["col_A_%/x"]),
            ("hive.air_dw.tbl_quote", "plain", ['foo"bar']),
            ("hive.air_dw.tbl_slash", "plain", [r"a\b"]),
            ("hive.air_dw.tbl_cn_quote", "plain", ['中"文']),
            ("hive.air_dw.tbl_unicode", "Saison Été", ["col_été"]),
            ("hive.air_dw.tbl_upper_unicode", "plain", ["COL_ÉTÉ"]),
            ("hive.air_dw.tbl_u212a", "plain", ["\u212aelvin"]),
            ("hive.air_dw.tbl_u0130", "plain", ["\u0130tem"]),
            ("hive.air_dw.tbl_noise", "unrelated", ["amount"]),
        ]
        with sessions.begin() as db:
            db.query(ZoneBTableSnapshot).filter_by(batch_id=batch["batch_id"]).delete()
            for idx, (fqn, comment, cols) in enumerate(special_cases):
                _, db_name, tbl_name = fqn.split(".")
                db.add(
                    ZoneBTableSnapshot(
                        snapshot_table_id=f"sp_{idx}",
                        project_id="proj_dw",
                        batch_id=batch["batch_id"],
                        catalog_name="hive",
                        database_name=db_name,
                        table_name=tbl_name,
                        table_fqn=fqn,
                        table_layer="DWD",
                        table_comment=comment,
                        query_policy="queryable",
                        policy_reason="whitelist",
                        policy_evidence_json='["whitelist:hive"]',
                        columns_json=json.dumps(
                            [{"column_name": c, "data_type": "STRING"} for c in cols],
                            ensure_ascii=(idx % 2 == 0),
                        ),
                        partition_columns_json="[]",
                        unknown_seq_columns_json="[]",
                        grain_candidates_json="[]",
                        field_diffs_json="[]",
                        diagnostics_json="[]",
                        b1_ossie_yaml="x: 1",
                        b1_sha256="a" * 64,
                        schema_core_hash="b" * 64,
                        schema_meta_hash="c" * 64,
                        cross_table_candidates_json="[]",
                        lineage_collected=False,
                        b2_lineage_json="{}",
                        b3_etl_sql="",
                        lineage_diagnostics_json="[]",
                        created_at=now,
                    )
                )

        queries = [
            "abc",
            "订单",
            "A_%/ ",
            'foo"bar',
            r"a\b",
            '中"文',
            "Été",
            "kelvin",
            "\u212aelvin",
            "\u0307tem",
            "\u0130tem",
        ]
        for raw_q in queries:
            needle = raw_q.strip().lower()
            expected_fqns = sorted(
                fqn
                for fqn, comment, cols in special_cases
                if needle in fqn.lower()
                or needle in comment.lower()
                or any(needle in c.lower() for c in cols)
            )
            res = client.get(CATALOG, params={"q": raw_q}, headers=maint)
            assert res.status_code == 200, (raw_q, res.text)
            actual_fqns = sorted(
                t["table_fqn"]
                for c in res.json()["data"]["catalogs"]
                for d in c["databases"]
                for t in d["tables"]
            )
            assert actual_fqns == expected_fqns, (raw_q, actual_fqns, expected_fqns)


def test_b2_n1_build_jobs_impacts_verified_and_undefer_queries(migrated_settings_factory, tmp_path):
    from test_zone_c_git_commit import _bootstrap_admin_headers

    from semantica_agent.app import create_app
    from semantica_agent.modules.builds.models import Build

    settings, _ = migrated_settings_factory()
    settings = settings.model_copy(update={"zone_c_git_root": tmp_path / "git"})
    app = create_app(settings)
    with TestClient(app) as client:
        uid, headers = _bootstrap_admin_headers(client, settings)
        client.headers.update(headers)
        res = client.post(
            "/api/v1/projects",
            json={
                "id": "proj_b2",
                "name": "proj_b2",
                "type": "knowledge_only",
                "initial_members": [{"user_id": uid, "role_id": "admin"}],
            },
        )
        assert res.status_code == 201
        # Empty project (no current release) -> impacts_verified=True for include_details=False
        empty_slim = client.get("/api/v1/builds/proj_b2/jobs", params={"include_details": False})
        assert empty_slim.status_code == 200
        assert empty_slim.json()["data"]["impacts_verified"] is True

        job_id = client.post(
            "/api/v1/builds/proj_b2/jobs",
            json={"mode": "full", "trigger_reason": "首次构建"},
        ).json()["data"]["job_id"]
        assert run_claimed_job(app.state.engine, job_id, settings=settings) == "succeeded"

        sql_log: list[str] = []

        def trace(conn, cursor, sql, params, context, many):
            if "knowledge_builds" in sql:
                sql_log.append(sql)

        event.listen(app.state.engine, "before_cursor_execute", trace)
        try:
            # 1) include_details=False with valid current -> impacts_verified=False, no blob loads
            sql_log.clear()
            slim = client.get("/api/v1/builds/proj_b2/jobs", params={"include_details": False})
            assert slim.status_code == 200
            assert slim.json()["data"]["impacts_verified"] is False
            assert slim.json()["data"]["impacts"] == []
            assert slim.json()["data"]["report"] is None
            assert not any("manifest" in s or "report_json" in s for s in sql_log)

            # 2) include_details=True with valid current -> manifest & report_json undeferred
            sql_log.clear()
            full = client.get("/api/v1/builds/proj_b2/jobs")
            assert full.status_code == 200
            assert full.json()["data"]["impacts_verified"] is True
            assert len(sql_log) <= 5
            assert any("manifest" in s for s in sql_log)
            assert any("report_json" in s for s in sql_log)
        finally:
            event.remove(app.state.engine, "before_cursor_execute", trace)

        # 3) Corrupted manifest -> impacts_verified=False for both include_details=True and False
        sessions = create_session_factory(app.state.engine)
        with sessions.begin() as db:
            db.get(Build, job_id).manifest = '{"corrupt": true}'
        for include_details in (True, False):
            corrupt_res = client.get(
                "/api/v1/builds/proj_b2/jobs",
                params={"include_details": include_details},
            )
            assert corrupt_res.status_code == 200
            assert corrupt_res.json()["data"]["impacts_verified"] is False
            assert corrupt_res.json()["data"]["impacts"] == []


def test_b3_lineage_truncation_root_cycles_and_diagnostics(migrated_settings_factory):
    from semantica_agent.modules.warehouse.models import ZoneBLineageEdge, ZoneBTaskSnapshot

    fake_gw = MetadataGateway()
    fake_gw.tables_rows = [
        metadata_column("hive.air_dw.tbl_a", "amt", "DOUBLE", table_layer="DWD"),
        metadata_column("hive.air_dw.tbl_b", "amt", "DOUBLE", table_layer="DWD"),
        metadata_column("hive.air_dw.tbl_c", "amt", "DOUBLE", table_layer="DWD"),
    ]
    with metadata_clients(migrated_settings_factory, fake_gw) as (
        client,
        _,
        admin,
        maint,
        *_,
    ):
        bind_metadata_source(client, admin, maint, PROJECT_PULL_SECRET)
        batch = pull_metadata(client, maint, json={})
        bid = batch["batch_id"]
        now = datetime(2026, 1, 2, tzinfo=UTC)
        sessions = create_session_factory(client.app.state.engine)
        with sessions.begin() as db:
            db.query(ZoneBLineageEdge).filter_by(batch_id=bid).delete()
            db.query(ZoneBTaskSnapshot).filter_by(batch_id=bid).delete()
            for idx, (tid, fqn, diag_code) in enumerate(
                [
                    ("t_a", "hive.air_dw.tbl_a", "DIAG_FROM_A"),
                    ("t_b", "hive.air_dw.tbl_b", "DIAG_FROM_B"),
                    ("t_c", "hive.air_dw.tbl_c", "DIAG_FROM_C"),
                ]
            ):
                db.add(
                    ZoneBTaskSnapshot(
                        snapshot_task_id=f"st_{idx}",
                        project_id="proj_dw",
                        batch_id=bid,
                        source_system="dtb",
                        source_project_name="air_dw",
                        task_id=tid,
                        version_id="1",
                        task_identity_key=f"dtb:air_dw:{tid}:1",
                        task_name=f"task_{tid}",
                        task_type="spark",
                        dialect="spark",
                        parse_status="parsed",
                        output_table_fqn=fqn,
                        upstream_task_ids_json="[]",
                        resolved_variables_json="{}",
                        unresolved_variables_json="[]",
                        temp_views_json="{}",
                        b3_statements_json="[]",
                        b3_redacted_sql="",
                        diagnostics_json=json.dumps([{"code": diag_code, "message": diag_code}]),
                        raw_static_hash="h" * 64,
                        created_at=now,
                    )
                )
            db.flush()

            def add_edge(eid, st_id, level, ev, src, src_col, tgt, tgt_col):
                db.add(
                    ZoneBLineageEdge(
                        edge_id=eid,
                        project_id="proj_dw",
                        batch_id=bid,
                        snapshot_task_id=st_id,
                        edge_level=level,
                        evidence_source=ev,
                        source_raw_ref=src,
                        source_table_fqn=src,
                        source_column=src_col,
                        target_raw_ref=tgt,
                        target_table_fqn=tgt,
                        target_column=tgt_col,
                        parse_status="unknown" if ev == "merge_onself" else "parsed",
                        source_resolution_status="resolved",
                        target_resolution_status="resolved",
                        statement_index=0,
                        created_at=now,
                    )
                )

            # Case 1 & 2: pure 3-cycle A -> B -> C -> A (downstream from A)
            add_edge(
                "e_ab",
                "st_1",
                "table",
                "spark_sql",
                "hive.air_dw.tbl_a",
                None,
                "hive.air_dw.tbl_b",
                None,
            )
            add_edge(
                "e_bc",
                "st_2",
                "table",
                "spark_sql",
                "hive.air_dw.tbl_b",
                None,
                "hive.air_dw.tbl_c",
                None,
            )
            add_edge(
                "e_ca",
                "st_0",
                "table",
                "spark_sql",
                "hive.air_dw.tbl_c",
                None,
                "hive.air_dw.tbl_a",
                None,
            )

        url_a = "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.tbl_a/lineage-graph"

        # Test 1: max_nodes=1 on A->B->C->A drops B & C -> no cycle, no B/C diagnostics
        r1 = client.get(
            url_a, params={"direction": "downstream", "hops": 3, "max_nodes": 1}, headers=maint
        )
        assert r1.status_code == 200, r1.text
        d1 = r1.json()["data"]
        assert d1["truncated"] is True
        assert [n["node_id"] for n in d1["nodes"]] == ["hive.air_dw.tbl_a"]
        assert d1["edges"] == []
        assert d1["has_cycle"] is False
        assert d1["cycles"] == []
        diag_codes_1 = {diag["code"] for diag in d1["diagnostics"]}
        assert "DIAG_FROM_B" not in diag_codes_1
        assert "DIAG_FROM_C" not in diag_codes_1

        # Test 2: max_nodes=2 on A->B->C->A keeps A & B and edge A->B -> is_cycle_edge=False
        r2 = client.get(
            url_a, params={"direction": "downstream", "hops": 3, "max_nodes": 2}, headers=maint
        )
        assert r2.status_code == 200
        d2 = r2.json()["data"]
        assert d2["truncated"] is True
        assert d2["has_cycle"] is False
        assert d2["cycles"] == []
        assert len(d2["edges"]) == 1
        assert d2["edges"][0]["is_cycle_edge"] is False
        assert {diag["code"] for diag in d2["diagnostics"]} <= {"DIAG_FROM_A", "DIAG_FROM_B"}

        # Test 3: Column query A::amt with fallback edge and max_nodes=1 -> keeps A::amt!
        with sessions.begin() as db:
            db.add(
                ZoneBLineageEdge(
                    edge_id="e_fallback",
                    project_id="proj_dw",
                    batch_id=bid,
                    snapshot_task_id="st_1",
                    edge_level="table",
                    evidence_source="merge_onself",
                    source_raw_ref="hive.air_dw.tbl_b",
                    source_table_fqn="hive.air_dw.tbl_b",
                    source_column=None,
                    target_raw_ref="hive.air_dw.tbl_a",
                    target_table_fqn="hive.air_dw.tbl_a",
                    target_column=None,
                    parse_status="unknown",
                    source_resolution_status="resolved",
                    target_resolution_status="resolved",
                    statement_index=0,
                    created_at=now,
                )
            )
            db.add(
                ZoneBLineageEdge(
                    edge_id="e_col",
                    project_id="proj_dw",
                    batch_id=bid,
                    snapshot_task_id="st_0",
                    edge_level="column",
                    evidence_source="spark_sql",
                    source_raw_ref="hive.air_dw.tbl_b",
                    source_table_fqn="hive.air_dw.tbl_b",
                    source_column="amt",
                    target_raw_ref="hive.air_dw.tbl_a",
                    target_table_fqn="hive.air_dw.tbl_a",
                    target_column="amt",
                    parse_status="parsed",
                    source_resolution_status="resolved",
                    target_resolution_status="resolved",
                    statement_index=0,
                    created_at=now,
                )
            )
        r3 = client.get(
            url_a,
            params={"column_name": "amt", "direction": "upstream", "hops": 2, "max_nodes": 1},
            headers=maint,
        )
        assert r3.status_code == 200
        d3 = r3.json()["data"]
        assert d3["truncated"] is True
        assert [n["node_id"] for n in d3["nodes"]] == ["hive.air_dw.tbl_a::amt"]

        # Test 4: A -> B -> A 2-node cycle truncated to max_nodes=1 -> has_cycle=False
        # Also verify dropped task B's aggregated root diagnostic is excluded
        # while standalone root diagnostic stays!
        with sessions.begin() as db:
            root_tbl = (
                db.query(ZoneBTableSnapshot)
                .filter_by(batch_id=bid, table_fqn="hive.air_dw.tbl_a")
                .one()
            )
            root_tbl.lineage_diagnostics_json = json.dumps(
                [
                    {"code": "DIAG_FROM_B", "message": "DIAG_FROM_B"},
                    {"code": "DIAG_ROOT_ONLY", "message": "DIAG_ROOT_ONLY"},
                ]
            )
            db.query(ZoneBLineageEdge).filter_by(batch_id=bid).delete()
            add_edge(
                "e2_ab",
                "st_1",
                "table",
                "spark_sql",
                "hive.air_dw.tbl_a",
                None,
                "hive.air_dw.tbl_b",
                None,
            )
            add_edge(
                "e2_ba",
                "st_0",
                "table",
                "spark_sql",
                "hive.air_dw.tbl_b",
                None,
                "hive.air_dw.tbl_a",
                None,
            )
        r4 = client.get(
            url_a, params={"direction": "both", "hops": 2, "max_nodes": 1}, headers=maint
        )
        assert r4.status_code == 200
        d4 = r4.json()["data"]
        assert d4["has_cycle"] is False
        assert d4["cycles"] == []
        assert d4["edges"] == []
        diag_codes = {d["code"] for d in d4["diagnostics"]}
        assert "DIAG_FROM_B" not in diag_codes
        assert "DIAG_ROOT_ONLY" in diag_codes
