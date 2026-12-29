"""Tests for authorized DTB metadata pull, integrity gates, resume, and HTTP protocol."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import time
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from warehouse_gateway_helpers import TEST_KEK as TEST_KEK
from warehouse_gateway_helpers import configure_metadata, metadata_clients, pull_metadata

from semantica_agent.app import create_app
from semantica_agent.config import Settings
from semantica_agent.modules.warehouse.gateway import (
    DownloadedArtifact,
    DtbGatewayError,
    HttpDtbGatewayClient,
    PollQueryResult,
    SubmitQueryResult,
    assert_approved_metadata_template,
)

PROJECT_PULL_SECRET = "dtb-pull-proj-dw-key-2026"
PERSONAL_DEV_SECRET = "dtb-dev-personal-key-9999"


class FakeDtbGatewayClient:
    """Deterministic programmable fake AI Gov DTB Gateway for pull lifecycle tests."""

    def __init__(self) -> None:
        self.submit_calls: list[dict[str, Any]] = []
        self.poll_calls: list[str] = []
        self.download_calls: list[str] = []
        self.mode: str = "ok"
        self.tables_rows: list[dict[str, Any]] = [
            {
                "table_id": 101,
                "catalog_name": "hive",
                "database_name": "air_dw",
                "table_name": "dws_air_ticket_sales_1d",
                "table_layer": "DWS",
                "column_name": "net_sales_amt",
                "seq_no": 1,
            },
            {
                "table_id": 102,
                "catalog_name": "hive",
                "database_name": "hotel_dw",
                "table_name": "dwd_hotel_order_di",
                "table_layer": "DWD",
                "column_name": "room_nights",
                "seq_no": 1,
            },
        ]
        self.tasks_rows: list[dict[str, Any]] = [
            {
                "task_id": 5001,
                "version_id": 9,
                "task_name": "dws_air_ticket_sales_1d_etl",
                "task_type": 3,
                "status": 2,
                "project_name": "air_dw",
            }
        ]
        self.seq = 0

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
        self.submit_calls.append(
            {
                "agent_key": agent_key,
                "template_id": template_id,
                "sql": sql,
                "env_id": env_id,
                "data_source": data_source,
                "default_limit": default_limit,
            }
        )
        if self.mode == "submit_unknown":
            raise DtbGatewayError(
                category="submit_unknown",
                code="DTB_SUBMIT_OUTCOME_UNKNOWN",
                message="Gateway connection timed out after submit",
            )
        self.seq += 1
        prefix = "qk_tbl" if template_id == "metadata_tables_v1" else "qk_tsk"
        return SubmitQueryResult(query_key=f"{prefix}_{self.seq}")

    def poll_query_result(self, *, agent_key: str, query_key: str) -> PollQueryResult:
        self.poll_calls.append(query_key)
        if self.mode == "poll_auth_200":
            raise DtbGatewayError(
                category="auth_error",
                code="DTB_GATEWAY_AUTH_FAILED",
                message="DTB poll returned business auth error (403): key lacks catalog grant",
            )
        if self.mode == "poll_pending":
            return PollQueryResult(completed=False, progress=0.4)

        is_table = query_key.startswith("qk_tbl")
        rows = self.tables_rows if is_table else self.tasks_rows
        return PollQueryResult(
            completed=True,
            progress=1.0,
            rows=rows,
            total_count=None if self.mode == "unknown_total" else len(rows),
            pages_received=[1],
            pages_expected=1,
            truncated=False,
        )

    def download_query_artifact(
        self,
        *,
        agent_key: str,
        query_key: str,
        fmt: str = "json",
    ) -> DownloadedArtifact:
        self.download_calls.append(query_key)
        if self.mode == "incomplete_download":
            raise DtbGatewayError(
                category="incomplete_download",
                code="DTB_INCOMPLETE_DOWNLOAD",
                message="DTB download truncated: Content-Length=1024, received=512",
            )
        is_table = query_key.startswith("qk_tbl")
        rows = list(self.tables_rows if is_table else self.tasks_rows)
        body = json.dumps(rows).encode("utf-8")
        sha = hashlib.sha256(body).hexdigest()

        total_count: int | None = len(rows)
        pages_received: list[int] | int | None = [1]
        pages_expected: int | None = 1
        truncated = False
        kind = "table" if is_table else "task"
        if self.mode == f"{kind}_digest_mismatch":
            sha = "0" * 64
        elif self.mode == f"{kind}_empty_attachment":
            rows = []
            body = b"[]"
            sha = hashlib.sha256(body).hexdigest()
        elif self.mode == "unknown_total":
            total_count = None
        elif is_table and self.mode == "gap_pages_list":
            pages_received = [1, 3]
            pages_expected = 3
        elif is_table and self.mode == "gap_pages_count":
            pages_received = 8
            pages_expected = 9
        elif is_table and self.mode == "count_mismatch":
            total_count = len(rows) + 5
        elif is_table and self.mode == "truncated":
            truncated = True

        return DownloadedArtifact(
            content_bytes=body,
            sha256=sha,
            content_disposition='attachment; filename="meta.json"',
            content_type="application/json",
            rows=rows,
            columns=list(rows[0].keys()) if rows else [],
            total_count=total_count,
            pages_received=pages_received,
            pages_expected=pages_expected,
            truncated=truncated,
        )


def test_dtb_pull_gates_scope_isolation_and_restart_resume(
    migrated_settings_factory: Callable[..., tuple[Settings, Path]],
) -> None:
    fake_gw = FakeDtbGatewayClient()
    with metadata_clients(
        migrated_settings_factory, fake_gw, dtb_approved_dim_index_sources="approved_dim_catalog_v1"
    ) as context:
        client, settings, admin_h, maint_h, _, db_path = context

        # 1. knowledge_only rejected; missing Pull Key -> 412 even with Dev Key
        kb_get = client.get("/api/v1/builds/proj_kb/dtb-pull", headers=maint_h)
        assert kb_get.status_code == 422
        assert kb_get.json()["code"] == "PROJECT_NO_WAREHOUSE_ZONE"

        bind_dev = client.put(
            "/api/v1/me/credentials/dtb-dev-key",
            headers=maint_h,
            json={"dev_key": PERSONAL_DEV_SECRET},
        )
        assert bind_dev.status_code == 200

        missing_pull = client.post("/api/v1/builds/proj_dw/dtb-pull/trigger", headers=maint_h)
        assert missing_pull.status_code == 412
        assert missing_pull.json()["code"] == "CREDENTIAL_MISSING_PROJECT_DTB_PULL_KEY"
        assert len(fake_gw.submit_calls) == 0

        # Bind Project Service Pull Key and verify config guards
        bind_pull = client.put(
            "/api/v1/projects/proj_dw/credentials/dtb-pull-key",
            headers=admin_h,
            json={"pull_key": PROJECT_PULL_SECRET},
        )
        assert bind_pull.status_code == 200

        def configure_dimension(source):
            return client.put(
                "/api/v1/builds/proj_dw/dtb-pull/config",
                headers=maint_h,
                json=dict(
                    enabled=True,
                    cron_expr="0 2 * * *",
                    timezone="Asia/Shanghai",
                    catalog_whitelist=["hive.air_dw", "hive.hotel_dw"],
                    include_lineage=True,
                    sync_dim_index=True,
                    dim_index_source=source,
                ),
            )

        bad_dim = configure_dimension("unapproved_source")
        assert bad_dim.status_code == 422
        assert bad_dim.json()["code"] == "DIM_INDEX_SOURCE_NOT_APPROVED"

        good_cfg = configure_dimension("approved_dim_catalog_v1")
        assert good_cfg.status_code == 200
        assert good_cfg.json()["data"]["next_trigger_at_utc"] is not None

        # 2. Successful manual pull uses Project Pull Key and approved templates only
        first_data = pull_metadata(client, maint_h)
        assert first_data["status"] == "succeeded"
        assert first_data["table_row_count"] == 2
        assert first_data["task_row_count"] == 1
        assert first_data["snapshot_status"] == "imported"
        assert first_data["build_status"] == "pending_dispatch"
        # First pull has no baseline -> deletion_inference_allowed is False
        assert first_data["deletion_inference_allowed"] is False
        assert len(fake_gw.submit_calls) == 2
        assert all(c["agent_key"] == PROJECT_PULL_SECRET for c in fake_gw.submit_calls)
        assert all(PERSONAL_DEV_SECRET not in str(c) for c in fake_gw.submit_calls)

        # Verify Pull Key never leaks into DB tables or GET overview
        conn = sqlite3.connect(db_path)
        try:
            row_txt = str(
                conn.execute("SELECT * FROM dtb_pull_batches").fetchall()
                + conn.execute("SELECT * FROM auth_audit_logs").fetchall()
            )
            assert PROJECT_PULL_SECRET not in row_txt
            assert PERSONAL_DEV_SECRET not in row_txt
        finally:
            conn.close()

        # 3. Same-scope second pull enables deletion_inference_allowed=True
        second_data = pull_metadata(client, maint_h)
        assert second_data["status"] == "succeeded"
        assert second_data["deletion_inference_allowed"] is True

        # 4. Negative protocol/integrity modes leave previous succeeded batch intact
        for mode_name, exp_stage, exp_cat in [
            ("poll_auth_200", "poll", "auth_error"),
            ("incomplete_download", "download", "incomplete_download"),
            ("table_digest_mismatch", "verify_integrity", "artifact_digest_mismatch"),
            ("task_digest_mismatch", "verify_integrity", "artifact_digest_mismatch"),
            ("table_empty_attachment", "verify_integrity", "truncated_or_count_mismatch"),
            ("task_empty_attachment", "verify_integrity", "truncated_or_count_mismatch"),
            ("unknown_total", "verify_integrity", "truncated_or_count_mismatch"),
            ("gap_pages_list", "verify_integrity", "incomplete_pagination"),
            ("gap_pages_count", "verify_integrity", "incomplete_pagination"),
            ("count_mismatch", "verify_integrity", "truncated_or_count_mismatch"),
            ("truncated", "verify_integrity", "truncated_or_count_mismatch"),
        ]:
            fake_gw.mode = mode_name
            bad_batch = pull_metadata(client, maint_h)
            assert bad_batch["status"] == "failed", (mode_name, bad_batch)
            assert bad_batch["failure_stage"] == exp_stage
            assert bad_batch["failure_category"] == exp_cat
            assert bad_batch["deletion_inference_allowed"] is False
            assert bad_batch["snapshot_status"] == "rejected"

        # Out-of-scope table returned by gateway triggers scope_violation
        fake_gw.mode = "ok"
        fake_gw.tables_rows.append(
            {
                "table_id": 999,
                "catalog_name": "hive",
                "database_name": "secret_hr_db",
                "table_name": "salary_table",
                "seq_no": 1,
            }
        )
        assert pull_metadata(client, maint_h)["failure_category"] == "scope_violation"
        fake_gw.tables_rows.pop()

        ov_after_fails = client.get("/api/v1/builds/proj_dw/dtb-pull", headers=maint_h)
        assert ov_after_fails.json()["data"]["latest_succeeded_batch_id"] == second_data["batch_id"]

        # 5. Scope shrinkage disables deletion inference & audits scope change
        configure_metadata(
            client, maint_h, catalog_whitelist=["hive.air_dw"], confirm_scope_change=True
        )
        fake_gw.tables_rows = [r for r in fake_gw.tables_rows if r["database_name"] == "air_dw"]
        shrink_batch = pull_metadata(client, maint_h)
        assert shrink_batch["status"] == "succeeded"
        assert shrink_batch["scope_changed"] is True
        assert shrink_batch["deletion_inference_allowed"] is False

        # 6. Unknown submit -> needs_reconcile blocks duplicate trigger & blind resume
        fake_gw.mode = "submit_unknown"
        unk_batch = pull_metadata(client, maint_h)
        assert unk_batch["status"] == "needs_reconcile"
        unk_id = unk_batch["batch_id"]

        dup_trig = client.post("/api/v1/builds/proj_dw/dtb-pull/trigger", headers=maint_h)
        assert dup_trig.status_code == 409
        assert dup_trig.json()["code"] == "BUILD_QUEUE_LOCKED"

        blind_resume = client.post(
            f"/api/v1/builds/proj_dw/dtb-pull/batches/{unk_id}/resume",
            headers=maint_h,
            json={"reconcile_action": "continue_poll"},
        )
        assert blind_resume.status_code == 409
        assert blind_resume.json()["code"] == "DTB_SUBMIT_OUTCOME_UNKNOWN"

        reconcile_ok = client.post(
            f"/api/v1/builds/proj_dw/dtb-pull/batches/{unk_id}/resume",
            headers=maint_h,
            json={"reconcile_action": "mark_failed_to_retry"},
        )
        assert reconcile_ok.status_code == 200
        assert reconcile_ok.json()["data"]["status"] == "failed"

        # 7. Mid-poll pause + full FastAPI app restart resumes WITHOUT duplicate submit
        fake_gw.mode = "poll_pending"
        submit_count_before_pause = len(fake_gw.submit_calls)
        paused_batch = pull_metadata(client, maint_h)
        assert paused_batch["status"] == "polling"
        paused_id = paused_batch["batch_id"]
        persisted_table_qk = paused_batch["table_query_key"]
        assert persisted_table_qk is not None
        assert len(fake_gw.submit_calls) == submit_count_before_pause + 1

    # Simulate worker/server restart with brand new FastAPI instance
    fake_gw.mode = "ok"
    restarted_app = create_app(settings)
    restarted_app.state.dtb_gateway_client = fake_gw
    submits_at_restart = len(fake_gw.submit_calls)

    with TestClient(restarted_app) as restarted_client:
        resumed = restarted_client.post(
            f"/api/v1/builds/proj_dw/dtb-pull/batches/{paused_id}/resume",
            headers=maint_h,
            json={"reconcile_action": "continue_poll"},
        )
        assert resumed.status_code == 200
        resumed_data = resumed.json()["data"]
        assert resumed_data["status"] == "succeeded"
        assert resumed_data["table_query_key"] == persisted_table_qk
        # Only tasks query submitted (1), NEVER re-submitted tables query!
        assert len(fake_gw.submit_calls) == submits_at_restart + 1
        assert fake_gw.submit_calls[-1]["template_id"] == "metadata_tasks_v1"

        # 8. Immediate permission revocation check
        revoke_member = restarted_client.put(
            "/api/v1/projects/proj_dw/members",
            headers=admin_h,
            json={"expected_version": 1, "members": []},
        )
        assert revoke_member.status_code == 200

        denied = restarted_client.get("/api/v1/builds/proj_dw/dtb-pull", headers=maint_h)
        assert denied.status_code == 403
        assert denied.json()["code"] == "IAM_PERMISSION_DENIED"


def test_http_dtb_gateway_client_protocol_and_safety(tmp_path: Path) -> None:
    """Exercise HttpDtbGatewayClient against a real local HTTP server for protocol edge cases."""
    state: dict[str, Any] = {"mode": "ok", "seen_key": ""}
    pagination = {}

    class Handler(BaseHTTPRequestHandler):
        def reply(self, body, *, attachment=False):
            body = state.get("raw", body)
            self.send_response(200)
            if attachment and state["mode"] != "no_disposition":
                self.send_header("Content-Disposition", 'attachment; filename="a.json"')
            self.send_header("Content-Type", "application/json")
            extra = 50 if state["mode"] == "truncated_bytes" else 0
            self.send_header("Content-Length", str(len(body) + extra))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt: str, *args: object) -> None:  # noqa: D401
            return

        def do_POST(self) -> None:
            state["seen_key"] = str(self.headers.get("X-Agent-Key") or "")
            length = int(self.headers.get("Content-Length") or "0")
            _ = self.rfile.read(length)
            if self.path.endswith("/async-execute"):
                body = json.dumps(
                    {"data": {"status": "200", "data": {"queryKey": "gw_k1"}}}
                ).encode()
                self.reply(body)

        def do_GET(self) -> None:
            if "/result/" in self.path:
                if state["mode"] == "auth_200":
                    payload = {"data": {"status": "403", "message": "Forbidden key"}}
                else:
                    payload = {
                        "data": {
                            "status": "200",
                            "data": {
                                "progress": 1.0,
                                "columns": [{"name": "c"}],
                                "data": [[42]],
                                "totalCount": 1,
                                **pagination,
                            },
                        }
                    }
                self.reply(json.dumps(payload).encode())
            elif "/download/" in self.path:
                body = b'\xef\xbb\xbf[{"table_name": "t1"}]'
                if pagination:
                    body = json.dumps(dict(rows=[{"table_name": "t1"}], **pagination)).encode()
                self.reply(body, attachment=True)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        port = server.server_address[1]
        settings = Settings(
            app_env="test",
            database_url=f"sqlite:///{tmp_path / 'http.sqlite3'}",
            dtb_gateway_base_url=f"http://127.0.0.1:{port}/api/v1/gateway/call/ai-dtb",
        )
        client = HttpDtbGatewayClient(settings, timeout_seconds=5.0)

        submit = dict(
            agent_key=PROJECT_PULL_SECRET,
            template_id="metadata_tables_v1",
            env_id=2,
            data_source="presto-emr",
        )
        with pytest.raises(DtbGatewayError) as tpl_exc:
            client.submit_async_query(**submit, sql="SELECT * FROM hive.dimensions.city_dim")
        assert tpl_exc.value.category == "template_violation"
        submit["sql"] = "SELECT t.table_name FROM mysql.data_tool_box_emr.metadata_table t"
        sub = client.submit_async_query(**submit)
        assert sub.query_key == "gw_k1"
        assert state["seen_key"] == PROJECT_PULL_SECRET

        poll_ok = client.poll_query_result(agent_key=PROJECT_PULL_SECRET, query_key="gw_k1")
        assert poll_ok.completed is True
        assert poll_ok.rows == [{"c": 42}]

        dl_ok = client.download_query_artifact(agent_key=PROJECT_PULL_SECRET, query_key="gw_k1")
        assert dl_ok.rows == [{"table_name": "t1"}]

        for request, category in (
            (client.poll_query_result, "business_error"),
            (client.download_query_artifact, "incomplete_download"),
        ):
            pagination.update(totalCount="1", pagesExpected="1", pagesReceived=["1"])
            result = request(agent_key=PROJECT_PULL_SECRET, query_key="gw_k1")
            assert (result.total_count, result.pages_expected, result.pages_received) == (1, 1, [1])
            for field, valid in pagination.copy().items():
                for bad in (True, 1.0, 1.9, "1.0", "１"):
                    pagination[field] = [bad] if field == "pagesReceived" else bad
                    with pytest.raises(DtbGatewayError) as malformed:
                        request(agent_key=PROJECT_PULL_SECRET, query_key="gw_k1")
                    assert malformed.value.category == category
                pagination[field] = valid
        pagination.clear()

        state["mode"] = "auth_200"
        with pytest.raises(DtbGatewayError) as auth_exc:
            client.poll_query_result(agent_key=PROJECT_PULL_SECRET, query_key="gw_k1")
        assert auth_exc.value.category == "auth_error"

        calls = dict(agent_key=PROJECT_PULL_SECRET, query_key="gw_k1")
        for mode in ("no_disposition", "truncated_bytes"):
            state["mode"] = mode
            with pytest.raises(DtbGatewayError) as download_error:
                client.download_query_artifact(**calls)
            assert download_error.value.category == "incomplete_download"

        state["mode"] = "ok"
        for valid, rows in (
            (b'{"rows": []}', []),
            (b'{"columns": ["a","b"], "rows": [[42]]}', [{"a": 42}]),
        ):
            state["raw"] = valid
            assert client.download_query_artifact(**calls).rows == rows
        for invalid in (
            b'[{"a": 1}, false]',
            b'{"rows": [{"a": 1}, null]}',
            b'{"columns": [null, "a"], "rows": [[1,2]]}',
            b'{"columns": ["a", "a"], "rows": [[1,2]]}',
            b'{"columns": ["col_1"], "rows": [[1,2]]}',
            b'{"rows": [{"a":1, "a":2}]}',
            b'{"rows": null, "totalCount": 0}',
            b'{"totalCount": 0}',
            b"\xff",
        ):
            state["raw"] = invalid
            with pytest.raises(DtbGatewayError) as malformed:
                client.download_query_artifact(**calls)
            assert malformed.value.code == "DTB_INCOMPLETE_DOWNLOAD"

        conflicting = b'{"data": {"status":"200", "data":{"queryKey":"a", "queryKey":"b"}}}'
        for invalid in (b"\xff", b"{", conflicting):
            state["raw"] = invalid
            with pytest.raises(DtbGatewayError) as unknown:
                client.submit_async_query(**submit)
            assert unknown.value.code == "DTB_SUBMIT_OUTCOME_UNKNOWN"
            with pytest.raises(DtbGatewayError) as rejected:
                client.poll_query_result(**calls)
            assert rejected.value.code == "DTB_POLL_FAILED"
        state.pop("raw")

        with pytest.raises(DtbGatewayError) as qk_exc:
            client.poll_query_result(agent_key=PROJECT_PULL_SECRET, query_key="../../evil")
        assert qk_exc.value.code == "DTB_INVALID_QUERY_KEY"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


@pytest.mark.parametrize("database", ["dm", "market_dw", "core_v2"])
def test_doris_metadata_uses_catalog_type_and_scopes_tasks_by_output(database):
    from semantica_agent.modules.warehouse.gateway import (
        build_metadata_tables_sql,
        build_metadata_tasks_sql,
    )

    scope = [f"hive.{database}"] * 2
    tables = build_metadata_tables_sql(scope, data_source="doris_ai")
    tasks = build_metadata_tasks_sql(scope, data_source="doris_ai")
    for name, sql in (("tables", tables), ("tasks", tasks)):
        assert_approved_metadata_template(f"metadata_{name}_v1", sql)
        assert "t.catalog_type = 'HIVE'" in sql
        assert sql.count(f"t.database_name = '{database}'") == 1
        assert "t.status = '在用'" in sql and "is_deleted" not in sql
    assert "c.column_type AS data_type" in tables and "AS catalog_name" in tables
    assert "tv.task_type_id AS task_type" in tasks
    assert "tv.modify_time AS modified_time" in tasks
    assert "t.output_task_id" in tasks and "p.project_name IN" not in tasks
    assert "t.catalog_name" in build_metadata_tables_sql(["hive.dm"])


def test_partitions_keep_metadata_scope_and_queries_use_the_selected_gateway():
    from semantica_agent.modules.query.sample_gateway import latest_partition_sql, run_query

    for alias, canonical in (("presto", "presto-emr"), ("doris", "doris_ai")):
        for name in (alias, alias.upper(), canonical):
            settings = Settings(
                app_env="test", database_url="sqlite://", dtb_gateway_default_data_source=name
            )
            assert settings.dtb_gateway_default_data_source == canonical
            typed = canonical == "doris_ai"
            for catalog in ("hive", "HIVE", "emr"):
                for columns in (["dt"], ["dt", "hour"], ["date_id", "hour", "minute"]):
                    table = f"{catalog}.dw.orders"
                    if typed and catalog == "emr":
                        with pytest.raises(ValueError):
                            latest_partition_sql(table, columns, catalog_by_type=typed)
                        continue
                    sql = latest_partition_sql(table, columns, catalog_by_type=typed)
                    assert "t.catalog_type = 'HIVE'" in sql and "t.status = '在用'" in sql
                    assert ("t.catalog_name" in sql) == ("is_deleted" in sql) == (not typed)
                    assert "t.database_name = 'dw'" in sql and "t.table_name = 'orders'" in sql
                    assert all(f"{c}=" in sql for c in columns)
            for dialect, source in (("presto", "presto-emr"), ("doris", "doris_ai")):
                gateway = Mock()
                gateway.submit_personal_query.return_value = SubmitQueryResult(query_key="test")
                gateway.poll_query_result.return_value = PollQueryResult(True, 1, ["n"], [{"n": 1}])
                run_query(
                    gateway,
                    settings,
                    "SELECT 1",
                    dialect,
                    1,
                    lambda _: "test",
                    time.monotonic() + 5,
                )
                assert gateway.submit_personal_query.call_args.kwargs["data_source"] == source


@pytest.mark.parametrize(
    "case", ["intact", "duplicate", "missing", "conflict", "partial_pages", "truncated"]
)
def test_metadata_single_attachment_requires_complete_ordinals(case):
    from semantica_agent.modules.warehouse.usecases import _verified_pages

    rows = [dict(dtb_row_no=n, dtb_row_count=2) for n in (1, 2)]
    if case == "duplicate":
        rows[1]["dtb_row_no"] = 1
    if case == "missing":
        rows[1].pop("dtb_row_count")
    poll = PollQueryResult(completed=True, progress=1, total_count=3 if case == "conflict" else 2)
    artifact = DownloadedArtifact(
        content_bytes=b"test",
        sha256="test",
        content_type="application/json",
        content_disposition="attachment",
        rows=rows,
        total_count=2,
        pages_expected=2 if case == "partial_pages" else None,
        truncated=case == "truncated",
    )
    assert _verified_pages(poll, artifact)[0] == (case == "intact")
