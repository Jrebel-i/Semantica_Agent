"""Optional isolated SDK process. Its only stdout messages are fixed protocol markers."""

import asyncio
import json
import logging
import sys
import traceback
from contextlib import asynccontextmanager
from importlib.metadata import version

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

logging.disable(logging.CRITICAL)


@asynccontextmanager
async def connect(http, url):
    async with streamable_http_client(url, http_client=http) as (read, write, get_session_id):
        async with ClientSession(read, write) as session:
            response = await session.initialize()
            assert response.protocolVersion == "2025-11-25"
            assert "report_knowledge_gap" in response.instructions
            assert get_session_id()
            yield session, get_session_id()


async def inspect_release(session, config):
    tools = (await session.list_tools()).tools
    assert len(tools) == 11 and tools[-1].name == "get_feedback_status"
    receipt = await session.call_tool("get_feedback_status", {})
    assert not receipt.isError and "items" in receipt.structuredContent
    assert {tool.name: tool.inputSchema for tool in tools} == config["schemas"]
    assert all(tool.outputSchema is None for tool in tools)
    result = await session.call_tool("search_knowledge", {"query": "初版"})
    assert not result.isError
    payload = result.structuredContent
    assert set(payload) == {
        "project_id",
        "project_type",
        "a_zone_chunks",
        "c_zone_hits",
        "b_zone_tables",
        "similar_tickets",
        "ambiguity_candidates",
    }
    rows = payload["a_zone_chunks"]
    assert {row["file_path"] for row in rows} == {
        "quick_base/orders.md",
        "quick_base/补充.md",
        "quick_base/例外.md",
    }
    for row, expected in zip(rows, config["records"], strict=True):
        assert set(row) == {
            "doc_id",
            "file_path",
            "anchor",
            "line_range",
            "snippet",
            "rerank_score",
        }
        assert {k: row[k] for k in ("doc_id", "anchor", "line_range", "snippet")} == {
            k: v for k, v in expected.items() if k != "text"
        }
        start, end = map(int, row["line_range"][1:].split("-L"))
        assert start <= 2 <= end
        read = await session.call_tool(
            "read_knowledge_doc",
            dict(zone="A", path=row["file_path"], anchor=row["anchor"], start_line=2, end_line=2),
        )
        assert not read.isError
        assert read.content[0].text == expected["text"].splitlines()[2 - start]
    return next(r for r in rows if r["file_path"] == "quick_base/orders.md")


async def check_project_limits(session):
    table = "a.b.c"
    for tool, args in (
        ("describe_tables", dict(table_fqns=[table])),
        ("trace_lineage", dict(table_fqn=table)),
        ("lookup_dim_values", dict(keyword="订单", column_name="code")),
        ("sample_table_data", dict(table_fqn=table)),
        ("validate_sql", dict(sql="SELECT 1", dialect="Doris")),
        ("execute_query", dict(sql="SELECT 1", dialect="Doris")),
    ):
        result = await session.call_tool(tool, args)
        assert result.isError and result.content[0].text == "PROJECT_NO_WAREHOUSE_ZONE"
    options = [
        dict(key=key, title=key, description=key, evidence_ref="unissued" + key)
        for key in ("a", "b")
    ]
    forged = await session.call_tool(
        "request_clarification", dict(question="口径", options=options)
    )
    assert forged.isError and forged.structuredContent is None
    gap = await session.call_tool(
        "report_knowledge_gap",
        dict(
            user_question="缺少定义", missing_concepts=["异地出票"], searched_scope="当前订单口径"
        ),
    )
    assert not gap.isError and gap.structuredContent["status"] == "pending_triage"
    assert set(gap.structuredContent) == {
        "gap_id",
        "channel",
        "status",
        "auto_draft_triggered",
        "user_facing_notice",
    }
    for tool in ("report_knowledge_gap", "request_clarification"):
        result = await session.call_tool(tool, {})
        assert result.isError and result.content[0].text == "INVALID_TOOL_ARGUMENTS"


