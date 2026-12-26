import hashlib
from decimal import Decimal
from io import BytesIO
from itertools import product
from zipfile import ZipFile

import pytest
from sqlalchemy import select
from test_chat_sessions import data
from test_query_execution import card as card
from test_query_execution import warehouse as warehouse
from test_query_worker import confirmed as confirmed

from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult


def complete(confirmed, rows, **kwargs):
    client, gateway, factory, run = confirmed
    gateway.submit_personal_query = lambda **_: SubmitQueryResult(query_key="1234")
    gateway.poll_query_result = lambda **_: PollQueryResult(
        completed=True,
        progress=1,
        columns=["name", "amount"],
        rows=rows,
        total_count=len(rows),
        **kwargs,
    )
    outcome = run()
    with factory() as db:
        row = db.scalars(select(Execution)).one()
        return outcome, row.query_exec_id


def url(key):
    return f"/api/v1/chat/queries/{key}/export"


def test_full_result_preserves_precision_and_blocks_formulas(card, confirmed):
    client, base, _, factory = card
    rows = [dict(name="=1+1", amount=Decimal("123456789012345.123456789")) for _ in range(25)]
    status, key = complete(confirmed, rows)
    assert status == "succeeded"
    execution = data(client.get(base + "/queries"))["executions"][0]
    assert execution["row_count"] == 25 and len(execution["result"]["preview"]) == 20
    assert execution["result"]["preview"][0]["amount"] == "123456789012345.123456789"
    assert client.get(url(key) + "?format=csv&project_id=other").status_code in (403, 404)
    for fmt in ["json", "csv", "xlsx"]:
        res = client.get(url(key), params=dict(format=fmt))
        assert res.status_code == 200, res.text[:100]
        assert res.headers["X-Query-Exec-Id"] == key
        assert res.headers["X-Content-SHA256"] == hashlib.sha256(res.content).hexdigest()
        if fmt == "json":
            assert len(res.json()) == 25 and res.json()[0] == execution["result"]["preview"][0]
        elif fmt == "csv":
            assert len(res.text.splitlines()) == 26 and "'=1+1" in res.text
            path = url(key) + "?format=csv"
            scope = {"X-Semantica-Project": "proj_dw"}
            assert client.get(path, headers=scope).content == res.content
            assert client.get(path + "&project_id=proj_dw").content == res.content
            assert client.get(path + "&project_id=other", headers=scope).status_code == 400
        else:
            xml = ZipFile(BytesIO(res.content)).read("xl/worksheets/sheet1.xml")
            assert b"<f>" not in xml and b"123456789012345.123456789" in xml
    data(client.delete(base.split("/messages/")[0]))
    assert client.get(url(key) + "?format=csv").status_code == 404


def test_truncated_result_is_never_downloadable(confirmed):
    status, key = complete(confirmed, [dict(name="a", amount=1)], truncated=True)
    assert status == "failed"
    assert confirmed[0].get(url(key) + "?format=csv").status_code == 409


def test_csv_reuses_only_verified_formula_safe_bytes(confirmed, monkeypatch):
    """#63, #64. The Web CSV must match a fresh export even with a stale on-disk CSV."""
    import csv
    from io import StringIO

    from semantica_agent.modules.query import result_export, result_store

    client, _, factory, _ = confirmed
    names = ("=1+1", " ＋1", "0012", "\ttext", "a,b", 'x"y', "a\nb", "中文")
    rows = [dict(name=name, amount=Decimal("1234567890.12300")) for name in names]
    status, key = complete(confirmed, rows)
    assert status == "succeeded"
    with factory() as db:
        manifest = db.get(Execution, key).result_manifest
    path = result_store.directory(client.app.state.settings, key, manifest["token"]) / "data.csv"
    expected = b"\xef\xbb\xbf" + path.read_bytes()
    safe_names = ("'=1+1", "' ＋1", "0012", "'\ttext", *names[4:])
    assert list(csv.reader(StringIO(expected.decode("utf-8-sig")))) == [
        ["name", "amount"],
        *[[name, "1234567890.12300"] for name in safe_names],
    ]
    decodes = []
    original = result_export._rows

    def observe(file, **options):
        decodes.append(1)
        yield from original(file, **options)

    monkeypatch.setattr(result_export, "_rows", observe)
    for scenario in ("current", "corrupt", "missing", "legacy"):
        if scenario == "missing":
            path.unlink()
        elif scenario != "current":
            path.write_bytes(b"name,amount\r\n=unsafe,0\r\n")
        if scenario == "legacy":
            # Older releases stored an unescaped CSV with a valid digest.
            old = {k: v for k, v in manifest.items() if k != "csv_format"}
            with factory.begin() as db:
                db.get(Execution, key).result_manifest = dict(
                    old, csv=hashlib.sha256(path.read_bytes()).hexdigest()
                )
        result = client.get(url(key) + "?format=csv")
        assert result.status_code == 200
        assert result.content == expected
        assert result.headers["X-Content-SHA256"] == hashlib.sha256(expected).hexdigest()
        assert int(result.headers["Content-Length"]) == len(expected)
        assert bool(decodes) == (scenario != "current")
        decodes.clear()


