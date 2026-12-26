"""Only complete, internally consistent DTB responses may become result files."""

from dataclasses import replace
from decimal import Decimal

import pytest

from semantica_agent.modules.query.result_input import needs_attachment, verified_rows
from semantica_agent.modules.warehouse.gateway import PollQueryResult

AMOUNT = Decimal("12345678901234567890.012300")


def test_complete_inline_and_empty_results_keep_columns_nulls_and_precision():
    columns = ["code", "amount", "active", "count"]
    rows = [
        dict(code="0007", amount=AMOUNT, active=False, count=0),
        dict(code="", amount=None, active=True, count=2**60),
    ]
    poll = PollQueryResult(
        True, 1, columns, rows, total_count=2, pages_received=[1, 2], pages_expected=2
    )
    assert not needs_attachment(poll)
    assert verified_rows(poll, None) == (columns, rows)
    empty = PollQueryResult(True, 1, columns, [], total_count=0)
    assert verified_rows(empty, None) == (columns, [])
    for patch in [
        dict(total_count=3),
        dict(total_count=None),
        dict(columns=[], rows=[]),
        dict(inline_rows_valid=False, rows=[]),
    ]:
        incomplete = replace(poll, **patch)
        assert needs_attachment(incomplete)
        with pytest.raises(ValueError):
            verified_rows(incomplete, None)


def test_truncation_and_malformed_evidence_cannot_pass_as_complete_inline_results():
    poll = PollQueryResult(True, 1, ["x"], [{"x": 1}], 1)
    for patch in (
        dict(completed=False),
        dict(progress=0.8),
        dict(progress=float("nan")),
        dict(progress=True),
        dict(truncated=True),
        dict(inline_rows_valid="true"),
        dict(rows=[{"x": Decimal("1e10000000")}]),
        dict(total_count=True),
        dict(total_count=0),
        dict(pages_received=2),
        dict(pages_expected=3, pages_received=[1, 1, 3]),
        dict(pages_expected=1, pages_received=[True]),
        dict(pages_expected=3, pages_received=2),
        dict(columns=["x", "X"]),
        dict(columns=[""]),
        dict(columns=[" x "]),
        dict(rows=[{"x": 1, "extra": 0}]),
        dict(rows=[{}]),
        dict(rows=[{"x": {}}]),
        dict(rows=[{"x": float("nan")}]),
        dict(rows=[{"x": Decimal("Infinity")}]),
        dict(total_count=2, rows=[{"x": True}, {"x": 1}]),
    ):
        with pytest.raises(ValueError):
            verified_rows(replace(poll, **patch), None)


def artifact(body, columns, rows, **metadata):
    from hashlib import sha256

    from semantica_agent.modules.warehouse.gateway import DownloadedArtifact

    return DownloadedArtifact(
        body,
        sha256(body).hexdigest(),
        'attachment; filename="data.csv"',
        "text/csv; charset=utf-8",
        rows,
        columns,
        **metadata,
    )


def test_csv_rechecks_original_bytes_column_order_and_every_reported_count():
    columns = ["code", "amount"]
    rows = [dict(code="0007", amount=str(AMOUNT)), dict(code="0008", amount="0.000001")]
    body = f"\ufeffcode,amount\r\n0007,{AMOUNT}\r\n0008,0.000001\r\n".encode()
    file = artifact(body, columns, rows)
    poll = PollQueryResult(True, 1, columns, rows[:1], total_count=2)
    assert needs_attachment(poll)
    assert verified_rows(poll, file) == (columns, rows)
    for bad in [
        replace(file, sha256="0" * 64),
        replace(file, content_type="application/json"),
        replace(file, content_disposition=""),
        replace(file, rows=rows[::-1]),
        replace(file, total_count=1),
        replace(file, pages_expected=2, pages_received=1),
        replace(file, truncated=True),
        replace(file, columns=columns[::-1]),
        artifact(body[:-10], columns, rows),
        artifact(body + b"\n", columns, rows),
        artifact(body + b"\xff", columns, rows),
        artifact(body.replace(b"0008", b'"0008'), columns, rows),
    ]:
        with pytest.raises(ValueError):
            verified_rows(poll, bad)
    for bad in [
        replace(poll, total_count=None),
        replace(poll, columns=columns[::-1]),
        replace(poll, rows=[dict(code="7", amount=str(AMOUNT))]),
    ]:
        with pytest.raises(ValueError):
            verified_rows(bad, file)


