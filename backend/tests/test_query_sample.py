"""Sample only after real authorization and publication, with a deterministic Gov double."""

import secrets

from sqlalchemy import select
from test_build_sources import prepare_warehouse
from test_join_proofs import release
from test_mcp_metadata import SALES, URL, cli
from test_project_mcp import ACCOUNTS, call, initialize
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult

KEY = "/api/v1/me/credentials/dtb-dev-key"
DETAIL = f"/api/v1/knowledge/proj_dw/zone-b/tables/{SALES}"


def setup(warehouse):
    client, gateway, factory, _ = warehouse
    batch = prepare_warehouse(warehouse)["batch_id"]
    current = release(warehouse)
    key = secrets.token_urlsafe(24)
    calls = []

    def submit(*, agent_key, sql, **params):
        assert agent_key == key
        with factory() as db:
            assert db.scalar(select(AuthAuditLog).where(AuthAuditLog.action == "sample_submit"))
        calls.append(sql)
        return SubmitQueryResult(query_key=str(len(calls)))

    def poll(*, agent_key, query_key):
        assert agent_key == key
        row = (
            {"partition_name": "day_num=20261201"}
            if "metadata_partition" in calls[int(query_key) - 1]
            else {"net_sales_amt": "sample-only-value"}
        )
        return PollQueryResult(
            completed=True, progress=1, columns=list(row), rows=[row], total_count=1
        )

    gateway.submit_personal_query = submit
    gateway.poll_query_result = poll
    return current, key, calls, dict(batch_id=batch, columns=["net_sales_amt"])


def test_sample_is_explicit_bounded_and_not_in_shared_evidence(warehouse):
    client, gateway, factory, _ = warehouse
    current, key, calls, body = setup(warehouse)
    url = DETAIL + "/sample"
    assert client.post(url, json=body).status_code == 412
    assert client.put(KEY, json=dict(dev_key=key)).is_success
    for changes in [
        dict(columns=["secret"]),
        dict(limit=21),
        dict(columns=["a"] * 16),
        dict(batch_id="stale"),
    ]:
        assert not client.post(url, json=body | changes).is_success
    assert not calls
    response = client.post(url, json=body)
    assert response.is_success, response.text
    assert response.headers["cache-control"] == "no-store"
    result = response.json()["data"]
    assert result["rows"] == [["sample-only-value"]] and result["partitions"] == {
        "day_num": "20261201"
    }
    assert result["sampled_at"] and result["release_id"] == current().release_id
    assert len(calls) == 2 and "LIMIT 5" in calls[-1] and "20261201" in calls[-1]
    assert "sample-only-value" not in str(current().manifest) + client.get(DETAIL).text
    with factory() as db:
        logs = db.scalars(select(AuthAuditLog).where(AuthAuditLog.action.like("sample_%"))).all()
        assert any(r.outcome == "success" for r in logs)
        assert all(
            key not in str(vars(r)) and "sample-only-value" not in str(vars(r)) for r in logs
        )
    gateway.poll_query_result = lambda **kw: PollQueryResult(completed=True, progress=1, rows=[])
    assert not client.post(url, json=body).is_success
    assert len(calls) == 3


def test_cli_personal_sample_needs_query_scope_and_disappears_after_unbinding(warehouse):
    client = warehouse[0]
    _, key, calls, body = setup(warehouse)
    assert client.put(KEY, json=dict(dev_key=key)).is_success
    args = dict(table_fqn=SALES, columns=body["columns"], limit=20)
    assert cli(client)("sample_table_data", **args)["isError"]
    assert not calls
    issued = client.post(
        ACCOUNTS,
        json=dict(
            project_id="proj_dw", name_suffix="sample", scope="knowledge_and_query", expires_days=30
        ),
    )
    assert issued.is_success, issued.text
    headers = initialize(
        client,
        {
            "Authorization": "Bearer " + issued.json()["data"]["client_secret"],
            "Accept": "application/json, text/event-stream",
        },
        URL,
    )

    def sample():
        return call(client, headers, "sample_table_data", url=URL, **args)

    data = sample()
    assert not data["isError"], data
    assert "LIMIT 20" in calls[-1]
    assert client.delete(KEY).is_success
    assert sample()["isError"] and len(calls) == 2
    assert client.put(KEY, json=dict(dev_key=key)).is_success
    gateway = warehouse[1]
    poll = gateway.poll_query_result

    def close(**kwargs):
        result = poll(**kwargs)
        assert client.delete(URL, headers=headers).status_code == 204
        return result

    gateway.poll_query_result = close
    assert sample()["isError"] and len(calls) == 3


