"""CLI Streamable HTTP against real S03 accounts and published S07 views."""

import json
from pathlib import Path

from test_document_snapshots import kb as kb
from test_zone_b_publication import warehouse as warehouse

URL = "/mcp/proj_kb"
ACCOUNTS = "/api/v1/me/service-accounts"
VERSION = "2025-11-25"


def account(
    client,
    suffix="cli",
    project="proj_kb",
    *,
    scope="knowledge_read",
    headers=None,
    contributions=False,
    upload=False,
):
    response = client.post(
        ACCOUNTS,
        headers=headers,
        json=dict(
            project_id=project,
            name_suffix=suffix,
            scope=scope,
            expires_days=30,
            allow_knowledge_contributions=contributions,
            allow_interaction_upload=upload,
        ),
    )
    assert response.status_code == 201, response.json().get("code")
    data = response.json()["data"]
    return {
        "Authorization": "Bearer " + data["client_secret"],
        "Accept": "application/json, text/event-stream",
    }, data["service_account"]["sa_id"]


def rpc(client, h, method, params=None, *, url=URL):
    message = dict(jsonrpc="2.0", method=method, params=params or {})
    if not method.startswith("notifications/"):
        message["id"] = 1
    return client.post(url, headers=h, json=message)


def initialize(client, h, url=URL):
    start = rpc(
        client,
        h,
        "initialize",
        dict(protocolVersion=VERSION, capabilities={}, clientInfo=dict(name="cli", version="1")),
        url=url,
    )
    assert start.status_code == 200, start.text
    assert start.json()["result"]["capabilities"]["tools"] == {}
    h = dict(
        h, **{"Mcp-Session-Id": start.headers["Mcp-Session-Id"], "MCP-Protocol-Version": VERSION}
    )
    assert "error" in rpc(client, h, "tools/list", url=url).json()
    assert rpc(client, h, "notifications/initialized", url=url).status_code == 202
    return h


def tool_schemas():
    contract = (
        Path(__file__).resolve().parents[2] / "init" / "Semantica Api And Mcp Contracts.md"
    ).read_text()
    schemas = {}
    for part in contract.split("### 3.2")[1].split("#### 工具 ")[1:14]:
        block = json.loads(part.split("```json")[1].split("```")[0])
        schemas[part.split("`")[1]] = block.get("inputSchema", block)
    assert len(schemas) == 13
    return schemas


def default_cli_schemas():
    schemas = tool_schemas()
    del schemas["submit_knowledge_correction"], schemas["submit_knowledge_supplement"]
    return schemas


def test_negotiated_cli_tools_revocation_and_close(kb):
    client, _ = kb
    h, sa = account(client)
    headers = initialize(client, h)
    tools = rpc(client, headers, "tools/list").json()["result"]["tools"]
    assert len(tools) == 11 and tools[-1]["name"] == "get_feedback_status"
    assert {t["name"]: t["inputSchema"] for t in tools} == default_cli_schemas()
    gap = next(t for t in tools if t["name"] == "report_knowledge_gap")
    assert "不可用" not in gap["description"]
    assert "用户确认" in gap["description"]
    assert client.get(URL, headers=headers).status_code == 405
    assert rpc(client, headers, "tools/list", url="/mcp/another").status_code == 403
    assert (
        rpc(client, {**headers, "Origin": "https://other.invalid"}, "tools/list").status_code == 403
    )
    other, _ = account(client, "other")
    assert rpc(client, {**headers, **other}, "tools/list").status_code == 404
    closed = initialize(client, h)
    assert client.delete(URL, headers=closed).is_success
    assert rpc(client, closed, "tools/list").status_code == 404
    assert client.delete(ACCOUNTS + "/" + sa).is_success
    assert rpc(client, headers, "tools/list").status_code == 401


def call(client, h, name="search_knowledge", url=URL, **arguments):
    response = rpc(client, h, "tools/call", dict(name=name, arguments=arguments), url=url)
    assert response.status_code == 200, response.text
    return response.json()["result"]


