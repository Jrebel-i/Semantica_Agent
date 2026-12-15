from test_chat_runs import BODY, setup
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
    assert saved["tools"] == tools and len(tools["tools"]) == 10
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
    assert client.post(path + "/messages", json=BODY).text == reply.text
    assert not saved["read"]["isError"]
    assert "PROJECT_NO_WAREHOUSE_ZONE" in str(saved["physical"])
    assert rpc(client, saved["web"], "ping", url=URL).status_code == 401