def test_sample_rechecks_personal_key_before_read_and_disclosure(warehouse):
    client, gateway, _, _ = warehouse
    _, key, calls, body = setup(warehouse)
    original = gateway.poll_query_result
    for stage in ("partition", "sample"):
        calls.clear()
        assert client.put(KEY, json=dict(dev_key=key)).is_success

        def revoke(stage=stage, **kwargs):
            result = original(**kwargs)
            if len(calls) == (1 if stage == "partition" else 2):
                assert client.delete(KEY).is_success
            return result

        gateway.poll_query_result = revoke
        response = client.post(DETAIL + "/sample", json=body)
        assert response.status_code == 412 and "sample-only-value" not in response.text
        assert len(calls) == (1 if stage == "partition" else 2)


def test_lineage_only_has_no_sample_and_gateway_cannot_add_fields(warehouse):
    client, gateway, _, _ = warehouse
    _, key, calls, body = setup(warehouse)
    assert client.put(KEY, json=dict(dev_key=key)).is_success
    forbidden = DETAIL.replace(SALES, "hive.air_dw.tmp_staging")
    assert client.post(forbidden + "/sample", json=body).status_code == 403
    assert not calls
    original = gateway.poll_query_result

    def extra(**kwargs):
        result = original(**kwargs)
        if len(calls) == 2:
            result.rows[0]["unapproved"] = "private_sample"
        return result

    gateway.poll_query_result = extra
    result = client.post(DETAIL + "/sample", json=body)
    assert result.status_code == 422 and "private_sample" not in result.text


def test_existing_lineage_only_table_is_rejected_before_submission(warehouse):
    from test_build_diff import _next

    client, gateway, _, _ = warehouse
    gateway.tables_rows = [
        dict(gateway.tables_rows[0], table_name="tmp_staging", column_name="amount")
    ]
    batch = _next(warehouse)["b_version"]
    release(warehouse)
    assert client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))).is_success
    table = DETAIL.replace(SALES, "hive.air_dw.tmp_staging")
    assert client.get(table).json()["data"]["query_policy"] == "lineage_only"
    assert client.post(table + "/sample", json=dict(batch_id=batch)).status_code == 403


def test_incomplete_sample_cannot_be_disclosed(warehouse):
    from dataclasses import replace

    client, gateway, _, _ = warehouse
    _, key, calls, body = setup(warehouse)
    assert client.put(KEY, json=dict(dev_key=key)).is_success
    poll = gateway.poll_query_result

    def partial(**kwargs):
        result = poll(**kwargs)
        if len(calls) == 2:
            return replace(result, total_count=None, pages_expected=2, pages_received=[1])
        return result

    gateway.poll_query_result = partial
    response = client.post(DETAIL + "/sample", json=body)
    assert not response.is_success and "sample-only-value" not in response.text


def test_knowledge_only_sample_denied_before_release(warehouse):
    client, gateway, _, _ = warehouse
    calls = []
    gateway.submit_personal_query = lambda **kwargs: calls.append(kwargs)
    created = client.post(
        "/api/v1/projects",
        json=dict(id="proj_books", name="Books", type="knowledge_only", initial_members=[]),
    )
    assert created.is_success, created.text
    response = client.post(
        DETAIL.replace("proj_dw", "proj_books") + "/sample", json=dict(batch_id="none")
    )
    assert response.status_code == 422 and response.json()["code"] == "PROJECT_NO_WAREHOUSE_ZONE"
    assert not calls


def test_typed_partition_literals():
    import pytest

    from semantica_agent.modules.query.sample import _literal

    assert _literal("bigint", "20261201") == "20261201"
    assert _literal("DATE", "2026-12-01") == "DATE '2026-12-01'"
    assert _literal("varchar(8)", "20261201") == "'20261201'"
    for typ, value in [
        ("INT", "01"),
        ("INT", "2026-12-01"),
        ("DATE", "20261201"),
        ("DATE", "2026-02-30"),
        ("tinyint", "200"),
        ("unknown", "1"),
    ]:
        with pytest.raises(ValueError):
            _literal(typ, value)
