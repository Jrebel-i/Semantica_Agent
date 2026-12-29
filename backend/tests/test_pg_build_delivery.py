"""Exercise full B deliveries, card reuse and pinned MCP reads in a private PG cluster."""

from test_grain_declarations import sandbox_pg as sandbox_pg
from test_pg_store import pg_warehouse as pg_warehouse
from test_postgres_projects import pytestmark as pytestmark


def test_repeated_delivery_and_mcp_sessions_follow_verified_pg_release(pg_warehouse, monkeypatch):
    from test_build_incremental import execute, submit
    from test_build_sources import prepare_warehouse
    from test_mcp_metadata import URL, search_warehouse
    from test_project_mcp import account, call
    from warehouse_build_helpers import REFUND, SALES, _next

    from semantica_agent.modules.builds import indexes, worker
    from semantica_agent.modules.builds.events import drain

    client, gateway, *_ = pg_warehouse
    state = client.app.state
    jobs = "/api/v1/builds/proj_dw/jobs"
    prepare_warehouse(pg_warehouse, without_grain=True)
    embedded = []

    def embed(texts):
        embedded.extend(texts)
        return [[1, 2, 3] for _ in texts]

    monkeypatch.setattr(worker, "open_embedder", lambda *args: embed)
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )
    execute(client, submit(client, "full", jobs))
    initial = client.get(jobs).json()["data"]["current"]
    assert embedded and {z["zone"] for z in initial["index_zones"]} == {"B", "C"}
    embedded.clear()
    token, _ = account(client, project="proj_dw")
    pinned = search_warehouse(client, token, REFUND)

    def describe(headers):
        result = call(client, headers, "describe_tables", url=URL, table_fqns=[SALES])
        assert not result["isError"], result
        return result["structuredContent"]["tables"][0]["comment"]

    old = describe(pinned)
    _next(pg_warehouse)
    drain(state.engine, state.settings)
    page = client.get(jobs).json()["data"]
    assert page["b_index_equivalent"] and page["total"] == 1 and not embedded
    for row in gateway.tables_rows:
        if row["table_name"] == SALES.split(".")[-1]:
            row["table_comment"] = "退款及销售明细"
    latest = _next(pg_warehouse)
    drain(state.engine, state.settings)
    job = client.get(jobs).json()["data"]["active_job_id"]
    assert job and describe(pinned) == old
    execute(client, job)
    live = client.get(jobs).json()["data"]["current"]
    assert live["b_version"] == latest["b_version"]
    assert live["release_id"] != initial["release_id"]
    assert len(embedded) == 1 and live["reused_chunks"] == live["chunk_total"] - 1
    assert describe(pinned) == old
    fresh = search_warehouse(client, token, REFUND)
    assert describe(fresh) == "退款及销售明细"
    result = call(client, fresh, url=URL, query=REFUND, zones=["B", "C"])
    assert any(hit["entity_ref"] == REFUND for hit in result["structuredContent"]["c_zone_hits"])