def fetch_files(config, sid, output, origin):
    import hashlib
    import subprocess
    from pathlib import Path

    helper = Path(__file__).resolve().parents[2] / "scripts" / "fetch_query_workspace.py"
    for fmt in ("csv", "parquet"):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                str(helper),
                "--origin",
                origin,
                "--project-id",
                "proj_dw",
                "--workspace",
                "results",
                "--format",
                fmt,
            ],
            env={
                "SEMANTICA_SA_TOKEN": config["auth"].removeprefix("Bearer "),
                "SEMANTICA_MCP_SESSION_ID": sid,
            },
            input=json.dumps(output).encode(),
            capture_output=True,
            timeout=15,
        )
        assert result.returncode == 0
        file = Path("results") / f"{output['query_exec_id']}.{fmt}"
        assert hashlib.sha256(file.read_bytes()).hexdigest() == output[fmt + "_sha256"]


async def warehouse_session(http, origin, config):
    async with connect(http, origin + "/mcp/proj_dw") as (session, sid):

        async def invoke(name, **arguments):
            reply = await session.call_tool(name, arguments)
            assert not reply.isError
            return reply.structuredContent

        tools = (await session.list_tools()).tools
        assert len(tools) == 13
        assert {tool.name: tool.inputSchema for tool in tools} == config["schemas"]
        sales = config["sales"]

        async def choose(stage, query, sql):
            search = await invoke("search_knowledge", query=query, zones=["C"], top_k=1)
            choices = search["ambiguity_candidates"][0]["candidates"]
            options = [
                dict(
                    key=c["column"],
                    evidence_ref=c["entity_ref"],
                    title=c["display_name"],
                    description=c["display_name"],
                )
                for c in choices
            ]
            assert {o["key"] for o in options} == {"plating_carrier", "main_carrier"}
            pick = dict(question="按哪种承运人口径取数", options=options)
            card = await invoke("request_clarification", **pick)
            assert card["revision"] == 0 and not card["selected_option_key"]
            args = dict(sql=sql, dialect="Presto")
            blocked = await session.call_tool("validate_sql", args)
            assert blocked.isError and "CLARIFICATION_PENDING" in blocked.content[0].text
            print(stage, flush=True)
            assert sys.stdin.readline() == "selected\n"
            selected = await invoke("request_clarification", **pick)
            assert selected["clarification_id"] == card["clarification_id"]
            assert (
                selected["revision"] == 1 and selected["selected_option_key"] == "plating_carrier"
            )
            return args

        dimension = await choose("dimension", "承运人", config["dimension_sql"])
        checked = await invoke("validate_sql", **dimension)
        # A dimension projection can pass static validation without an executable purpose.
        assert checked["valid"] and checked["request_type"] == "unknown"
        assert checked["checks"]["partition_filter"]["passed"]
        assert checked["errors"] == [] and checked["target_refs"] == []
        assert "plan_summary" not in checked
        assert (await session.call_tool("execute_query", dimension)).isError
        args = await choose("metric", "按承运人统计净销售额", config["sql"])
        table = await invoke("describe_tables", table_fqns=[sales])
        assert table["tables"][0]["table_fqn"] == sales
        dim = await invoke("lookup_dim_values", table_fqn=sales, keyword="安卓端")
        assert dim["matches"][0]["physical_value"] == "android"
        lineage = await invoke("trace_lineage", table_fqn=sales, depth=1)
        assert "tasks" in lineage and "edges" in lineage
        sample = await invoke("sample_table_data", table_fqn=sales, columns=["net_sales_amt"])
        assert (
            sample["rows"] == [["sample-only-value"]] and sample["release_id"] == config["release"]
        )
        checked = await invoke("validate_sql", **args)
        assert checked["valid"] and checked["plan_summary"]["release_id"] == config["release"]
        refused = await session.call_tool("execute_query", args)
        assert refused.isError and "QUERY_CONFIRMATION_REQUIRED" in refused.content[0].text
        print("confirm", flush=True)
        assert sys.stdin.readline() == "confirmed\n"
        output = await invoke("execute_query", **args)
        assert output["status"] == "succeeded" and output["total_rows"] == 24
        assert len(output["preview_rows"]) == 20
        # A contribution invalidates pending plans only. Preserve completed results and retries.
        receipt = await invoke(
            "submit_knowledge_supplement",
            concept_name="承运人别名",
            contribution_kind="concept",
            reason="需要统一别名口径",
            expected_definition="按已审定承运人名称归并",
        )
        assert receipt["registration_kind"] == "created" and not receipt["query_plan_invalidated"]
        status = await invoke("get_feedback_status", receipt_id=receipt["receipt_id"])
        assert status["items"][0]["item_id"] == receipt["item_id"]
        assert await invoke("execute_query", **args) == output
        fetch_files(config, sid, output, origin)
        print("revoke", flush=True)
        assert sys.stdin.readline() == "revoked\n"
        for fmt in ("csv", "parquet"):
            denied = await http.get(
                f"{origin}/api/v1/chat/queries/{output['query_exec_id']}/workspace",
                params={"project_id": "proj_dw", "format": fmt},
                headers={"Mcp-Session-Id": sid},
            )
            assert denied.status_code == 401


