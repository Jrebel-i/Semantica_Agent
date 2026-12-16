"""Personal DTB queries use a local gateway and synthetic partition evidence only."""

import json
import threading
import time
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock

import pytest
import sqlglot

from semantica_agent.config import Settings
from semantica_agent.modules.query.sample_gateway import (
    latest_partition_sql,
    resolve_latest,
    run_query,
)
from semantica_agent.modules.warehouse.gateway import (
    DtbGatewayError,
    HttpDtbGatewayClient,
    PollQueryResult,
    SubmitQueryResult,
)


@pytest.fixture
def settings():
    return Settings(app_env="test", database_url="sqlite://", dtb_pull_poll_interval_seconds=0)


def test_latest_partition_scoped_and_complete():
    sql = latest_partition_sql("prod.dw.fact", ["dt", "hour"])
    sqlglot.parse_one(sql, read="presto")
    for clause in (
        "t.catalog_name = 'prod'",
        "t.database_name = 'dw'",
        "t.table_name = 'fact'",
        "t.catalog_type = 'HIVE'",
        "t.status = '在用'",
        "t.is_deleted = 0",
        "COUNT(DISTINCT t.table_id) = 1",
        "COUNT_IF(",
        "dt=",
        "/hour=",
    ):
        assert clause in sql
    assert resolve_latest(["dt", "hour"], evidence()) == {"dt": "2026-12-15", "hour": "03"}


def evidence(name="dt=2026-12-15/hour=03"):
    return PollQueryResult(True, 1, ["partition_name"], [{"partition_name": name}])


@pytest.mark.parametrize(
    "fqn,columns",
    [
        ("dw.fact", ["dt"]),
        ("prod.dw.fact' OR 1=1", ["dt"]),
        ("prod.dw.fact", []),
        ("prod.dw.fact", ["dt", "DT"]),
        ("prod.dw.fact", ["dt.*"]),
    ],
)
def test_invalid_identifiers(fqn, columns):
    with pytest.raises(ValueError):
        latest_partition_sql(fqn, columns)


@pytest.mark.parametrize(
    "result",
    [
        evidence("dt=2026-12-15"),
        evidence("dt=1/dt=2"),
        evidence("dt=1/hour=' OR 1=1"),
        evidence("dt=__HIVE_DEFAULT_PARTITION__/hour=00"),
        evidence("dt=2026-02-31/hour=03"),
        evidence(None),
        evidence("hour=03/dt=1"),
        evidence("dt=1/hour=2/a=3"),
        replace(evidence(), rows=[]),
        replace(evidence(), rows=evidence().rows * 2),
        replace(evidence(), truncated=True),
        replace(evidence(), completed=False),
        replace(evidence(), total_count=2),
        replace(evidence(), pages_expected=2, pages_received=1),
        replace(evidence(), columns=[]),
    ],
)
def test_cannot_prove_partition(result):
    with pytest.raises(ValueError):
        resolve_latest(["dt", "hour"], result)


