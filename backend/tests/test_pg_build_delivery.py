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


def test_pg18_section2_b01_to_b04_two_sessions_and_chained_rollback(pg_warehouse, monkeypatch):
    """Verify full handoff §2 lifecycle (B01->B02->B03->B04, R1->R2) & chained rollback on PG 18."""
    from sqlalchemy import text
    from test_build_incremental import execute, submit
    from test_build_sources import prepare_warehouse
    from test_mcp_metadata import URL, search_warehouse
    from test_project_mcp import account, call
    from warehouse_build_helpers import REFUND, SALES, _next

    from semantica_agent.modules.builds import indexes, worker
    from semantica_agent.modules.builds.events import drain
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.warehouse.models import DtbPullBatch

    client, gateway, factory, _ = pg_warehouse
    state = client.app.state
    with factory() as db:
        ver_num = int(db.scalar(text("SHOW server_version_num")))
        assert ver_num >= 180000, f"Expected PostgreSQL 18+, got {ver_num}"

    jobs = "/api/v1/builds/proj_dw/jobs"
    dtb_url = "/api/v1/builds/proj_dw/dtb-pull"
    prepare_warehouse(pg_warehouse, without_grain=True)
    embedded: list[str] = []

    def embed(texts):
        embedded.extend(texts)
        return [[1, 2, 3] for _ in texts]

    monkeypatch.setattr(worker, "open_embedder", lambda *args: embed)
    monkeypatch.setattr(
        indexes, "open_embedder", lambda *args: lambda texts: [[1, 2, 3] for _ in texts]
    )

    # 1. Initial R1 on B01
    execute(client, submit(client, "full", jobs))
    r1 = client.get(jobs).json()["data"]["current"]
    assert r1 and embedded
    embedded.clear()
    token, _ = account(client, project="proj_dw")
    session_a = search_warehouse(client, token, REFUND)

    def search_refund(headers):
        res = call(client, headers, url=URL, query=REFUND, zones=["C"], top_k=3)
        assert not res["isError"], res
        hit = next(h for h in res["structuredContent"]["c_zone_hits"] if h["entity_ref"] == REFUND)
        return res, hit

    _, hit_r1 = search_refund(session_a)
    assert "dialect_expressions" in hit_r1 and hit_r1["description"]

    # 2. B02 equivalent redelivery: 0 new releases, 0 new embed calls, unchanged on DTB overview
    b02 = _next(pg_warehouse)
    drain(state.engine, state.settings)
    page = client.get(jobs).json()["data"]
    assert page["current"]["release_id"] == r1["release_id"]
    assert page["b_index_equivalent"] is True and not embedded
    dtb_latest = client.get(dtb_url).json()["data"]["latest_collection_batch"]
    assert dtb_latest["batch_id"] == b02["b_version"]
    assert dtb_latest["build_status"] == "unchanged" and dtb_latest["build_is_current"] is True

    # 3. B03 missing refund column (candidate NOT published): definition preserved, SQL hints hidden
    col_row = next(r for r in gateway.tables_rows if r["column_name"] == "refund_ticket_cnt")
    col_row["column_name"] = "refund_new"
    _next(pg_warehouse)
    res_b03, hit_b03 = search_refund(session_a)
    assert hit_b03["description"] == hit_r1["description"]
    assert "dialect_expressions" not in hit_b03 and "base_table_refs" not in hit_b03
    b03_text = str(res_b03["content"])
    assert "refund_new" in b03_text and "refund_ticket_cnt" in b03_text
    desc_b03 = call(client, session_a, "describe_tables", url=URL, table_fqns=[SALES])
    assert not desc_b03["isError"] and "refund_ticket_cnt" in str(desc_b03["content"])

    # 4. B04 restores original column without new build: SQL hints recover immediately
    col_row["column_name"] = "refund_ticket_cnt"
    _next(pg_warehouse)
    res_b04, hit_b04 = search_refund(session_a)
    assert "dialect_expressions" in hit_b04 and "仅供解释" not in str(res_b04["content"])

    # 5. Publish R2 (comment change) & R3 (comment v3): Session A reads R1, Session B reads R2
    def set_sales_comment(comment: str):
        for r in gateway.tables_rows:
            if r["table_name"] == SALES.split(".")[-1]:
                r["table_comment"] = comment

    set_sales_comment("第二版口径说明")
    _next(pg_warehouse)
    drain(state.engine, state.settings)
    execute(client, client.get(jobs).json()["data"]["active_job_id"])
    r2 = client.get(jobs).json()["data"]["current"]
    assert r2["release_id"] != r1["release_id"]
    session_b = search_warehouse(client, token, REFUND)
    a_comment = call(client, session_a, "describe_tables", url=URL, table_fqns=[SALES])[
        "structuredContent"
    ]["tables"][0]["comment"]
    b_comment = call(client, session_b, "describe_tables", url=URL, table_fqns=[SALES])[
        "structuredContent"
    ]["tables"][0]["comment"]
    assert a_comment != b_comment and b_comment == "第二版口径说明"

    set_sales_comment("第三版口径说明")
    _next(pg_warehouse)
    drain(state.engine, state.settings)
    execute(client, client.get(jobs).json()["data"]["active_job_id"])
    r3 = client.get(jobs).json()["data"]["current"]
    assert r3["release_id"] not in {r1["release_id"], r2["release_id"]}

    # 6. Chained manual rollback R3 -> R2 -> R1; redelivering R3 content must stay ROLLBACK_PAUSED
    for target in (r2["release_id"], r1["release_id"]):
        cur_rel = client.get(jobs).json()["data"]["current"]["release_id"]
        rb = client.post(
            f"/api/v1/builds/proj_dw/snapshots/{target}/rollback",
            json={"expected_release_id": cur_rel},
        )
        assert rb.is_success, rb.text
    assert client.get(jobs).json()["data"]["current"]["release_id"] == r1["release_id"]
    b_repeat_r3 = _next(pg_warehouse)
    drain(state.engine, state.settings)
    assert client.get(jobs).json()["data"]["current"]["release_id"] == r1["release_id"]
    assert client.get(jobs).json()["data"]["active_job_id"] is None
    with factory() as db:
        ev = db.get(BackgroundJob, db.get(DtbPullBatch, b_repeat_r3["b_version"]).build_job_id)
        assert ev.state == "needs_reconcile" and ev.error_code == "ROLLBACK_PAUSED"