def test_real_release_cross_file_paths_and_historical_anchors(kb):
    from test_build_incremental import execute, submit
    from test_document_snapshots import confirm, publish_version, stage
    from test_retrieval import search

    client, settings = kb
    h, _ = account(client)
    headers = initialize(client, h)
    first = publish_version(client, settings)
    confirm(client, settings, stage(client, "补充规则", filename="index.md"))
    execute(client, submit(client, "full"))
    assert call(client, headers, "read_knowledge_doc", zone="A", path="quick_base/orders.md")[
        "isError"
    ]
    result = call(client, headers, query="初版", top_k=1)
    rows = result["structuredContent"]["a_zone_chunks"]
    assert len(rows) == 1 and rows[0]["doc_id"] == first["doc_id"]
    assert "未命中" in str(result["content"])
    assert call(client, headers, "read_knowledge_doc", zone="A", path="quick_base/index.md")[
        "isError"
    ]
    rows = call(client, headers, query="初版")["structuredContent"]["a_zone_chunks"]
    assert [row["file_path"] for row in rows] == ["quick_base/orders.md", "quick_base/index.md"]
    assert [row["snippet"] for row in rows] == [hit["snippet"] for hit in search(client)["hits"]]
    assert not call(client, headers, query="初版", zones=["B"])["structuredContent"][
        "a_zone_chunks"
    ]

    def read(h, row, **params):
        return call(
            client,
            h,
            "read_knowledge_doc",
            zone="A",
            **{"path": row["file_path"], "anchor": row["anchor"], **params},
        )

    assert "补充规则" in str(read(headers, rows[1]))
    for path in (
        "",
        "/",
        "quick_base",
        "quick_base/",
        "quick_base/../orders.md",
        "orders.md",
        "quick_base/%2e%2e/orders.md",
        "quick_base/unknown.md",
    ):
        assert read(headers, rows[0], path=path)["isError"]
    for invalid in (dict(anchor="missing"), dict(start_line=3, end_line=2), dict(start_line=100)):
        assert read(headers, rows[0], **invalid)["isError"]
    publish_version(client, settings, "第二版")
    assert "第二版" not in str(read(headers, rows[0]))
    execute(client, submit(client))
    old = read(headers, rows[0], start_line=2, end_line=2)
    assert "初版" in str(old) and "第二版" not in str(old) and "详见规则" not in str(old)
    assert "初版" in str(call(client, headers, query="初版"))
    fresh = initialize(client, h)
    new = call(client, fresh, query="第二版")["structuredContent"]["a_zone_chunks"][0]
    assert "第二版" in str(read(fresh, new))
    assert read(fresh, rows[0])["isError"]
    assert "初版" not in str(read(fresh, new))


