"""Web physical checks keep filter text separate from owner-declared columns."""

import secrets
import sqlite3
from types import SimpleNamespace

import pytest
from native_adp_helpers import data
from native_query_helpers import chat_path
from native_search_helpers import SALES
from sqlalchemy import select
from test_chat_runs import BODY, events
from test_native_scoped_metrics import GMV, SELECT, roles
from test_query_business_target import NOTICE, plan, publish
from test_query_sample import KEY
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.chat import choices
from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.mcp import clarifications, evidence
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.query import worker
from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.query.plans import QueryPlan
from semantica_agent.modules.query.targets import physical_scope, purpose
from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult

PREFIX = f"独立物理核查 {SALES}"
FILTER = "day_num = '2026-12-26'"
QUESTION = f"{PREFIX} day_num, paid_cny；{FILTER}"
SQL = f"{SELECT} WHERE {FILTER}"


@pytest.mark.parametrize(
    "suffix",
    [
        "",
        "；",
        " ；",
        "; ",
        " ; ",
        "\n",
        "\r\n",
        "\n条件：",
        "| ",
        " | ",
        " 条件：",
        "，筛选：",
        ",过滤: ",
        " WHERE ",
        " wHeRe ",
    ],
)
def test_only_explicit_columns_are_authorized(suffix):
    tail = suffix + FILTER + "\nAND order_no = '1'" if suffix else ""
    assert physical_scope(f"{PREFIX} paid_cny， paid_cny{tail}") == {
        "table": SALES,
        "columns": ["paid_cny"],
    }


def test_allow_filters_false_preserves_legacy_strict_syntax():
    assert physical_scope(f"{PREFIX} paid_cny", allow_filters=False) == {
        "table": SALES,
        "columns": ["paid_cny"],
    }
    assert physical_scope(f"{PREFIX} paid_cny；{FILTER}", allow_filters=False) is None


@pytest.mark.parametrize(
    "question",
    [
        PREFIX,
        f"{PREFIX} ；{FILTER}",
        f"{PREFIX} paid_cny GMV",
        f"{PREFIX} paid_cny order_no",
        f"{PREFIX} paid_cny {FILTER}",
        f"{PREFIX} paid_cny；   ",
        f"{PREFIX} paid_cny；；",
        f"{PREFIX} paid_cny|",
        f"{PREFIX} paid_cny 条件：",
        f"{PREFIX} paid_cny；条件：",
        f"{PREFIX} paid_cny\n条件：",
        f"{PREFIX} paid_cny\r\n筛选：   ",
        f"{PREFIX} paid_cny\nWHERE",
        f"{PREFIX} paid_cny\n条件：\n筛选：",
        f"{PREFIX} paid_cny\n；条件：",
        f"{PREFIX} paid_cny\n条件：；\n筛选：",
        f"{PREFIX} paid_cny；|条件：|WHERE",
        f"{PREFIX} paid_cny WHERE ",
        f"{PREFIX} paid_cny,；{FILTER}",
        f"{PREFIX} paid_cny,，条件：{FILTER}",
        f"独立物理核查 air_dw.eligible_orders paid_cny；{FILTER}",
        f"独立物理核查 extra.{SALES} paid_cny",
    ],
)
def test_invalid_physical_request_is_rejected(question):
    assert physical_scope(question) is None


@pytest.fixture
def physical_chat(warehouse, monkeypatch):
    client, gateway, _, _ = warehouse
    gateway.tables_rows[0]["partition_column_list"] = ["day_num"]
    publish(warehouse, roles())
    state = client.app.state
    path = chat_path(client) + "/messages"
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    calls = []

    def submit(*, sql, **kwargs):
        calls.append(sql)
        return SubmitQueryResult(query_key="partition")

    def poll(**kwargs):
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE eligible_orders (paid_cny INTEGER, day_num TEXT)")
            db.execute("INSERT INTO eligible_orders VALUES (19,'2026-12-26'),(21,'2026-12-25')")
            value = db.execute(calls[-1].replace("hive.air_dw.", "")).fetchone()[0]
        return PollQueryResult(True, 1, ["amount"], [{"amount": value}], 1)

    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    gateway.submit_personal_query = submit
    gateway.poll_query_result = poll

    def ask(sql=SQL):
        seen = []
        questions = []

        def stream(req):
            questions.append(req.question)
            yield {"type": "ready"}
            context = yield {"type": "search"}
            seen.append(context)
            yield {"type": "sql", "sql": sql}
            yield {"type": "completed"}

        state.chat_sandbox.stream = stream
        body = dict(BODY, content=QUESTION, dialect="Doris", client_request_id=secrets.token_hex(8))
        frames = events(client.post(path, json=body))
        assert questions == [QUESTION]
        assert seen and seen[0].get("can_generate_sql"), frames
        return path + "/" + frames[0]["message_id"], frames, seen[0]

    return ask, calls


