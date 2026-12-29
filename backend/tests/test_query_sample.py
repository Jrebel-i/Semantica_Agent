"""Sample only after real authorization and publication, with a deterministic Gov double."""

import secrets
from dataclasses import replace
from itertools import product

import pytest
from sqlalchemy import select
from test_build_sources import prepare_warehouse
from test_join_proofs import release
from test_mcp_metadata import SALES, URL, cli, search_warehouse
from test_project_mcp import ACCOUNTS, call
from test_zone_b_publication import BASE, CONFIG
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


def test_sample_uses_latest_batch_columns_and_partitions_without_rebuilding(warehouse):
    from test_query_business_target import deliver_latest

    client, gateway, _, _ = warehouse
    warehouse_poll = gateway.poll_query_result
    current, key, calls, body = setup(warehouse)
    sample_poll = gateway.poll_query_result

    def deliver():
        gateway.poll_query_result = warehouse_poll
        try:
            return deliver_latest(warehouse)
        finally:
            gateway.poll_query_result = sample_poll

    release_id = current().release_id
    assert client.put(KEY, json=dict(dev_key=key)).is_success
    url = DETAIL + "/sample"
    for row in gateway.tables_rows:
        if row["column_name"] == "day_num" and row["table_name"] == SALES.split(".")[-1]:
            row["seq_no"] = 99
    batch = deliver()
    assert client.post(url, json=body).json()["code"] == "SAMPLE_VERSION_CHANGED"
    assert not calls
    body["batch_id"] = batch
    result = client.post(url, json=body).json()["data"]
    assert result["batch_id"] == batch and result["release_id"] == release_id
    assert result["partitions"] == {} and len(calls) == 1 and "WHERE" not in calls[0]
    gateway.tables_rows = [r for r in gateway.tables_rows if r["column_name"] != "net_sales_amt"]
    body["batch_id"] = deliver()
    assert client.post(url, json=body).status_code == 403
    assert len(calls) == 1


def _query_headers(client):
    issued = client.post(
        ACCOUNTS,
        json=dict(
            project_id="proj_dw", name_suffix="sample", scope="knowledge_and_query", expires_days=30
        ),
    )
    assert issued.is_success, issued.text
    return search_warehouse(
        client,
        {
            "Authorization": "Bearer " + issued.json()["data"]["client_secret"],
            "Accept": "application/json, text/event-stream",
        },
    )


def test_cli_personal_sample_needs_query_scope_and_disappears_after_unbinding(warehouse):
    client = warehouse[0]
    _, key, calls, body = setup(warehouse)
    assert client.put(KEY, json=dict(dev_key=key)).is_success
    args = dict(table_fqn=SALES, columns=body["columns"], limit=20)
    assert cli(client)("sample_table_data", **args)["isError"]
    assert not calls
    headers = _query_headers(client)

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
    for stage, rebind in product(("partition", "sample"), (False, True)):
        calls.clear()
        assert client.put(KEY, json=dict(dev_key=key)).is_success

        def revoke(stage=stage, rebind=rebind, **kwargs):
            result = original(**kwargs)
            if len(calls) == (1 if stage == "partition" else 2):
                assert client.delete(KEY).is_success
                if rebind:
                    # #52. Recreating a credential with the same value starts a new binding.
                    assert client.put(KEY, json=dict(dev_key=key)).is_success
            return result

        gateway.poll_query_result = revoke
        response = client.post(DETAIL + "/sample", json=body)
        assert response.status_code == (403 if rebind else 412)
        assert "sample-only-value" not in response.text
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
    from warehouse_build_helpers import _next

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


