"""MCP cards are issued from this session's results, resolved only by the signed-in owner."""

import pytest
from test_agent_runners_and_probes import _seed_user
from test_build_incremental import execute, submit
from test_document_snapshots import kb as kb
from test_document_snapshots import publish_version
from test_project_mcp import ACCOUNTS, account, call, initialize
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError

ROOT = "/api/v1/chat/clarifications"


def resolve(client, project, card, key, **kwargs):
    return client.post(
        f"{ROOT}/{card['clarification_id']}/resolve",
        params={"project_id": project},
        json=dict(selected_option_key=key, expected_revision=card["revision"]),
        **kwargs,
    )


def test_only_live_owner_can_resolve_and_replay_published_lines(kb):
    client, settings = kb
    doc = publish_version(client, settings, "\n另一口径包含测试订单。")
    execute(client, submit(client, "full"))
    auth, sa = account(client)
    h = initialize(client, auth)
    options = [
        dict(
            key=str(i),
            title="订单",
            description="不可信描述",
            evidence_ref=f"quick_base/orders.md#L{i}",
        )
        for i in (2, 3)
    ]

    def ask(headers=h, choices=options):
        return call(
            client, headers, "request_clarification", question="选用哪个订单定义？", options=choices
        )

    assert ask()["isError"]
    assert not call(client, h, query="订单")["isError"]
    assert ask(initialize(client, auth))["isError"]
    for malformed in (
        [options[0]],
        options * 3,
        options[:1] * 2,
        [options[0], dict(options[1], selected_refs=["binding:foo"])],
        [options[0], dict(options[1], evidence_ref="quick_base/orders.md#L999")],
    ):
        assert ask(choices=malformed)["isError"]
    result = ask()
    assert not result["isError"], result
    card = result["structuredContent"]
    assert card["selected_option_key"] is None
    assert ask()["structuredContent"] == card
    url = ROOT + "?project_id=proj_kb"
    assert client.get(url).json()["data"] == [card]
    assert "不可信描述" not in str(card) and "另一口径包含测试订单" in str(card)
    peer = _seed_user(settings, user_id="peer", username="peer", role_id="admin")
    assert client.get(url, headers=peer).json()["data"] == []
    assert resolve(client, "proj_kb", card, "2", headers=peer).status_code == 404
    assert resolve(client, "proj_kb", card, "2", headers=auth).status_code == 401
    assert resolve(client, "proj_kb", card, "x").status_code == 422
    assert not resolve(client, "other", card, "2").is_success
    chosen = resolve(client, "proj_kb", card, "2").json()["data"]
    assert chosen["selected_option_key"] == "2" and chosen["revision"] == card["revision"] + 1
    assert resolve(client, "proj_kb", card, "2").json()["data"] == chosen
    future = dict(chosen, revision=chosen["revision"] + 1)
    assert resolve(client, "proj_kb", future, "2").status_code == 409
    assert resolve(client, "proj_kb", card, "3").status_code == 409
    assert ask()["structuredContent"] == chosen
    from test_document_snapshots import ZONE

    flags = f"{ZONE}/documents/{doc['doc_id']}/flags"
    assert client.patch(flags, json={"is_deprecated": True}).is_success
    assert client.get(url).json()["data"] == []
    assert not resolve(client, "proj_kb", chosen, "3").is_success
    assert ask()["isError"]
    assert client.delete(ACCOUNTS + "/" + sa).is_success
    assert client.get(url).json()["data"] == []
    assert not resolve(client, "proj_kb", chosen, "3").is_success