async def run(config):
    assert version("mcp") == "1.30.0"
    origin = f"http://127.0.0.1:{int(config['port'])}"
    url = origin + "/mcp/proj_kb"
    statuses = []

    async def record(response):
        statuses.append((response.request.method, response.status_code))

    async with httpx.AsyncClient(
        trust_env=False,
        follow_redirects=False,
        headers={"Authorization": config["auth"]},
        event_hooks={"response": [record]},
    ) as http:
        if "sales" in config:
            await warehouse_session(http, origin, config)
            print("complete", flush=True)
            return
        async with connect(http, url) as (session, sid):
            row = await inspect_release(session, config)
            bad = await session.call_tool(
                "search_knowledge", dict(query="初版", channels=["exact"])
            )
            assert bad.isError and bad.content[0].text == "INVALID_TOOL_ARGUMENTS"
            await check_project_limits(session)
            print("rotate", flush=True)
            assert sys.stdin.readline() == "updated\n"
            old = await session.call_tool(
                "read_knowledge_doc",
                dict(
                    zone="A", path=row["file_path"], anchor=row["anchor"], start_line=2, end_line=2
                ),
            )
            assert not old.isError and "初版" in old.content[0].text
        assert ("DELETE", 204) in statuses
        replay = await http.post(
            url,
            headers={
                "Mcp-Session-Id": sid,
                "MCP-Protocol-Version": "2025-11-25",
                "Accept": "application/json, text/event-stream",
            },
            json={"jsonrpc": "2.0", "id": 90, "method": "tools/list"},
        )
        assert replay.status_code == 404
        statuses.clear()
        try:
            async with connect(http, url.replace("proj_kb", "other")):
                pass
        except Exception:
            assert ("POST", 403) in statuses
        else:
            raise AssertionError("cross-project session accepted")
        async with connect(http, url) as (empty, _):
            denied = await empty.call_tool(
                "read_knowledge_doc", dict(zone="A", path=row["file_path"], anchor=row["anchor"])
            )
            assert denied.isError and denied.structuredContent is None
        statuses.clear()
        try:
            async with connect(http, url) as (fresh, _):
                result = await fresh.call_tool("search_knowledge", dict(query="第二版"))
                assert (
                    not result.isError
                    and "第二版" in result.structuredContent["a_zone_chunks"][0]["snippet"]
                )
                print("revoke", flush=True)
                assert sys.stdin.readline() == "revoked\n"
                await fresh.list_tools()
        except Exception:
            assert ("POST", 401) in statuses
        else:
            raise AssertionError
        print("complete", flush=True)


if __name__ == "__main__":
    try:
        asyncio.run(run(json.loads(sys.stdin.readline())))
    except Exception as error:
        while isinstance(error, BaseExceptionGroup):
            error = error.exceptions[0]
        # Report a source location only, never exception text or session metadata.
        lines = [
            frame.lineno
            for frame in traceback.extract_tb(error.__traceback__)
            if frame.filename == __file__
        ]
        print("failed line", lines[-1] if lines else 0, flush=True)
        sys.exit(1)