def test_warehouse_projections_preserve_definition_during_drift(warehouse, monkeypatch):
    import yaml
    from native_search_helpers import SALES, prepare_search
    from test_build_incremental import URL as JOBS
    from test_build_incremental import execute, submit
    from test_native_scoped_metrics import GMV as NET
    from test_native_scoped_metrics import OTHER as REFUND
    from warehouse_build_helpers import _next

    client, gateway, _, _ = warehouse
    prepare_search(warehouse)
    url = URL.replace("proj_kb", "proj_dw")
    execute(client, submit(client, "full", JOBS.replace("proj_kb", "proj_dw")))
    h, _ = account(client, project="proj_dw")
    headers = initialize(client, h, url)
    options = call(client, headers, url=url, query="承运人", zones=["C"], top_k=1)[
        "structuredContent"
    ]["ambiguity_candidates"]
    assert {item["column"] for item in options[0]["candidates"]} == {
        "order_no",
        "client_os",
    }
    table = call(client, headers, url=url, query=SALES, zones=["B"])["structuredContent"]
    assert table["b_zone_tables"][0]["table_fqn"] == SALES
    assert table["b_zone_tables"][0]["layer"] == gateway.tables_rows[0]["table_layer"]
    assert isinstance(table["b_zone_tables"][0]["grain"], str)
    hits = call(client, headers, url=url, query=NET, zones=["C"], top_k=1)["structuredContent"][
        "c_zone_hits"
    ]
    net = next(hit for hit in hits if hit["entity_ref"] == NET)
    assert net["source_path"] == "c_zone/semantic_models/air_order.semantic_model.yaml"
    assert net["anchor"] == NET
    assert net["base_table_refs"] == [SALES] and net["required_filters"]

    def read():
        return call(
            client,
            headers,
            "read_knowledge_doc",
            url=url,
            zone="C",
            path=net["source_path"],
            anchor=net["anchor"],
        )

    original = read()
    assert not original["isError"]
    assert yaml.safe_load(original["content"][0]["text"])["ref"] == NET
    assert REFUND not in str(original)
    column = next(
        r
        for r in gateway.tables_rows
        if r["column_name"] == "paid_cny" and r["table_name"] == "other_orders"
    )
    column["column_name"] = "refund_new"
    _next(warehouse)
    assert read() == original
    latest = call(client, headers, url=url, query=REFUND, top_k=1)
    hit = next(h for h in latest["structuredContent"]["c_zone_hits"] if h["entity_ref"] == REFUND)
    assert hit["anchor"] == REFUND and hit["source_path"] == net["source_path"]
    assert "base_table_refs" not in hit
    assert "paid_cny" in str(latest) and "refund_new" in str(latest)

    from semantica_agent.modules.retrieval import ranking

    # Force the healthy peer into the only initial slot. Choice resolution adds REFUND.
    rank = ranking.rank

    def peer_only(engine, settings, release, request, **kwargs):
        return rank(engine, settings, release, request.model_copy(update={"query": NET}), **kwargs)

    monkeypatch.setattr(ranking, "rank", peer_only)
    supplemented = call(client, headers, url=url, query=REFUND, zones=["C"], top_k=1)
    by_ref = {h["entity_ref"]: h for h in supplemented["structuredContent"]["c_zone_hits"]}
    assert by_ref[NET]["base_table_refs"] == [SALES]
    assert "dialect_expressions" not in by_ref[REFUND]
    assert "refund_new" in str(supplemented) and "paid_cny" in str(supplemented)

    column["column_name"] = "paid_cny"
    _next(warehouse)
    recovered = call(client, headers, url=url, query=REFUND, zones=["C"], top_k=1)
    by_ref = {h["entity_ref"]: h for h in recovered["structuredContent"]["c_zone_hits"]}
    assert "dialect_expressions" in by_ref[REFUND] and "仅供解释" not in str(recovered)
    assert read() == original


def test_clarification_rechecks_only_selected_carrier_and_recovers(warehouse):
    from test_build_sources import prepare_warehouse
    from test_chat_choices import SALES
    from test_cli_clarifications import resolve
    from test_join_proofs import release
    from warehouse_build_helpers import _next

    client, gateway, *_ = warehouse
    prepare_warehouse(warehouse)
    release(warehouse)
    url = "/mcp/proj_dw"
    headers = initialize(client, account(client, project="proj_dw")[0], url)

    def search():
        return call(
            client, headers, url=url, query="按承运人统计上月安卓端净销售额", zones=["C"], top_k=1
        )

    def metric(result):
        return next(
            h for h in result["structuredContent"]["c_zone_hits"] if h["entity_ref"] == SALES
        )

    initial = search()
    options = [
        dict(key=c["column"], title="承运人", description="选择口径", evidence_ref=c["entity_ref"])
        for c in initial["structuredContent"]["ambiguity_candidates"][0]["candidates"]
    ]

    def poll():
        return call(
            client, headers, "request_clarification", url, question="选择承运人", options=options
        )["structuredContent"]

    card = poll()
    column = next(r for r in gateway.tables_rows if r["column_name"] == "main_carrier")
    column["column_name"] = "new_carrier"
    _next(warehouse)
    healthy = resolve(client, "proj_dw", card, "plating_carrier").json()["data"]
    assert "new_carrier" not in str(healthy)
    assert "dialect_expressions" in metric(search())
    damaged = resolve(client, "proj_dw", healthy, "main_carrier").json()["data"]
    assert "当前可用列" in str(damaged) and "new_carrier" in str(damaged)
    assert poll() == damaged
    result = search()
    assert "main_carrier" in str(result["content"]) and "new_carrier" in str(result["content"])
    assert metric(result)["description"] == metric(initial)["description"]
    assert (
        not {"base_table_refs", "dialect_expressions", "required_filters"} & metric(result).keys()
    )
    # Pre-upgrade resolved sessions only persisted CliClarification.selected_option_key
    # without decision["resolved_key"]. Re-searching must still honor the card choice.
    from sqlalchemy import select

    from semantica_agent.modules.mcp.models import McpSession

    with warehouse[2].begin() as db:
        sess = db.scalar(select(McpSession).where(McpSession.project_id == "proj_dw"))
        old_decision = dict(sess.decision)
        old_decision.pop("resolved_key", None)
        old_decision.pop("physical_drift", None)
        sess.decision = old_decision
    legacy_res = search()
    assert "main_carrier" in str(legacy_res["content"])
    assert (
        not {"base_table_refs", "dialect_expressions", "required_filters"}
        & metric(legacy_res).keys()
    )
    column["column_name"] = "main_carrier"
    _next(warehouse)
    assert "dialect_expressions" in metric(search())
    assert "new_carrier" not in str(poll())