def test_real_personal_http(settings):
    requests = []
    responses = iter(
        [
            {"queryId": "q1"},
            {"status": "200", "data": {"progress": 0.1}},
            {"status": 200, "data": {"progress": 1, "columns": [{"name": "c"}], "data": [[42]]}},
            {"status": 403, "message": "sensitive"},
            {"queryKey": "q2"},
            {"status": 200, "data": {"progress": 1, "columns": ["c"], "data": [[42], None]}},
            {"queryKey": "q3"},
            {
                "status": 200,
                "data": {"progress": 1, "columns": ["c"], "data": [[42]], "totalCount": "?"},
            },
            {"queryKey": "q4"},
            {"status": 200, "data": {"errorMessage": "sensitive", "progress": 1}},
            *[
                entry
                for extra in [
                    {},
                    {"data": None},
                    {"data": [], "errorMessage": {"error": "sensitive"}},
                    {"columns": ["col_1"], "data": [[1, 2]]},
                ]
                for entry in (
                    {"queryKey": "q5"},
                    {"status": 200, "data": {"progress": 1, "columns": ["c"], **extra}},
                )
            ],
            None,
            {"queryKey": "q6"},
            {"status": 200, "data": {"progress": 1, "columns": ["c"], "data": []}},
        ]
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
            requests.append(
                (self.path, self.headers.get("X-Agent-Key"), json.loads(body) if body else None)
            )
            data = next(responses)
            if data is None:
                self.send_response(302)
                self.send_header("Location", "/forbidden")
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps({"data": data}).encode())

        do_POST = do_GET

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            settings.dtb_gateway_base_url = f"http://127.0.0.1:{server.server_port}"
            gateway = HttpDtbGatewayClient(settings)
            auth = Mock(side_effect=["personal1", "personal2", "personal3"])
            result = run_query(
                gateway, settings, "SELECT 42", "doris", 5, auth, time.monotonic() + 5
            )
            assert result.rows == [{"c": 42}]
            assert [call.args[0] for call in auth.call_args_list] == ["submit", "poll", "poll"]
            assert requests == [
                (
                    "/async-execute",
                    "personal1",
                    {"env": 2, "dataSource": "doris_ai", "sql": "SELECT 42", "defaultLimit": 5},
                ),
                ("/result/q1", "personal2", None),
                ("/result/q1", "personal3", None),
            ]
            for _ in range(9):
                with pytest.raises(DtbGatewayError) as error:
                    run_query(
                        gateway,
                        settings,
                        "SELECT 1",
                        "presto",
                        1,
                        lambda _: "personal",
                        time.monotonic() + 5,
                    )
                assert "sensitive" not in str(error.value)
            assert (
                run_query(
                    gateway,
                    settings,
                    "SELECT 1",
                    "presto",
                    1,
                    lambda _: "personal",
                    time.monotonic() + 5,
                ).rows
                == []
            )
            assert len(requests) == 21
        finally:
            server.shutdown()
            thread.join()


def test_failed_submit_is_never_repeated(settings):
    gateway = Mock()
    gateway.submit_personal_query.side_effect = TimeoutError("sensitive")
    with pytest.raises(DtbGatewayError) as error:
        run_query(
            gateway, settings, "SELECT 1", "presto", 1, lambda _: "personal", time.monotonic() + 5
        )
    assert error.value.code == "DTB_SUBMIT_OUTCOME_UNKNOWN"
    assert "sensitive" not in str(error.value)
    gateway.submit_personal_query.assert_called_once()
    gateway.poll_query_result.assert_not_called()


def test_expired_and_revoked(settings):
    gateway = Mock()
    gateway.submit_personal_query.return_value = SubmitQueryResult("q1")
    with pytest.raises(DtbGatewayError) as error:
        run_query(gateway, settings, "SELECT 1", "presto", 1, lambda _: "personal", 0)
    assert error.value.code == "DTB_QUERY_TIMEOUT"
    gateway.submit_personal_query.assert_not_called()
    with pytest.raises(PermissionError):
        run_query(
            gateway,
            settings,
            "SELECT 1",
            "presto",
            1,
            Mock(side_effect=["personal", PermissionError]),
            time.monotonic() + 5,
        )
    gateway.poll_query_result.assert_not_called()


def test_emr_partition_metadata_matches_doris_snapshot_scope():
    sql = latest_partition_sql("hive.dw.fact", ["dt", "hour"], catalog_by_type=True)
    sqlglot.parse_one(sql, read="presto")
    assert "t.catalog_type = 'HIVE'" in sql and "t.status = '在用'" in sql
    assert "t.catalog_name" not in sql and "is_deleted" not in sql
    assert "COUNT(DISTINCT p.partition_name) = COUNT(*)" in sql
    assert "COUNT(DISTINCT t.table_id) = 1" in sql
    assert "dt=" in sql and "/hour=" in sql
    with pytest.raises(ValueError):
        latest_partition_sql("other.dw.fact", ["dt"], catalog_by_type=True)


def test_presto_uses_emr_data_source(settings):
    assert settings.dtb_gateway_default_data_source == "presto-emr"
    gateway = Mock()
    gateway.submit_personal_query.return_value = SubmitQueryResult(query_key="sample")
    gateway.poll_query_result.return_value = evidence()
    run_query(
        gateway, settings, "SELECT 1", "presto", 1, lambda _: "personal", time.monotonic() + 5
    )
    assert gateway.submit_personal_query.call_args.kwargs["data_source"] == "presto-emr"
