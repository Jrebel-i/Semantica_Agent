import hashlib
from decimal import Decimal
from io import BytesIO
from zipfile import ZipFile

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
        else:
            xml = ZipFile(BytesIO(res.content)).read("xl/worksheets/sheet1.xml")
            assert b"<f>" not in xml and b"123456789012345.123456789" in xml
    data(client.delete(base.split("/messages/")[0]))
    assert client.get(url(key) + "?format=csv").status_code == 404


def test_truncated_result_is_never_downloadable(confirmed):
    status, key = complete(confirmed, [dict(name="a", amount=1)], truncated=True)
    assert status == "failed"
    assert confirmed[0].get(url(key) + "?format=csv").status_code == 409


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
