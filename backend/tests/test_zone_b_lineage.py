"""Tests for S05.3 static B2/B3 SQL lineage parser, redaction, cycles, ambiguity & API."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient
from sqlalchemy import select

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

TEST_KEK = "v1:MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="
PROJECT_PULL_SECRET = "dtb-pull-lineage-secret-2026"


class _LineageFakeGateway:
    """Fake DTB gateway recording all submitted SQL to prove zero business-row reads."""

    def __init__(self) -> None:
        self.seq = 0
        self.submitted_sqls: list[str] = []
        self.tables_rows: list[dict[str, Any]] = []
        self.tasks_rows: list[dict[str, Any]] = []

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
        self.submitted_sqls.append(sql)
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
            truncated=False,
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
            truncated=False,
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
    base_stmt = parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=3,
        dialect="spark",
        extractor="spark_sql",
        raw_sql=(
            "INSERT OVERWRITE TABLE hive.air_dws.sales_summary "
            "SELECT o.amount AS gross_amt FROM hive.air_dw.orders o "
            "WHERE o.status = 'PAID' AND o.dt = '${biz_dt}'"
        ),
    )
    diff_filter = parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=3,
        dialect="spark",
        extractor="spark_sql",
        raw_sql=(
            "INSERT OVERWRITE TABLE hive.air_dws.sales_summary "
            "SELECT o.amount AS gross_amt FROM hive.air_dw.orders o "
            "WHERE o.status = 'REFUNDED' AND o.dt = '${biz_dt}'"
        ),
    )
    diff_dialect = parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=3,
        dialect="hive",
        extractor="shell_beeline",
        raw_sql=(
            "INSERT OVERWRITE TABLE hive.air_dws.sales_summary "
            "SELECT o.amount AS gross_amt FROM hive.air_dw.orders o "
            "WHERE o.status = 'PAID' AND o.dt = '${biz_dt}'"
        ),
    )
    diff_macro = parse_sql_statement_static(
        statement_index=1,
        start_line=1,
        end_line=3,
        dialect="spark",
        extractor="spark_sql",
        raw_sql=(
            "INSERT OVERWRITE TABLE hive.air_dws.sales_summary "
            "SELECT o.amount AS gross_amt FROM hive.air_dw.orders o "
            "WHERE o.status = 'PAID' AND o.dt = '${other_dt}'"
        ),
    )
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
            {
                "catalog_name": "hive",
                "database_name": "air_ods",
                "table_name": "raw_orders",
                "column_name": "raw_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
            {
                "catalog_name": "hive",
                "database_name": "air_dw",
                "table_name": "orders",
                "output_task_id": "201",
                "column_name": "net_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
            {
                "catalog_name": "hive",
                "database_name": "air_dws",
                "table_name": "sales_summary",
                "output_task_id": "202",
                "column_name": "total_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
        ],
        whitelist=["hive"],
    )

    raw_tasks = [
        {
            "source_system": "dtb",
            "project_name": "air_dw",
            "task_id": "201",
            "version_id": "1",
            "task_name": "shared_task_name",
            "task_type": 1,  # shell
            "task_src": shell_script,
            "modified_time": "2026-12-14T10:00:00Z",
        },
        {
            "source_system": "dtb",
            "project_name": "air_dw",
            "task_id": "201",
            "version_id": "2",
            "task_name": "shared_task_name",  # version tie on same modified_time
            "task_type": "shell",
            "task_src": (
                'beeline -e "INSERT OVERWRITE TABLE hive.air_dw.orders '
                'SELECT * FROM hive.air_ods.raw_orders"'
            ),
            "modified_time": "2026-12-14T10:00:00Z",
        },
        {
            "source_system": "dolphinscheduler",
            "project_name": "air_dws",
            "task_id": "202",
            "version_id": "1",
            "task_name": "shared_task_name",  # same task_name from different source/project
            "task_type": "spark_sql",
            "upstream_tasks": ["201"],
            "output_table_name": "hive.air_dws.sales_summary",
            "task_src": (
                "WITH base_ord AS (SELECT net_amt FROM hive.air_dw.orders)\n"
                "INSERT OVERWRITE TABLE hive.air_dws.sales_summary\n"
                "SELECT b.net_amt AS total_amt FROM base_ord b;"
            ),
        },
        {
            "source_system": "dtb",
            "project_name": "air_dw",
            "task_id": "203",
            "version_id": "1",
            "task_name": "merge_orders",
            "task_type": 2,  # merge_onself
            "task_conf": json.dumps(
                json.dumps({"params": {"table": "hive.air_dw.orders"}, "table": "ignored.tbl"})
            ),
        },
    ]

    res1 = parse_zone_b_lineage(project_id="proj_dw", raw_task_rows=raw_tasks, parsed_tables=tables)
    res2 = parse_zone_b_lineage(project_id="proj_dw", raw_task_rows=raw_tasks, parsed_tables=tables)

    # Static analysis NEVER executed shell $(touch ...)
    assert not sentinel_file.exists()

    # Deterministic repeat parse
    assert (
        res1.table_bundles["hive.air_dw.orders"].lineage_hash
        == res2.table_bundles["hive.air_dw.orders"].lineage_hash
    )
    assert (
        res1.table_bundles["hive.air_dw.orders"].b3_etl_sql
        == res2.table_bundles["hive.air_dw.orders"].b3_etl_sql
    )
    assert (
        res1.table_bundles["hive.air_dws.sales_summary"].etl_ast_hash
        == res2.table_bundles["hive.air_dws.sales_summary"].etl_ast_hash
    )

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

    fake_gw = _LineageFakeGateway()
    app = create_app(settings)
    app.state.dtb_gateway_client = fake_gw

    with TestClient(app) as client:
        tok = client.post(
            "/api/v1/auth/admin/login",
            json={"username": "ops-admin", "password": "ValidAdminPass!2026"},
        ).json()["data"]["access_token"]
        admin_h = {"Authorization": f"Bearer {tok}"}

        # Member WITHOUT personal DTB Dev Key must be allowed via knowledge:assets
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
            proj_payload: dict[str, Any] = {
                "id": pid,
                "name": pname,
                "type": ptype,
                "initial_members": [{"user_id": "usr_maint", "role_id": "maintainer"}],
            }
            if ptype == "warehouse":
                proj_payload["default_dialect"] = "Doris"
            assert (
                client.post("/api/v1/projects", headers=admin_h, json=proj_payload).status_code
                == 201
            )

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

        fake_gw.tables_rows = [
            {
                "catalog_name": "hive",
                "database_name": "air_ods",
                "table_name": "raw_orders",
                "table_layer": "ODS",
                "column_name": "raw_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
            {
                "catalog_name": "hive",
                "database_name": "air_dw",
                "table_name": "orders",
                "table_layer": "DWD",
                "output_task_id": "8001",
                "column_name": "net_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
            {
                "catalog_name": "doris",
                "database_name": "air_dw",
                "table_name": "orders",
                "table_layer": "ADS",
                "query_policy": "lineage_only",
                "column_name": "net_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
            {
                "catalog_name": "hive",
                "database_name": "air_dws",
                "table_name": "sales_summary",
                "table_layer": "DWS",
                "output_task_id": "8002",
                "column_name": "total_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
            {
                "catalog_name": "hive",
                "database_name": "air_ads",
                "table_name": "board_metrics",
                "table_layer": "ADS",
                "output_task_id": "8003",
                "column_name": "kpi_amt",
                "data_type": "DOUBLE",
                "seq_no": 1,
            },
            {
                "catalog_name": "hive",
                "database_name": "air_dws",
                "table_name": "cycle_a",
                "output_task_id": "8010",
                "column_name": "val",
                "data_type": "INT",
                "seq_no": 1,
            },
            {
                "catalog_name": "hive",
                "database_name": "air_dws",
                "table_name": "cycle_b",
                "output_task_id": "8011",
                "column_name": "val",
                "data_type": "INT",
                "seq_no": 1,
            },
            {
                "catalog_name": "hive",
                "database_name": "air_ads",
                "table_name": "conflict_tbl",
                "output_task_id": "8099",
                "column_name": "c1",
                "data_type": "INT",
                "seq_no": 1,
            },
        ]

        fake_gw.tasks_rows = [
            {
                "source_system": "dtb",
                "project_name": "air_dw",
                "task_id": "8001",
                "version_id": "1",
                "task_name": "load_dwd_orders",
                "task_type": 1,
                "task_src": (
                    'export API_KEY="demo-private-shell"\n'
                    'submit_sql_and_wait "INSERT OVERWRITE TABLE hive.air_dw.orders '
                    "SELECT r.raw_amt AS net_amt FROM hive.air_ods.raw_orders r "
                    "WHERE r.token = 'RawSecretToken999'\""
                ),
            },
            {
                "source_system": "dtb",
                "project_name": "air_dws",
                "task_id": "8002",
                "version_id": "3",
                "task_name": "build_sales_summary",
                "task_type": 3,
                "upstream_tasks": ["8001"],
                "output_table_name": "hive.air_dws.sales_summary",
                "task_src": (
                    "SET api_key='demo-private-setting'; "
                    "INSERT OVERWRITE TABLE hive.air_dws.sales_summary "
                    "SELECT o.net_amt AS total_amt "
                    "FROM hive.air_dw.orders o "
                    "LEFT JOIN air_dw.orders amb ON o.net_amt = amb.net_amt "
                    "LEFT JOIN hive.ext_missing.other_tbl ext ON 1 = 1;"
                ),
            },
            {
                "source_system": "dtb",
                "project_name": "air_ads",
                "task_id": "8003",
                "version_id": "2",
                "task_name": "build_board_metrics",
                "task_type": 3,
                "upstream_tasks": ["8002"],
                "output_table_name": "hive.air_ads.board_metrics",
                "task_src": (
                    "INSERT OVERWRITE TABLE hive.air_ads.board_metrics "
                    "SELECT s.total_amt AS kpi_amt FROM hive.air_dws.sales_summary s;"
                ),
            },
            {
                "source_system": "dtb",
                "project_name": "air_dws",
                "task_id": "8010",
                "version_id": "1",
                "task_name": "cycle_step_a",
                "task_type": 3,
                "task_src": (
                    "INSERT OVERWRITE TABLE hive.air_dws.cycle_a "
                    "SELECT val FROM hive.air_dws.cycle_b;"
                ),
            },
            {
                "source_system": "dtb",
                "project_name": "air_dws",
                "task_id": "8011",
                "version_id": "1",
                "task_name": "cycle_step_b",
                "task_type": 3,
                "task_src": (
                    "INSERT OVERWRITE TABLE hive.air_dws.cycle_b "
                    "SELECT val FROM hive.air_dws.cycle_a;"
                ),
            },
            {
                "source_system": "dtb",
                "project_name": "air_ads",
                "task_id": "8099",
                "version_id": "1",
                "task_name": "conflict_task",
                "task_type": 3,
                "output_table_name": "hive.air_dw.orders",  # conflicts with output_task_id=8099
                "task_src": "INSERT OVERWRITE TABLE hive.air_dw.orders SELECT 1 AS c1;",
            },
        ]

        r_pull = client.post("/api/v1/builds/proj_dw/dtb-pull/trigger", headers=maint_h, json={})
        assert r_pull.status_code == 201
        batch_id = r_pull.json()["data"]["batch_id"]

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
                persisted_tasks = list(
                    session.scalars(
                        select(ZoneBTaskSnapshot).where(
                            ZoneBTaskSnapshot.project_id == "proj_dw",
                            ZoneBTaskSnapshot.batch_id == batch_id,
                        )
                    ).all()
                )
                persisted_edges = list(
                    session.scalars(
                        select(ZoneBLineageEdge).where(
                            ZoneBLineageEdge.project_id == "proj_dw",
                            ZoneBLineageEdge.batch_id == batch_id,
                        )
                    ).all()
                )
                orders_row = session.scalar(
                    select(ZoneBTableSnapshot).where(
                        ZoneBTableSnapshot.batch_id == batch_id,
                        ZoneBTableSnapshot.table_fqn == "hive.air_dw.orders",
                    )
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

        # RBAC & boundary gates on /lineage-graph
        assert (
            client.get(
                "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders/lineage-graph",
                headers=viewer_h,
            ).status_code
            == 403
        )
        assert (
            client.get(
                "/api/v1/knowledge/proj_kb/zone-b/tables/hive.air_dw.orders/lineage-graph",
                headers=admin_h,
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders/lineage-graph?hops=6",
                headers=maint_h,
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders/lineage-graph?hops=0",
                headers=maint_h,
            ).status_code
            == 422
        )
        assert (
            client.get(
                "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders/lineage-graph?column_name=missing_col",
                headers=maint_h,
            ).status_code
            == 404
        )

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

        # Disable include_lineage -> recorded explicitly as uncollected without error
        assert (
            client.put(
                "/api/v1/builds/proj_dw/dtb-pull/config",
                headers=maint_h,
                json={
                    "enabled": True,
                    "cron_expr": "0 2 * * *",
                    "timezone": "UTC",
                    "catalog_whitelist": ["hive", "doris"],
                    "include_lineage": False,
                    "confirm_scope_change": True,
                    "sync_dim_index": False,
                },
            ).status_code
            == 200
        )
        r_pull_disabled = client.post(
            "/api/v1/builds/proj_dw/dtb-pull/trigger", headers=maint_h, json={}
        )
        assert r_pull_disabled.status_code == 201
        r_no_lin = client.get(
            "/api/v1/knowledge/proj_dw/zone-b/tables/hive.air_dw.orders/lineage-graph",
            headers=maint_h,
        )
        assert r_no_lin.status_code == 200
        g_no_lin = r_no_lin.json()["data"]
        assert g_no_lin["lineage_collected"] is False
        assert any(d["code"] == "LINEAGE_COLLECTION_DISABLED" for d in g_no_lin["diagnostics"])