def test_warehouse_requires_the_selected_binding_and_invalidates_the_old_plan(warehouse):
    from test_build_sources import prepare_warehouse
    from test_join_proofs import release
    from test_query_mapping import PERIOD, SALES

    from semantica_agent.modules.query.plans import QueryPlan, recheck

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    release(warehouse)
    url = "/mcp/proj_dw"
    h = initialize(client, account(client, project="proj_dw")[0], url)

    assert not call(client, h, url=url, query=SALES, zones=["B", "C"])["isError"]

    def validate(field):
        sql = f"SELECT {field} FROM {SALES} WHERE {PERIOD}"
        return call(client, h, "validate_sql", url, sql=sql, dialect="Doris")

    def plan():
        with factory() as db:
            result = db.query(QueryPlan).one()
            db.expunge(result)
            return result

    first = "plating_carrier"
    second = "main_carrier"
    assert validate(first)["structuredContent"]["valid"]
    old = plan()
    hits = call(client, h, url=url, query="承运人", zones=["C"], top_k=1)["structuredContent"]
    options = [
        dict(
            key=i["column"],
            title="客户端标题",
            description="客户端描述",
            evidence_ref=i["entity_ref"],
        )
        for i in hits["ambiguity_candidates"][0]["candidates"]
    ]
    assert {i["key"] for i in options} == {first, second}

    def ask(choices=options, question="如何选择承运人"):
        return call(client, h, "request_clarification", url, question=question, options=choices)

    assert ask([options[0], dict(options[1], evidence_ref=options[0]["evidence_ref"])])["isError"]
    card = ask()["structuredContent"]
    assert "客户端描述" not in str(card) and "selected_refs" not in str(card)
    assert validate(first)["isError"]
    with pytest.raises(AppError):
        recheck(client.app.state, old)
    chosen = resolve(client, "proj_dw", card, first).json()["data"]
    assert not validate(second)["structuredContent"]["valid"]
    assert not validate(f"{first}, {second}")["structuredContent"]["valid"]
    assert validate(first)["structuredContent"]["valid"]
    selected = plan()
    assert recheck(client.app.state, selected)["valid"]
    assert ask()["structuredContent"] == chosen

    def search(query):
        assert not call(client, h, url=url, query=query, zones=["C"], top_k=1)["isError"]

    search("承运人")
    assert ask()["structuredContent"] == chosen
    assert recheck(client.app.state, selected)["valid"]
    search("主飞承运人")
    with pytest.raises(AppError):
        recheck(client.app.state, selected)
    assert client.get(ROOT + "?project_id=proj_dw").json()["data"] == []
    assert not resolve(client, "proj_dw", chosen, second).is_success
    assert not validate(first)["structuredContent"]["valid"]
    assert validate(second)["structuredContent"]["valid"]
    search("承运人")
    reopened = ask()["structuredContent"]
    assert (
        reopened["clarification_id"] != card["clarification_id"]
        and not reopened["selected_option_key"]
    )
    assert validate(first)["isError"]
    chosen = resolve(client, "proj_dw", reopened, first).json()["data"]
    assert validate(first)["structuredContent"]["valid"]
    selected = plan()
    assert resolve(client, "proj_dw", chosen, second).is_success
    with pytest.raises(AppError):
        recheck(client.app.state, selected)
    assert not validate(first)["structuredContent"]["valid"]
    assert validate(second)["structuredContent"]["valid"]
    from test_feedback import GAP

    replacement = ask(question="本次客票按哪种承运人归属？")["structuredContent"]
    assert resolve(client, "proj_dw", replacement, first).is_success
    assert ask()["isError"]
    assert validate(first)["structuredContent"]["valid"]
    approved_plan = plan()
    receipt = call(client, h, "report_knowledge_gap", url, **GAP)["structuredContent"]
    assert call(client, h, "report_knowledge_gap", url, **GAP)["structuredContent"] == receipt
    assert validate(second)["isError"]
    with pytest.raises(AppError):
        recheck(client.app.state, approved_plan)


def test_parallel_replay_creates_one_card_and_resolves_one_revision(kb):
    client, settings = kb
    publish_version(client, settings, "\n另一口径包含测试订单。")
    execute(client, submit(client, "full"))
    h = initialize(client, account(client)[0])
    assert not call(client, h, query="订单")["isError"]
    options = [
        dict(
            key=str(i), title="定义", description="定义", evidence_ref=f"quick_base/orders.md#L{i}"
        )
        for i in (2, 3)
    ]
    check_parallel_replay(client, "proj_kb", h, options)


def check_parallel_replay(client, pid, h, options):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    url = "/mcp/" + pid
    barrier = Barrier(2, timeout=15)

    def issue(_):
        barrier.wait()
        result = call(
            client, h, "request_clarification", url, question="选用哪个口径？", options=options
        )
        assert not result["isError"], result
        return result["structuredContent"]

    def choose(_):
        barrier.wait()
        result = resolve(client, pid, first, options[0]["key"])
        assert result.is_success, result.text
        return result.json()["data"]

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(issue, [1, 2])
        assert first == second
        selected, replay = pool.map(choose, [1, 2])
        assert selected == replay and selected["revision"] == 1
    assert client.get(ROOT + "?project_id=" + pid).json()["data"] == [selected]