def test_partitioned_physical_check_through_owner_confirmation_and_export(warehouse, physical_chat):
    client, _, factory, _ = warehouse
    ask, calls = physical_chat
    base, frames, context = ask()
    assert context["b_zone_tables"] == [{"table_fqn": SALES}]
    table = context["sql_context"]["physical_check"]
    assert table["partition_columns"] == ["day_num"]
    assert sorted(c["name"] for c in table["columns"]) == ["day_num", "paid_cny"]
    summary, body = plan(frames)
    assert summary["request_type"] == "physical_check" and not summary["target_refs"]
    assert summary["physical_scope"] == dict(table=SALES, columns=["day_num", "paid_cny"])
    assert summary["partitions"] == [FILTER] and calls == []
    key = data(client.post(base + "/execute-query", json=body))["query_exec_id"]
    with factory() as db:
        job = db.get(Execution, key).job_id
    state = client.app.state
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    assert len(calls) == 1
    out = client.get(f"/api/v1/chat/queries/{key}/export?format=json")
    assert out.json() == {"notice": NOTICE, "rows": [{"amount": "19"}]}


def test_filter_does_not_relax_column_alias_or_partition_checks(physical_chat):
    ask, calls = physical_chat
    scope_error = "请仅核查本人指定的物理表列，不得另命名结果"
    for sql, reason in [
        (SQL + " AND order_no = '1'", scope_error),
        (SQL.replace(" FROM", " AS GMV FROM"), scope_error),
        (f"SELECT day_num, paid_cny FROM {SALES}", "缺少 day_num 的有效 WHERE 分区过滤"),
        (f"SELECT day_num FROM {SALES} WHERE {FILTER}", scope_error),
    ]:
        _, frames, _ = ask(sql)
        assert any(reason in f.get("delta", "") for f in frames), frames
        assert not any("plan_summary" in f for f in frames)
    assert calls == []


def test_changed_filter_invalidates_same_turn_confirmation(warehouse, physical_chat):
    client, _, factory, _ = warehouse
    ask, calls = physical_chat
    base, frames, _ = ask()
    summary, body = plan(frames)
    with factory.begin() as db:
        slot = db.scalars(select(QueryPlan)).one()
        run = db.scalars(select(ChatRun)).one()
        assert purpose(db, slot)["origin_digest"] == summary["origin_digest"]
        run.content = QUESTION.replace("2026-12-26", "2026-12-25")
        changed = purpose(db, slot)
        assert changed["physical_scope"] == summary["physical_scope"]
        assert changed["origin_digest"] != summary["origin_digest"]
    assert client.post(base + "/execute-query", json=body).status_code == 409
    with factory() as db:
        assert db.scalar(select(Execution)) is None
    assert calls == []


def test_external_mcp_search_knowledge_keeps_legacy_physical_scope(warehouse, monkeypatch):
    client, gateway, factory, _ = warehouse
    gateway.tables_rows[0]["partition_column_list"] = ["day_num"]
    publish(warehouse, roles())
    seen = []
    real_search = evidence.ranking.search

    def spy_search(*args, **kwargs):
        request = args[4]
        seen.append((request.query, list(request.zones)))
        return real_search(*args, **kwargs)

    monkeypatch.setattr(evidence.ranking, "search", spy_search)
    with factory() as db:
        user_id = db.get(Project, "proj_dw").created_by
    filter_query = f"{PREFIX} paid_cny；{FILTER}"
    c_zone_query = f"{PREFIX} paid_cny；GMV"

    # External MCP SA session: allow_filters=False keeps zones=["C"] and legacy remember/assess
    # behavior (neither B-only override nor "无法核验所请求的物理表列" block).
    mcp_ctx = SimpleNamespace(
        project_id="proj_dw",
        user_id=user_id,
        sa_id="sa_ext_1",
        release_id=None,
        backend=None,
        evidence={},
        decision=None,
        active_clarification=None,
    )
    mcp_actor = SimpleNamespace(project_type="warehouse", sa_id="sa_ext_1")
    c_result, _ = evidence.search(
        client.app.state, mcp_actor, mcp_ctx, dict(query=c_zone_query, zones=["C"])
    )
    assert seen == [(c_zone_query, ["C"])]
    assert any(hit["entity_ref"] == GMV for hit in c_result["c_zone_hits"])
    extra = clarifications.remember(client.app.state, mcp_ctx, c_result, "warehouse", c_zone_query)
    assert "无法核验所请求的物理表列" not in extra
    assert not mcp_ctx.decision["blocked"]
    assert mcp_ctx.decision["selected_refs"] == [GMV]
    assert mcp_ctx.decision["can_generate_sql"]

    # Also confirm filter_query on SA with zones=["C"] does not hit the physical-scope block.
    mcp_ctx.decision = None
    f_result, _ = evidence.search(
        client.app.state, mcp_actor, mcp_ctx, dict(query=filter_query, zones=["C"])
    )
    assert seen[-1] == (filter_query, ["C"])
    extra_filter = clarifications.remember(
        client.app.state, mcp_ctx, f_result, "warehouse", filter_query
    )
    assert extra_filter != "无法核验所请求的物理表列。"

    # Web chat search (no sa_id): allow_filters=True resolves physical scope in search & assess.
    web_ctx = SimpleNamespace(
        project_id="proj_dw",
        user_id=user_id,
        release_id=None,
        backend=None,
        evidence={},
    )
    web_actor = SimpleNamespace(project_type="warehouse")
    result, _ = evidence.search(
        client.app.state, web_actor, web_ctx, dict(query=filter_query, zones=["B", "C"])
    )
    assert seen[-1] == (SALES, ["B"])
    assert [t["table_fqn"] for t in result["b_zone_tables"]] == [SALES]
    web_decision = choices.assess(client.app.state, web_ctx, result, "warehouse", filter_query)
    assert web_decision.can_generate_sql and web_decision.reason is None