@pytest.mark.parametrize("catalog", ("doris_ai", "presto-emr"))
def test_sampling_keeps_catalog_and_single_page_rules_for_web_and_mcp(
    warehouse, monkeypatch, catalog
):
    """#52, #70. A malformed partition page must stop the subsequent data request."""
    client, gateway, _, _ = warehouse
    monkeypatch.setattr(client.app.state.settings, "dtb_gateway_default_data_source", catalog)
    assert client.put(BASE + "/config", json=dict(CONFIG, confirm_scope_change=True)).is_success
    _, key, calls, body = setup(warehouse)
    tables, tasks = gateway.submit_calls
    assert tables["data_source"] == tasks["data_source"] == catalog
    if catalog == "doris_ai":
        for submitted in (tables, tasks):
            sql = submitted["sql"]
            assert "t.catalog_type = 'HIVE'" in sql and "t.status = '在用'" in sql
            assert "dtb_row_no" in sql and "dtb_row_count" in sql
        assert "tv.task_id IN (SELECT t.output_task_id" in tasks["sql"]
    else:
        assert "t.catalog_name" in tables["sql"] and "p.catalog_name IN" in tasks["sql"]
    assert client.put(KEY, json=dict(dev_key=key)).is_success
    headers = _query_headers(client)
    submit = gateway.submit_personal_query
    poll = gateway.poll_query_result
    sources = []

    def record(**kwargs):
        sources.append(kwargs["data_source"])
        return submit(**kwargs)

    def request(mcp):
        if mcp:
            result = call(
                client, headers, "sample_table_data", URL, table_fqn=SALES, columns=body["columns"]
            )
            return not result["isError"], str(result)
        response = client.post(DETAIL + "/sample", json=body)
        return response.is_success, response.text

    gateway.submit_personal_query = record
    for mcp in (False, True):
        calls.clear()
        sources.clear()
        ok, text = request(mcp)
        assert ok and "sample-only-value" in text, text
        assert sources == ["presto-emr", "doris_ai"]
        metadata = calls[0]
        assert "t.catalog_type = 'HIVE'" in metadata and "t.status = '在用'" in metadata
        assert ("t.catalog_name" in metadata) == (catalog != "doris_ai")
        assert ("t.is_deleted" in metadata) == (catalog != "doris_ai")

    for mcp, stage, patch in product(
        (False, True),
        (1, 2),
        (dict(total_count=True), dict(total_count=None, pages_expected=2, pages_received=[1])),
    ):
        calls.clear()

        def partial(stage=stage, patch=patch, **kwargs):
            result = poll(**kwargs)
            return replace(result, **patch) if len(calls) == stage else result

        gateway.poll_query_result = partial
        ok, text = request(mcp)
        assert not ok and "sample-only-value" not in text
        assert len(calls) == stage


def test_knowledge_only_sample_denied_before_release(warehouse):
    client, gateway, _, _ = warehouse
    calls = []
    gateway.submit_personal_query = lambda **kwargs: calls.append(kwargs)
    created = client.post(
        "/api/v1/projects",
        json=dict(id="proj_books", name="Books", type="knowledge_only", initial_members=[]),
    )
    assert created.is_success, created.text
    for table, limit, columns in product(
        (SALES, "hive.air_dw.missing"), (1, 5, 20), (None, ["net_sales_amt"])
    ):
        endpoint = DETAIL.replace("proj_dw", "proj_books").replace(SALES, table) + "/sample"
        response = client.post(endpoint, json=dict(batch_id="none", limit=limit, columns=columns))
        assert response.status_code == 422
        assert response.json()["code"] == "PROJECT_NO_WAREHOUSE_ZONE"
    assert not calls


def test_typed_partition_literals():
    from semantica_agent.modules.query.sample import _literal

    for kind, width in (
        ("tinyint", 8),
        ("SmallInt", 16),
        ("INT", 32),
        ("INTEGER", 32),
        ("bigint", 64),
    ):
        bound = 2 ** (width - 1)
        for value in (0, 1, bound - 1):
            assert _literal(kind, str(value)) == str(value)
            with pytest.raises(ValueError):
                _literal(kind, "0" + str(value))
        for value in (-1, bound, bound + 1):
            with pytest.raises(ValueError):
                _literal(kind, str(value))
    for kind, value in product(("CHAR", "VARCHAR", "varchar(8)", "string"), ("01", "20261201")):
        assert _literal(kind, value) == f"'{value}'"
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
