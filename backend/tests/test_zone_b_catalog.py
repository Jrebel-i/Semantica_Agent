"""Tests for S05.2 Zone B catalog tree, B1 schema parser, partitions, policy, and diagnostics."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml
from fastapi.testclient import TestClient

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.iam.models import AuthSession, IamUser
from semantica_agent.modules.iam.security import hash_password, issue_session_jwt
from semantica_agent.modules.iam.usecases import bootstrap_admin_user
from semantica_agent.modules.warehouse.gateway import (
    DownloadedArtifact,
    PollQueryResult,
    SubmitQueryResult,
    assert_approved_metadata_template,
)
from semantica_agent.modules.warehouse.parser import (
    evaluate_table_query_policy,
    map_tabular_rows_by_headers,
    normalize_table_coordinates,
    parse_zone_b_tables,
)

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
PROJECT_PULL_SECRET = "dtb-pull-proj-dw-key-2026"


class _CatalogFakeGateway:
    """Fake DTB gateway supporting multiple pull snapshots and corrupted batch simulation."""

    def __init__(self) -> None:
        self.seq = 0
        self.corrupt_tables = False
        self.tables_rows: list[dict[str, Any]] = []
        self.tasks_rows: list[dict[str, Any]] = [
            {
                "task_id": 7001,
                "version_id": 1,
                "task_name": "etl_orders",
                "task_type": 3,
                "status": 2,
                "project_name": "air_dw",
            }
        ]

    def submit_async_query(
        self,
        *,
        agent_key: str,
        template_id: str,
        sql: str,
        env_id: int,
        data_source: str,
        default_limit: int = 0,
    ) -> SubmitQueryResult:
        assert_approved_metadata_template(template_id, sql)
        self.seq += 1
        return SubmitQueryResult(query_key=f"q_{template_id}_{self.seq}")

    def poll_query_result(self, *, agent_key: str, query_key: str) -> PollQueryResult:
        rows = self.tables_rows if "tables" in query_key else self.tasks_rows
        return PollQueryResult(
            completed=True,
            progress=1.0,
            rows=rows,
            total_count=len(rows),
            pages_received=[1],
            pages_expected=1,
            truncated=self.corrupt_tables and "tables" in query_key,
        )

    def download_query_artifact(
        self, *, agent_key: str, query_key: str, fmt: str = "json"
    ) -> DownloadedArtifact:
        rows = self.tables_rows if "tables" in query_key else self.tasks_rows
        body = json.dumps({"rows": rows}).encode("utf-8")
        return DownloadedArtifact(
            content_bytes=body,
            sha256=hashlib.sha256(body).hexdigest(),
            content_disposition="attachment; filename=meta.json",
            content_type="application/json",
            rows=rows,
            total_count=len(rows),
            pages_received=[1],
            pages_expected=1,
            truncated=self.corrupt_tables and "tables" in query_key,
        )


def _seed_member_headers(
    settings: Settings,
    *,
    user_id: str,
    username: str,
    role_id: str,
) -> dict[str, str]:
    engine = create_db_engine(settings.database_url)
    now = datetime.now(UTC)
    sid = f"sess_{user_id}"
    try:
        with create_session_factory(engine)() as session:
            session.add(
                IamUser(
                    user_id=user_id,
                    username=username,
                    display_name=username,
                    auth_method="password",
                    status="active",
                    role_id=role_id,
                    password_hash=hash_password("MemberPass!2026"),
                    created_at=now,
                    updated_at=now,
                )
            )
            session.flush()
            session.add(
                AuthSession(
                    session_id=sid,
                    user_id=user_id,
                    auth_method="password",
                    issued_at=now,
                    expires_at=now + timedelta(hours=8),
                )
            )
            session.commit()
    finally:
        engine.dispose()

    tok = issue_session_jwt(
        secret=settings.auth_secret_key,
        user_id=user_id,
        session_id=sid,
        issued_at=now,
        expires_at=now + timedelta(hours=8),
    )
    return {"Authorization": f"Bearer {tok}"}


def test_header_mapping_normalization_policy_and_b1_determinism() -> None:
    """Verify header mapping, non-double FQN, name downgrade rule, and deterministic B1 YAML."""
    mapped, header_diags = map_tabular_rows_by_headers(
        ["seq_no", "column_name", "table_name", "database_name", "catalog_name"],
        [
            [1, "net_amt", "hive.air_dw.orders", "air_dw", "hive"],
            [None, "unknown_col"],
        ],
    )
    assert mapped[0]["column_name"] == "net_amt"
    assert len(header_diags) == 1
    assert header_diags[0]["code"] == "SHORT_ROW_DETECTED"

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
    sample_rows = [
        {
            "catalog_name": "hive",
            "database_name": "air_dw",
            "table_name": "hive.air_dw.orders",
            "column_name": "day_num",
            "data_type": "STRING",
            "seq_no": 10001,
            "column_comment": "分区日期",
            "column_business_comment": "备用注释",
            "candidate_relationships": [
                {"to_table": "hive.air_dw.dim_user", "join_keys": ["user_id"]}
            ],
        },
        {
            "catalog_name": "hive",
            "database_name": "air_dw",
            "table_name": "hive.air_dw.orders",
            "column_name": "mystery_col",
            "data_type": "STRING",
            "seq_no": None,
            "column_comment": "",
            "column_business_comment": "业务补充说明",
        },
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


def test_zone_b_catalog_detail_diffs_and_guards_end_to_end(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    """Verify multi-catalog same-name separation, diffs, corrupted-batch isolation, and RBAC."""
    base_settings, _db_path = migrated_settings_factory()
    settings = base_settings.model_copy(
        update={
            "credential_master_keys": TEST_KEK,
            "credential_active_key_version": "v1",
            "dtb_pull_poll_interval_seconds": 0.0,
            "dtb_pull_max_sync_polls": 1,
        }
    )
    engine = create_db_engine(settings.database_url)
    try:
        bootstrap_admin_user(
            engine,
            username="ops-admin",
            password="ValidAdminPass!2026",
            display_name="平台管理员",
        )
    finally:
        engine.dispose()

    fake_gw = _CatalogFakeGateway()
    app = create_app(settings)
    app.state.dtb_gateway_client = fake_gw

    with TestClient(app) as client:
        tok = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        ).json()["data"]["access_token"]
        admin_h = {"Authorization": f"Bearer {tok}"}

        # Member WITHOUT personal DTB Dev Key can still read structure via knowledge:assets
        maint_h = _seed_member_headers(
            settings, user_id="usr_maint", username="maint", role_id="maintainer"
        )
        viewer_h = _seed_member_headers(
            settings, user_id="usr_user", username="plain_user", role_id="user"
        )

        for pid, pname, ptype in (
            ("proj_dw", "数仓甲", "warehouse"),
            ("proj_kb", "纯知识乙", "knowledge_only"),
        ):
            payload_proj: dict[str, Any] = {
                "id": pid,
                "name": pname,
                "type": ptype,
                "initial_members": [{"user_id": "usr_maint", "role_id": "maintainer"}],
            }
            if ptype == "warehouse":
                payload_proj["default_dialect"] = "Doris"
            assert (
                client.post(
                    "/api/v1/projects",
                    headers=admin_h,
                    json=payload_proj,
                ).status_code
                == 201
            )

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

        # Configure whitelist covering both `hive` and `doris`, plus Project Pull Key
        assert (
            client.put(
                "/api/v1/projects/proj_dw/credentials/dtb-pull-key",
                headers=admin_h,
                json={"pull_key": PROJECT_PULL_SECRET},
            ).status_code
            == 200
        )
        assert (
            client.put(
                "/api/v1/builds/proj_dw/dtb-pull/config",
                headers=maint_h,
                json={
                    "enabled": True,
                    "cron_expr": "0 2 * * *",
                    "timezone": "UTC",
                    "catalog_whitelist": ["hive", "doris"],
                    "include_lineage": True,
                    "sync_dim_index": False,
                },
            ).status_code
            == 200
        )

        # Batch 1: cross-catalog same-db same-table & same-catalog diff-db same-table
        fake_gw.tables_rows = [
            {
                "catalog_name": "hive",
                "database_name": "air_dw",
                "table_name": "orders",
                "table_layer": "DWD",
                "table_comment": "Hive 订单明细",
                "output_task_id": "7001",
                "column_name": "amount",
                "data_type": "INT",
                "seq_no": 1,
                "column_comment": "订单金额",
            },
            {
                "catalog_name": "hive",
                "database_name": "air_dw",
                "table_name": "orders",
                "column_name": "dt",
                "data_type": "STRING",
                "seq_no": 10001,
                "column_comment": "分区日期",
            },
            {
                "catalog_name": "hive",
                "database_name": "air_dw",
                "table_name": "orders",
                "column_name": "unmapped_seq_col",
                "data_type": "STRING",
                "seq_no": None,
            },
            {
                "catalog_name": "doris",
                "database_name": "air_dw",
                "table_name": "doris.air_dw.orders",
                "table_layer": "ADS",
                "query_policy": "lineage_only",
                "column_name": "dws_metric_amt",
                "data_type": "BIGINT",
                "seq_no": 1,
                "column_comment": "Doris 指标表(显式仅血缘)",
            },
            {
                "catalog_name": "hive",
                "database_name": "air_ads",
                "table_name": "orders",
                "table_layer": "ADS",
                "column_name": "ads_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
        ]
        r_pull1 = client.post("/api/v1/builds/proj_dw/dtb-pull/trigger", headers=maint_h, json={})
        assert r_pull1.status_code == 201
        assert r_pull1.json()["data"]["status"] == "succeeded"

        from semantica_agent.modules.warehouse.usecases import migration_columns

        with create_session_factory(engine)() as session:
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
        r_hive_dw = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders",
            headers=maint_h,
        )
        assert r_hive_dw.status_code == 200
        d_hive = r_hive_dw.json()["data"]
        assert d_hive["query_policy"] == "queryable"
        assert d_hive["partition_columns"] == ["dt"]
        assert d_hive["unknown_seq_columns"] == ["unmapped_seq_col"]

        r_doris_dw = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/doris.air_dw.orders",
            headers=maint_h,
        )
        assert r_doris_dw.status_code == 200
        assert r_doris_dw.json()["data"]["query_policy"] == "lineage_only"

        r_hive_ads = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_ads.orders",
            headers=maint_h,
        )
        assert r_hive_ads.status_code == 200
        assert r_hive_ads.json()["data"]["columns"][0]["column_name"] == "ads_amt"

        # Batch 2 updates hive.air_dw.orders (INT -> BIGINT) -> before/after diffs captured
        fake_gw.tables_rows[0] = {
            **fake_gw.tables_rows[0],
            "data_type": "BIGINT",
            "column_comment": "订单实付金额",
        }
        r_pull2 = client.post("/api/v1/builds/proj_dw/dtb-pull/trigger", headers=maint_h, json={})
        assert r_pull2.status_code == 201
        b2_id = r_pull2.json()["data"]["batch_id"]

        d_hive_v2 = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders",
            headers=maint_h,
        ).json()["data"]
        assert d_hive_v2["batch_id"] == b2_id
        diff_kinds = {d["diff_kind"] for d in d_hive_v2["field_diffs"]}
        assert {"type_changed", "comment_changed"} <= diff_kinds

        # Batch 3 corrupted (truncated) fails and NEVER replaces batch 2 snapshot
        fake_gw.corrupt_tables = True
        fake_gw.tables_rows = [
            {
                "catalog_name": "hive",
                "database_name": "air_dw",
                "table_name": "orders",
                "column_name": "broken",
                "data_type": "STRING",
                "seq_no": 1,
            }
        ]
        r_pull3 = client.post("/api/v1/builds/proj_dw/dtb-pull/trigger", headers=maint_h, json={})
        assert r_pull3.json()["data"]["status"] == "failed"

        d_after_corrupt = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders",
            headers=maint_h,
        ).json()["data"]
        assert d_after_corrupt["batch_id"] == b2_id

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