def test_exports_recheck_project_and_expiry_before_delivery(confirmed, monkeypatch):
    """#63. Revocation after rendering must still block all response bytes."""
    from semantica_agent.modules.iam.models import AuthAuditLog
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.query import result_export

    client, _, factory, _ = confirmed
    status, key = complete(confirmed, [dict(name="private-row", amount=7)])
    assert status == "succeeded"
    with factory() as db:
        row = db.get(Execution, key)
        pid, owner, expires = row.project_id, row.user_id, row.result_expires_at
    original = result_export._convert
    statuses = {"project": 403, "expiry": 410, "owner": 404}
    for fmt, change in product(("csv", "json", "xlsx"), statuses):

        def withdraw(*args, change=change, **kwargs):
            original(*args, **kwargs)
            with factory.begin() as db:
                if change == "project":
                    db.get(Project, pid).status = "archived"
                elif change == "owner":
                    db.get(Execution, key).user_id = "another-owner"
                else:
                    db.get(Execution, key).result_expires_at = _utc_now()

        monkeypatch.setattr(result_export, "_convert", withdraw)
        response = client.get(url(key), params=dict(format=fmt))
        assert response.status_code == statuses[change]
        assert "private-row" not in response.text and "X-Content-SHA256" not in response.headers
        with factory.begin() as db:
            assert not db.scalar(
                select(AuthAuditLog).where(
                    AuthAuditLog.target_id == key, AuthAuditLog.action == "query_export_" + fmt
                )
            )
            db.get(Project, pid).status = "active"
            db.get(Execution, key).user_id = owner
            db.get(Execution, key).result_expires_at = expires


def test_empty_result_expiry_corruption_and_owner(card, confirmed):
    from test_agent_runners_and_probes import _seed_user

    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.query import result_export, result_store

    client, base, _, factory = card
    state = client.app.state
    status, key = complete(confirmed, [])
    assert status == "succeeded"
    path = url(key) + "?format=csv"
    peer = _seed_user(state.settings, user_id="other_person", username="peer", role_id="admin")
    assert client.get(path, headers=peer).status_code == 404
    assert client.get(path).content.decode("utf-8-sig").splitlines() == ["name,amount"]
    with factory() as db:
        token = db.get(Execution, key).result_manifest["token"]
    folder = result_store.directory(state.settings, key, token)
    (folder / "data.parquet").write_bytes(b"truncated")
    assert client.get(path).status_code == 409
    failed = data(client.get(base + "/queries"))["executions"][0]
    assert failed["status"] == "failed" and failed["result"] is None
    with factory.begin() as db:
        db.get(Execution, key).result_expires_at = _utc_now()
    assert client.get(path).status_code == 410
    assert data(client.get(base + "/queries"))["executions"][0]["result"] is None
    result_export.expire(state.engine, state.settings)
    assert not folder.exists()
    assert client.get(path).status_code == 410


def test_interrupted_attachment_resumes_without_resubmitting(confirmed):
    from semantica_agent.modules.iam.models import AuthAuditLog
    from semantica_agent.modules.warehouse.gateway import DtbGatewayError

    client, gateway, factory, run = confirmed
    calls = []

    def submit(**kw):
        calls.append("submit")
        return SubmitQueryResult(query_key="saved")

    def download(**kw):
        with factory() as db:
            assert db.scalar(select(AuthAuditLog).where(AuthAuditLog.action == "query_download"))
        calls.append("download")
        assert kw["query_key"] == "saved"
        if calls.count("download") == 1:
            raise DtbGatewayError(
                category="incomplete_download",
                code="DTB_INCOMPLETE_DOWNLOAD",
                message="interrupted",
            )
        kw["sink"].write(b"name,amount\nx,1.20\ny,3.40\n")
        kw["sink"].seek(0)

    gateway.submit_personal_query = submit
    gateway.poll_query_result = lambda **_: PollQueryResult(
        True,
        1,
        ["name", "amount"],
        [dict(name="x", amount=Decimal("1.20"))],
        2,
        column_types=["STRING", "DECIMAL(10,2)"],
    )
    gateway.stream_personal_csv = download
    assert run() == "failed"
    assert run() == "succeeded"
    assert calls == ["submit", "download", "download"]
    with factory() as db:
        row = db.scalars(select(Execution)).one()
        assert row.row_count == 2
        assert client.get(url(row.query_exec_id) + "?format=json").json()[1]["amount"] == "3.40"


