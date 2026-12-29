"""Keep Web and CLI permissions tied to a revalidated publication through a physical rename."""

import test_pg_store as store
from test_build_incremental import execute
from test_chat_sessions import data
from test_join_proofs import PID, release
from test_mapping_ledger import METRICS, PATH
from test_mcp_metadata import SALES, URL, search_warehouse
from test_mcp_validation_parity import web_grant
from test_project_mcp import ACCOUNTS, call
from test_query_sample import KEY, setup
from warehouse_build_helpers import NET, REFUND, _next

from semantica_agent.modules.builds import indexes
from semantica_agent.modules.builds.events import drain
from semantica_agent.modules.warehouse.gateway import PollQueryResult

pytestmark = store.pytestmark
sandbox_pg = store.sandbox_pg
pg_warehouse = store.pg_warehouse
ZONE = "/api/v1/knowledge/proj_dw/zone-c"
LEDGER = ZONE + "/mapping-ledger"
OLD = "refund_ticket_cnt"
NEW = "refund_ticket_num"

CONTROL = "net_sales_amt"


def check_access(client, headers, view, calls, allowed, latest_batch):
    for column in (OLD, NEW):
        sql = f"SELECT SUM({column}) FROM {SALES} WHERE day_num BETWEEN '20261101' AND '20261130'"
        result = call(client, headers, "validate_sql", URL, sql=sql, dialect="Presto")
        assert not result["isError"], result
        checked = result["structuredContent"]
        assert checked["valid"] is (column == allowed)
        if allowed is None:
            assert checked["errors"] and "plan_summary" not in checked
    for column in (OLD, NEW, CONTROL):
        count = len(calls)
        result = call(
            client, headers, "sample_table_data", URL, table_fqn=SALES, columns=[column], limit=1
        )
        if column not in (allowed, CONTROL):
            assert result["isError"] and "SAMPLE_DENIED" in result["content"][0]["text"]
            assert len(calls) == count
            continue
        assert not result["isError"]
        sample = result["structuredContent"]
        assert sample["columns"] == [column] and sample["rows"] == [["1"]]
        assert sample["release_id"] == view.release_id
        assert sample["batch_id"] == latest_batch
        assert len(calls) == count + 2


def remap(client, head, batch):
    preview = data(
        client.post(
            LEDGER + "/preview",
            json=dict(
                batch_id=batch,
                commit_sha=head,
                action="remap",
                dataset="air.sales",
                field="refunded",
                column=NEW,
            ),
        )
    )
    assert set(preview["impact_refs"]) == METRICS
    draft = data(
        client.post(
            ZONE + "/drafts",
            json=dict(
                file_path=PATH,
                operation="update",
                base_commit=preview["base_commit"],
                yaml_content=preview["yaml_content"],
                mapping_batch_id=batch,
                mapping_commit_sha=head,
            ),
        )
    )
    assert draft["status"] == "pending_review" and draft["revision"] == 1
    return draft["proposal_id"]


def test_rename_requires_republication_and_rollback_keeps_old_column_blocked(
    pg_warehouse, monkeypatch
):
    client, gateway, factory, _ = pg_warehouse
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    poll_metadata = gateway.poll_query_result
    current, key, calls, _ = setup(pg_warehouse)
    poll_partition = gateway.poll_query_result

    def sample(**kw):
        if "metadata_partition" in calls[-1]:
            return poll_partition(**kw)
        name = next(c for c in (OLD, NEW, CONTROL) if c in calls[-1])
        return PollQueryResult(
            completed=True, progress=1, columns=[name], rows=[{name: "1"}], total_count=1
        )

    gateway.poll_query_result = sample
    data(client.put(KEY, json=dict(dev_key=key)))
    sa = data(
        client.post(
            ACCOUNTS,
            json=dict(
                project_id=PID, name_suffix="remap", scope="knowledge_and_query", expires_days=1
            ),
        )
    )
    cli = {"Authorization": "Bearer " + sa["client_secret"]}

    def verify(expected, allowed):
        view = current()
        assert view.release_id == expected
        evidence = view.manifest["evidence"]
        assert evidence[NET]["sql_eligible"]
        for ref in METRICS:
            assert evidence[ref]["sql_eligible"]
        web = web_grant(client, factory, view, question=REFUND)
        for credential in (cli, web):
            headers = search_warehouse(client, credential, REFUND)
            check_access(client, headers, view, calls, allowed, latest_batch)

    baseline = current()
    latest_batch = baseline.manifest["b_version"]
    verify(baseline.release_id, OLD)
    next(r for r in gateway.tables_rows if r["column_name"] == OLD)["column_name"] = NEW
    gateway.poll_query_result = poll_metadata
    latest_batch = _next(pg_warehouse)["b_version"]
    gateway.poll_query_result = sample
    release(pg_warehouse, "incremental")
    drift = current()
    assert drift.release_id != baseline.release_id
    verify(drift.release_id, None)

    head = drift.manifest["c_commit"]
    pid = remap(client, head, drift.manifest["b_version"])
    verify(drift.release_id, None)
    item = f"/api/v1/distillation/{PID}/items/{pid}"
    detail = data(client.get(item))
    approved = data(
        client.post(
            item + "/decide",
            json=dict(
                action="approve",
                expected_revision=1,
                expected_manifest_sha256=detail["manifest_sha256"],
                expected_evidence_sha256=detail["evidence_sha256"],
            ),
        )
    )
    assert approved["commit_status"] == "queued"
    assert data(client.get(LEDGER))["commit_sha"] == head
    verify(drift.release_id, None)

    payload = dict(proposal_id=pid, revision=1)
    commit = data(client.post(ZONE + "/commits", json=payload))
    assert commit["parent_commit_sha"] == head and commit["commit_sha"] != head
    replay = data(client.post(ZONE + "/commits", json=payload))
    assert replay["idempotent_replay"] and replay["commit_sha"] == commit["commit_sha"]
    assert replay["build_job_id"] == commit["build_job_id"]
    verify(drift.release_id, None)
    drain(client.app.state.engine, client.app.state.settings)
    execute(client, commit["build_job_id"])
    fixed = current()
    assert fixed.manifest["c_commit"] == commit["commit_sha"]
    assert fixed.manifest["b_version"] == drift.manifest["b_version"]
    verify(fixed.release_id, NEW)

    def switch(target, source):
        path = f"/api/v1/builds/{PID}/snapshots/{target.release_id}/rollback"
        data(client.post(path, json=dict(expected_release_id=source.release_id)))

    switch(baseline, fixed)
    verify(baseline.release_id, None)
    switch(fixed, baseline)
    verify(fixed.release_id, NEW)
