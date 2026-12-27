import pytest
from test_chat_runs import BODY, data, setup
from test_chat_runs import chat as chat
from test_project_mcp import account, call, initialize, rpc

URL = "/mcp/kb_gamma"


def test_online_grant_bound_to_live_turn_release_and_session(chat):
    from test_build_incremental import execute, submit
    from test_document_snapshots import confirm, stage
    from test_feedback import GAP
    from test_retrieval import search

    client, pi, path = setup(chat)
    for name in ("补充", "例外"):
        confirm(client, chat[1], stage(client, name, "kb_gamma", filename=name + ".md"))
    execute(client, submit(client, "full", "/api/v1/builds/kb_gamma/jobs"))
    debug = search(client, url="/api/v1/retrieval/kb_gamma/debug-search")
    cli, _ = account(client, project="kb_gamma")
    cli = initialize(client, cli, URL)
    expected = call(client, cli, url=URL, query=BODY["content"])
    tools = rpc(client, cli, "tools/list", url=URL).json()["result"]
    saved = {}

    def probe(req):
        yield {"type": "ready"}
        answer = yield {"type": "search"}
        h = {"Authorization": "Bearer " + req.mcp_token, "X-Semantica-Run-Id": req.run_id}
        web = initialize(client, h, URL)
        saved["web"] = web
        saved["tools"] = rpc(client, web, "tools/list", url=URL).json()["result"]
        saved["extensions"] = [
            call(client, web, name, url=URL)
            for name in (
                "submit_knowledge_correction",
                "submit_knowledge_supplement",
                "get_feedback_status",
            )
        ]
        saved["cross"] = rpc(
            client, {**web, "Mcp-Session-Id": cli["Mcp-Session-Id"]}, "ping", url=URL
        ).status_code
        saved["model"] = rpc(
            client, {**web, "Authorization": "Bearer " + req.model_token}, "ping", url=URL
        ).status_code
        saved["other"] = rpc(client, web, "ping", url="/mcp/another").status_code
        saved["gate"] = call(client, web, "lookup_dim_values", url=URL, keyword="ok")
        saved["result"] = call(client, web, url=URL, query=BODY["content"])
        saved["answer"] = answer["a_zone_chunks"]
        hit = saved["result"]["structuredContent"]["a_zone_chunks"][0]
        saved["read"] = call(
            client,
            web,
            "read_knowledge_doc",
            url=URL,
            zone="A",
            path=hit["file_path"],
            anchor=hit["anchor"],
        )
        saved["physical"] = call(client, web, "describe_tables", url=URL, table_fqns=["d.t"])
        saved["lookup"] = call(client, web, "lookup_dim_values", url=URL, keyword="订单")
        saved["gap"] = call(client, web, "report_knowledge_gap", url=URL, **GAP)

        yield {"type": "text", "text": "已出票"}
        yield {"type": "completed"}

    pi.stream = probe
    reply = client.post(path + "/messages", json=BODY)
    assert "web" in saved
    assert len(tools["tools"]) == 11 and tools["tools"][-1]["name"] == "get_feedback_status"
    assert saved["tools"]["tools"] == tools["tools"][:10]
    assert all(r["isError"] and "TOOL_UNAVAILABLE" in str(r) for r in saved["extensions"])
    assert saved["cross"] == 404 and saved["model"] == saved["other"] == 401
    assert "SEARCH_REQUIRED" in str(saved["gate"])
    assert saved["result"]["structuredContent"] == expected["structuredContent"]
    assert saved["answer"] == expected["structuredContent"]["a_zone_chunks"]
    assert len(saved["answer"]) == len(debug["hits"]) == 3
    assert {hit["line_range"] for hit in saved["answer"]} == {
        hit["source"].split(" · ")[-1].replace("–", "-L") for hit in debug["hits"]
    }
    assert not saved["lookup"]["isError"]
    assert not saved["gap"]["isError"]
    assert saved["gap"]["structuredContent"]["gap_id"] in reply.text
    assert "gap.reported" in reply.text and "run.completed" in reply.text
    assert "sql.validated" not in reply.text and "message.delta" not in reply.text
    for _ in range(3):
        assert client.post(path + "/messages", json=BODY).text == reply.text
        (run,) = data(client.get(path))["runs"]
        events = [frame["event"] for frame in run["events"]]
        assert events.count("gap.reported") == events.count("run.completed") == 1
        assert events[-2:] == ["gap.reported", "run.completed"]
    assert not saved["read"]["isError"]
    assert "PROJECT_NO_WAREHOUSE_ZONE" in str(saved["physical"])
    for method, params in [
        ("ping", None),
        ("tools/list", None),
        *(("tools/call", dict(name=t["name"])) for t in tools["tools"]),
    ]:
        assert rpc(client, saved["web"], method, params, url=URL).status_code == 401


@pytest.mark.parametrize(
    "outcome",
    ["success", "unavailable", "io_error", "request_clarification", "report_knowledge_gap"],
)
def test_stop_rejects_inflight_tool_response(chat, monkeypatch, outcome):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from test_feedback import GAP

    from semantica_agent.modules.mcp import evidence, router

    client, pi, path = setup(chat)
    ready, release, finished = Event(), Event(), Event()
    saved = {}
    search = evidence.search
    call_tool = router.call_tool
    followups = {
        "report_knowledge_gap": GAP,
        "request_clarification": dict(
            question="口径",
            options=[dict(key=k, title=k, description=k, evidence_ref=k) for k in ("出发", "到达")],
        ),
    }

    def pause_followup(request, session, context, actor, rid, params, tool):
        if tool["name"] == outcome:
            ready.set()
            assert release.wait(15)
        return call_tool(request, session, context, actor, rid, params, tool)

    def delayed(state, actor, ctx, args):
        result = search(state, actor, ctx, args)
        if args["query"] == "取消测试":
            ready.set()
            assert release.wait(15)
            if outcome == "unavailable":
                raise evidence.unavailable()
            if outcome == "io_error":
                raise OSError("storage unavailable")
        return result

    def probe(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        saved["id"] = req.run_id
        auth = {"Authorization": "Bearer " + req.mcp_token, "X-Semantica-Run-Id": req.run_id}
        saved["live"] = initialize(client, auth, URL)
        params = dict(name="search_knowledge", arguments={"query": "取消测试"})
        if outcome in followups:
            assert not call(client, saved["live"], url=URL, query=BODY["content"])["isError"]
            params = dict(name=outcome, arguments=followups[outcome])
        try:
            saved["late"] = rpc(client, saved["live"], "tools/call", params, url=URL)
            yield {"type": "text", "text": "迟到回复"}
            yield {"type": "completed"}
        finally:
            finished.set()

    monkeypatch.setattr(router, "call_tool", pause_followup)
    monkeypatch.setattr(evidence, "search", delayed)
    pi.stream = probe
    with ThreadPoolExecutor() as worker:
        pending = worker.submit(client.post, path + "/messages", json=BODY)
        try:
            assert ready.wait(12)
            stopped = data(client.post(path + "/stop", json={"run_id": saved["id"]}))
            assert stopped["status"] == "cancelled"
            # Cancellation can close the event stream before the independent runner returns.
            response = pending.result(timeout=15)
            assert response.is_success and "迟到回复" not in response.text
        finally:
            release.set()
    assert finished.wait(15)
    assert saved["late"].status_code == 401
    assert data(client.get(path))["runs"] == [stopped]
    assert rpc(client, saved["live"], "ping", url=URL).status_code == 401
    assert saved["id"] in pi.cancelled