def test_stream_rejects_truncation_and_preview_drift(tmp_path):
    from types import SimpleNamespace

    import pytest

    from semantica_agent.modules.query.result_stream import publish_spool

    poll = PollQueryResult(True, 1, ["code"], [dict(code="0001")], 2)
    for body in (b"code\n0001\n", b"code\n1\n2\n", b"code\n0001\n2,3\n", b"code\n0001\n2\n3\n"):
        with pytest.raises(ValueError):
            publish_spool(
                SimpleNamespace(query_result_root=tmp_path), "a" * 32, poll, BytesIO(body)
            )
        assert not list(tmp_path.iterdir())


def test_removal_retries_after_filesystem_recovers(card, confirmed, monkeypatch):
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.query import result_export, result_store
    from semantica_agent.modules.query.execution import ResultCleanup

    client, base, _, factory = card
    status, key = complete(
        confirmed, [dict(name="x", amount=Decimal("1.2")), dict(name="y", amount=Decimal("1.23"))]
    )
    assert status == "succeeded"
    preview = data(client.get(base + "/queries"))["executions"][0]["result"]["preview"]
    assert client.get(url(key) + "?format=json").json() == preview
    with factory() as db:
        token = db.get(Execution, key).result_manifest["token"]
    state = client.app.state
    folder = result_store.directory(state.settings, key, token)

    def unavailable(*args, **kwargs):
        raise PermissionError

    with monkeypatch.context() as patch:
        patch.setattr(result_store, "remove", unavailable)
        data(client.delete(base.split("/messages/")[0]))
    assert folder.exists() and client.get(url(key) + "?format=json").status_code == 404
    with factory.begin() as db:
        db.get(ResultCleanup, token).due = _utc_now()
    result_export.expire(state.engine, state.settings)
    assert not folder.exists()
    with factory() as db:
        assert not db.get(ResultCleanup, token)


def test_empty_gateway_error_is_not_a_column(tmp_path):
    from types import SimpleNamespace

    import pytest

    from semantica_agent.modules.query.result_stream import publish_spool

    with pytest.raises(ValueError):
        publish_spool(
            SimpleNamespace(query_result_root=tmp_path),
            "a" * 32,
            PollQueryResult(True, 1, total_count=0),
            BytesIO(b'{"code":"ERROR"}'),
        )


@pytest.mark.parametrize("count", [0, 20, 21])
def test_all_exports_preserve_schema_duplicates_and_the_preview_prefix(card, confirmed, count):
    """#63. Empty results retain their header, only the preview may truncate rows."""
    import csv
    import xml.etree.ElementTree as ET
    from io import StringIO

    import pyarrow.parquet as pq

    from semantica_agent.modules.query import result_store

    client, base, _, factory = card
    columns = ["name", "amount"]
    rows = [dict(amount=str(i % 2), name="票价") for i in range(count)]
    status, key = complete(confirmed, rows)
    assert status == "succeeded"
    (execution,) = data(client.get(base + "/queries"))["executions"]
    assert execution["row_count"] == count and execution["result"]["columns"] == columns
    assert execution["result"]["preview"] == rows[:20]
    path = url(key)
    assert client.get(path + "?format=json").json() == rows
    expected = [columns, *[[row[c] for c in columns] for row in rows]]
    csv_text = client.get(path + "?format=csv").content.decode("utf-8-sig")
    assert list(csv.reader(StringIO(csv_text))) == expected
    with ZipFile(BytesIO(client.get(path + "?format=xlsx").content)) as book:
        sheet = ET.fromstring(book.read("xl/worksheets/sheet1.xml"))
    assert [
        [cell.text for cell in row.findall(".//{*}t")] for row in sheet.findall(".//{*}row")
    ] == expected
    with factory() as db:
        manifest = db.get(Execution, key).result_manifest
    with result_store.verified_file(client.app.state.settings, key, manifest, "parquet") as stream:
        table = pq.read_table(stream)
        assert table.column_names == columns and table.to_pylist() == rows


@pytest.mark.parametrize("physical,count", list(product((False, True), (0, 1, 2047, 2048, 2049))))
def test_json_export_preserves_exact_cell_text_and_order_across_batches(tmp_path, physical, count):
    import json
    from types import SimpleNamespace

    from semantica_agent.modules.query import result_export, result_store

    settings = SimpleNamespace(query_result_root=tmp_path)
    key = "a" * 32
    names = ["金额", '站"点\\', "bool", "序号"]
    rows = [
        {
            names[3]: i,
            names[2]: bool(i % 2),
            names[1]: None if i % 3 == 1 else '北京🚄", 空\\格\n},{\t',
            names[0]: Decimal("-0.00000001"),
        }
        for i in range(count)
    ]
    manifest = result_store.publish(settings, key, names, rows)
    output = BytesIO()
    result_export._convert(output, "json", settings, key, manifest, physical)
    records = [{k: None if r[k] is None else str(r[k]) for k in names} for r in rows]
    body = "[" + ",".join(json.dumps(r, ensure_ascii=False) for r in records) + "]"
    if physical:
        body = '{"notice":"仅核对物理数据，未核验业务口径","rows":' + body + "}"
    assert output.getvalue() == body.encode()