def test_inspect_live_dependencies_blocks_incompatible_join_and_blocked_dialect():
    from types import SimpleNamespace

    from semantica_agent.modules.chat.grounding import check_active_physical_drift
    from semantica_agent.modules.mcp.evidence import inspect_live_dependencies
    from semantica_agent.modules.query.live_schema import catalog_from_manifest

    t_left = "hive.dw.orders"
    t_right = "hive.dw.carriers"
    nodes = [
        dict(
            id="table:" + t_left,
            zone="B",
            kind="table",
            sources=[],
            payload=dict(
                table_fqn=t_left,
                query_policy="queryable",
                partition_columns=[],
                columns=[
                    dict(name="carrier_id", data_type="STRING"),
                    dict(name="amount", data_type="DECIMAL(10,2)"),
                ],
            ),
        ),
        dict(
            id="table:" + t_right,
            zone="B",
            kind="table",
            sources=[],
            payload=dict(
                table_fqn=t_right,
                query_policy="queryable",
                partition_columns=[],
                columns=[
                    dict(name="carrier_id", data_type="BIGINT"),
                    dict(name="carrier_name", data_type="STRING"),
                ],
            ),
        ),
        dict(
            id="dataset:orders",
            zone="C",
            kind="dataset",
            sources=["table:" + t_left],
            payload=dict(table_ref=t_left),
        ),
        dict(
            id="dataset:carriers",
            zone="C",
            kind="dataset",
            sources=["table:" + t_right],
            payload=dict(table_ref=t_right),
        ),
        dict(
            id="field:orders.carrier_id",
            zone="C",
            kind="field",
            sources=["dataset:orders"],
            payload=dict(table_ref=t_left, column="carrier_id"),
        ),
        dict(
            id="field:orders.amount",
            zone="C",
            kind="field",
            sources=["dataset:orders"],
            payload=dict(table_ref=t_left, column="amount"),
        ),
        dict(
            id="field:carriers.carrier_id",
            zone="C",
            kind="field",
            sources=["dataset:carriers"],
            payload=dict(table_ref=t_right, column="carrier_id"),
        ),
        dict(
            id="field:carriers.carrier_name",
            zone="C",
            kind="field",
            sources=["dataset:carriers"],
            payload=dict(table_ref=t_right, column="carrier_name"),
        ),
        dict(
            id="join:orders_carriers",
            zone="C",
            kind="join",
            sources=["dataset:orders", "dataset:carriers"],
            payload={
                "from": "orders",
                "to": "carriers",
                "model": "sales",
                "is_default_join": True,
                "cardinality": "ManyToOne",
                "join_keys": [{"from": "carrier_id", "to": "carrier_id"}],
            },
        ),
        dict(
            id="metric:sales",
            zone="C",
            kind="metric",
            sources=["dataset:orders", "field:orders.amount"],
            payload=dict(
                model="sales",
                dataset="orders",
                expression=dict(sql="SUM(amount)"),
                required_filters=[],
            ),
        ),
    ]
    view = dict(
        graph=nodes,
        evidence={n["id"]: n for n in nodes},
        policy=dict(dialect="Doris"),
        quarantine={},
    )
    live = catalog_from_manifest(view)
    # Bilateral incompatible join keys (STRING vs BIGINT) must be flagged even when pinned==live.
    findings = check_active_physical_drift(
        view, ["metric:sales", "field:carriers.carrier_name"], live, dialect="Doris"
    )
    assert any("关联键类型不兼容" in f["message"] for f in findings)

    # Blocked dialect (case-insensitive) hides SQL hints while keeping metric definition intact.
    nodes[-1]["payload"]["blocked_dialects"] = ["doris"]
    hit = dict(entity_ref="metric:sales", entity_kind="metric", description="销售额定义")
    release_obj = SimpleNamespace(manifest=view)
    from semantica_agent.modules.chat import grounding

    orig = grounding.schema_for_turn
    grounding.schema_for_turn = lambda *_a, **_kw: live
    try:
        drift = inspect_live_dependencies(None, release_obj, ["metric:sales"], hits=[hit])
    finally:
        grounding.schema_for_turn = orig
    assert drift is not None and "不可执行" in drift["notice"]
    assert "dialect_expressions" not in hit and hit["description"] == "销售额定义"