def test_personal_http_uses_exact_numbers_and_declared_types_without_following_redirects():
    import secrets
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from types import SimpleNamespace

    from semantica_agent.modules.warehouse.gateway import DtbGatewayError, HttpDtbGatewayClient

    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            paths.append(self.path)
            if self.path.startswith(("/download/ok", "/download/no_length")):
                body = b"name\n0007\n"
                self.send_response(200)
                self.send_header("Content-Type", "text/csv")
                self.send_header("Content-Disposition", "attachment; filename=result.csv")
                if "no_length" not in self.path:
                    self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            if self.path.startswith("/download"):
                self.send_response(302)
                self.send_header("Location", "/redirect")
                self.end_headers()
                return
            body = (
                b'{"data":{"status":200,"data":{"progress":1,"totalCount":1,'
                b'"columns":[{"name":"amount","type":"DECIMAL(26,6)"}],'
                b'"data":[[12345678901234567890.012300]]}}}'
            )
            if self.path.endswith("/bad"):
                body = body.replace(b'"columns":', b'"columns":1,"extra":')
            self.send_response(200)
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        gateway = HttpDtbGatewayClient(
            SimpleNamespace(dtb_gateway_base_url=f"http://127.0.0.1:{server.server_port}")
        )
        params = dict(agent_key=secrets.token_urlsafe(24), query_key="q")
        assert type(gateway.poll_query_result(**params).rows[0]["amount"]) is float
        gateway.personal_results = True
        poll = gateway.with_timeout(3).poll_query_result(**params)
        assert str(poll.rows[0]["amount"]) == str(AMOUNT)
        assert poll.column_types == ["DECIMAL(26,6)"]
        with pytest.raises(DtbGatewayError):
            gateway.download_query_artifact(**params, fmt="csv")
        from io import BytesIO

        sink = BytesIO()
        with pytest.raises(DtbGatewayError):
            gateway.stream_personal_csv(**params, sink=sink, check_time=lambda: None)
        with pytest.raises(DtbGatewayError) as exc:
            gateway.stream_personal_csv(
                agent_key=params["agent_key"],
                query_key="no_length",
                sink=sink,
                check_time=lambda: None,
            )
        assert exc.value.category == "incomplete_download"
        assert "/redirect" not in paths
        gateway.stream_personal_csv(
            agent_key=params["agent_key"], query_key="ok", sink=sink, check_time=lambda: None
        )
        assert sink.read() == b"name\n0007\n"
        with pytest.raises(DtbGatewayError):
            gateway.poll_query_result(agent_key=params["agent_key"], query_key="bad")
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def test_declared_columns_are_verified_even_when_no_rows_exist():
    columns = ["amount", "id", "visible", "code", "when"]
    kinds = ["DECIMAL(26,6)", "BIGINT", "BOOLEAN", "VARCHAR(4)", "DATE"]
    row = dict(amount=str(AMOUNT), id=str(2**60), visible="false", code="0007", when="2026-12-01")
    file = artifact(
        (",".join(columns) + "\n" + ",".join(row.values()) + "\n").encode(), columns, [row]
    )
    poll = PollQueryResult(True, 1, columns, [], 1, column_types=kinds)
    typed = dict(row, amount=AMOUNT, id=2**60, visible=False)
    assert verified_rows(poll, file) == (columns, [typed])
    assert verified_rows(replace(poll, rows=[typed]), None) == (columns, [typed])
    empty = replace(poll, total_count=0)
    for types in [kinds[:-1], ["DECIMAL(2,3)", *kinds[1:]], ["UNKNOWN_TYPE"] * 5]:
        with pytest.raises(ValueError):
            verified_rows(replace(empty, column_types=types), None)
    for patch in (
        dict(amount="0.1234567"),
        dict(amount="1e+50"),
        dict(amount="NaN"),
        dict(amount=""),
        dict(id=2**63),
        dict(id=1.0),
        dict(visible="maybe"),
        dict(code="12345"),
        {"when": "2026-11-31"},
    ):
        with pytest.raises(ValueError):
            verified_rows(replace(poll, rows=[{**typed, **patch}]), None)


@pytest.mark.parametrize("count", [1, 2048, 2049])
def test_repeated_csv_fields_are_converted_under_each_column_declaration(tmp_path, count):
    from io import BytesIO
    from types import SimpleNamespace

    import pyarrow.parquet as pq

    from semantica_agent.modules.query import result_store
    from semantica_agent.modules.query.result_stream import publish_spool

    settings = SimpleNamespace(query_result_root=tmp_path)
    key = "f" * 32
    columns = ["code", "count", "enabled", "amount"]
    kinds = ["STRING", "INT", "BOOLEAN", "DECIMAL(4,2)"]
    poll = PollQueryResult(True, 1, columns, total_count=count, column_types=kinds)
    start = b"code,count,enabled,amount\n" + b"1,1,1,1\n" * (count - 1)
    for invalid in (b"1,1,2,1", b"1,1,1,1.001", b"1,1,1", b"1,1,1,1,1"):
        with pytest.raises(ValueError):
            publish_spool(settings, key, poll, BytesIO(start + invalid))
        assert not list(tmp_path.iterdir())
    saved = publish_spool(settings, key, poll, BytesIO(start + b"0,0,0,0"))
    with result_store.verified_file(settings, key, saved, "parquet") as stream:
        rows = pq.read_table(stream).to_pylist()
    assert rows == [
        dict(code=str(i), count=i, enabled=bool(i), amount=Decimal(i))
        for i in [1] * (count - 1) + [0]
    ]
    assert saved["types"] == ["string", "int64", "bool", "decimal128(4, 2)"]
    assert saved["preview"] == [result_store.as_text(row) for row in rows[:20]]