def test_rejects_schema_violations_restricted_and_unavailable_tools(kb):
    client, _ = kb
    h, _ = account(client)
    headers = initialize(client, h)
    for params in [
        dict(query="x", top_k=0),
        dict(query="x", top_k=21),
        dict(query="x", top_k=1.5),
        dict(query="x", zones=["Z"]),
        dict(query="x", release_id="x"),
        dict(query="x", project_id="other"),
    ]:
        assert "INVALID_TOOL_ARGUMENTS" in str(call(client, headers, **params))
    for name, params in [
        ("describe_tables", dict(table_fqns=["a.b.c"])),
        ("trace_lineage", dict(table_fqn="a.b.c")),
        ("sample_table_data", dict(table_fqn="a.b.c")),
        ("validate_sql", dict(sql="SELECT 1", dialect="Doris")),
        ("execute_query", dict(sql="SELECT 1", dialect="Doris")),
    ]:
        assert "PROJECT_NO_WAREHOUSE_ZONE" in str(call(client, headers, name, **params))
    assert "PROJECT_NO_WAREHOUSE_ZONE" in str(
        call(client, headers, "lookup_dim_values", keyword="测试", column_name="os")
    )


def test_continuous_mode_preserves_only_previously_issued_anchor(kb):
    from test_build_incremental import execute, submit
    from test_document_snapshots import publish_version

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    h, _ = account(client)
    headers = initialize(client, h)
    row = call(client, headers, query="初版")["structuredContent"]["a_zone_chunks"][0]
    from test_zone_a_policy import API, change, preview

    request = client.post(API, json=change(preview(client), "continuous"))
    assert request.status_code == 200, request.text
    execute(client, request.json()["data"]["job_id"])
    for cli in (headers, initialize(client, h)):
        result = call(client, cli, query="初版")
        assert not result["structuredContent"]["a_zone_chunks"]
        assert "已关闭" in str(result["content"])
        for args in ({}, {"anchor": "missing"}, {"anchor": row["anchor"]}):
            answer = call(
                client, cli, "read_knowledge_doc", zone="A", path=row["file_path"], **args
            )
            allowed = cli == headers and args.get("anchor") == row["anchor"]
            assert answer["isError"] is not allowed and ("初版" in str(answer)) == allowed


def test_real_user_loses_access_while_context_is_open(kb):
    from test_build_incremental import execute, submit
    from test_document_snapshots import publish_version
    from test_zone_c_git_commit import _seed_user_headers

    client, settings = kb
    publish_version(client, settings)
    execute(client, submit(client, "full"))
    user = _seed_user_headers(settings, user_id="usr_cli", username="cli", role_id="user")
    membership = "/api/v1/projects/proj_kb/members"
    assert client.put(
        membership, json=dict(expected_version=1, members=[dict(user_id="usr_cli", role_id="user")])
    ).is_success
    auth, _ = account(client, headers=user)
    token = auth["Authorization"].removeprefix("Bearer ")
    headers = initialize(client, auth)
    assert "初版" in str(call(client, headers, query="初版"))
    assert client.put(membership, json=dict(expected_version=2, members=[])).is_success
    denied = rpc(
        client, headers, "tools/call", dict(name="search_knowledge", arguments=dict(query="初版"))
    )
    assert denied.status_code == 403 and "初版" not in denied.text and token not in denied.text


def test_transport_declines_invalid_envelopes_and_unsupported_negotiation(kb):
    client, _ = kb
    h, _ = account(client)
    headers = initialize(client, h)
    assert (
        rpc(client, {**headers, "MCP-Protocol-Version": "unsupported"}, "ping").status_code == 400
    )
    assert rpc(client, {**headers, "Accept": "text/html"}, "tools/list").status_code == 406
    assert rpc(client, headers, "unknown").json()["error"]["code"] == -32601
    assert rpc(client, h, "ping").status_code == 400
    bad = {**headers, "Content-Type": "application/json"}
    assert client.post(URL, headers=bad, content=b"[").json()["error"]["code"] == -32700
    assert (
        client.post(
            URL, headers=bad, content=b'{"jsonrpc":"2.0","method":"ping","id":1,"id":2}'
        ).status_code
        == 400
    )
    assert client.post(URL, headers=bad, content=b" " * 65537).status_code == 413
    assert rpc(client, headers, "ping").json() == dict(jsonrpc="2.0", id=1, result={})


def test_multiple_roles_need_clarification_but_knowledge_only_never_exposes_columns():
    from semantica_agent.modules.mcp.evidence import ambiguities

    nodes = {"airport": dict(kind="concept", zone="C", name="机场", payload={})}
    evidence = {}
    for role in ("出发", "到达"):
        nodes[role] = dict(
            id=role,
            zone="C",
            kind="binding",
            sql_eligible=True,
            payload={"concept_ref": "airport", "role_alias": role},
        )
        evidence[role] = dict(column=role)
    options = ambiguities("机场", nodes, evidence, True)
    assert {c["column"] for c in options[0]["candidates"]} == {"出发", "到达"}
    assert not ambiguities("机场", nodes, evidence, False)
    nodes["出发"]["sql_eligible"] = False
    assert not ambiguities("机场", nodes, evidence, True)


def test_every_followup_needs_a_successful_search_in_this_session(warehouse):
    from native_search_helpers import SALES, prepare_search
    from test_join_proofs import release
    from test_mcp_metadata import URL

    client = warehouse[0]
    prepare_search(warehouse)
    release(warehouse)
    token, _ = account(client, project="proj_dw")
    h = initialize(client, token, URL)

    def ask(name, **args):
        return call(client, h, name, URL, **args)

    options = [dict(key=k, title=k, description=k, evidence_ref=k) for k in ("甲", "乙")]
    query = dict(sql="SELECT 1", dialect="Doris")
    gap = dict(user_question="订单", missing_concepts=["订单"], searched_scope="A")
    followups = {
        "read_knowledge_doc": dict(zone="A", path="quick_base/orders.md"),
        "describe_tables": dict(table_fqns=[SALES]),
        "trace_lineage": dict(table_fqn=SALES),
        "lookup_dim_values": dict(keyword="安卓"),
        "sample_table_data": dict(table_fqn=SALES),
        "request_clarification": dict(question="口径", options=options),
        "validate_sql": query,
        "execute_query": query,
        "report_knowledge_gap": gap,
    }
    unknown = rpc(client, h, "tools/call", dict(name="unknown"), url=URL)
    assert unknown.json()["error"]["code"] == -32602
    assert "INVALID_TOOL_ARGUMENTS" in str(ask("describe_tables", table_fqns=[]))

    def must_search():
        for tool, args in followups.items():
            blocked = ask(tool, **args)
            assert blocked["isError"] and "SEARCH_REQUIRED" in blocked["content"][0]["text"], tool

    must_search()
    assert "INVALID_QUERY" in str(ask("search_knowledge", query=" "))
    must_search()

    empty = ask("search_knowledge", query="尚无已审工单", zones=["TICKETS"])
    assert empty["structuredContent"]["similar_tickets"] == []
    assert "QUERY_PLAN_STALE" in str(ask("validate_sql", **query))
    assert not ask("describe_tables", table_fqns=[SALES])["isError"]
    h = initialize(client, token, URL)
    must_search()
