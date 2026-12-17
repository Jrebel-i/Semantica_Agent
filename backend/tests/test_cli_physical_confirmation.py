"""CLI physical checks require two independent owner actions before a DTB submission."""

from datetime import timedelta

import pytest
from native_adp_helpers import data
from native_search_helpers import SALES
from sqlalchemy import select
from test_agent_runners_and_probes import _seed_user
from test_cli_execution import PID, PLANS
from test_mcp_metadata import URL, search_warehouse
from test_native_scoped_metrics import SELECT
from test_project_mcp import ACCOUNTS, account, call, rpc
from test_query_business_target import cli_query, publish
from test_query_business_target import queries as queries
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.query.plans import QueryPlan
from semantica_agent.modules.workspace.models import McpServiceAccount

PURPOSES = "/api/v1/chat/physical-requests"
ARGS = dict(sql=SELECT, dialect="Doris")


def items(client, path=PURPOSES, **kwargs):
    return data(client.get(path + PID, **kwargs))["items"]


def decide(client, card, action="declare", **kwargs):
    return client.post(
        f"{PURPOSES}/{card['request_id']}/{action}{PID}",
        json={"sha256": card["sql_sha256"]},
        **kwargs,
    )


def approve(client, plan, **kwargs):
    return client.post(
        f"{PLANS}/{plan['plan_id']}/confirm{PID}",
        json={"version": plan["plan_id"], "sha256": plan["plan_summary"]["sha256"]},
        **kwargs,
    )


def test_owner_resumes_both_steps_and_replays_one_execution(warehouse, queries):
    client = warehouse[0]
    _, calls, _ = queries
    publish(warehouse)
    cli = cli_query(client, SALES)
    checked = cli("validate_sql", **ARGS)["structuredContent"]
    assert checked["valid"] and "plan_summary" not in checked and not items(client, PLANS)
    assert "physical_request_id" in checked, checked
    (card,) = items(client)
    assert card["request_id"] == checked["physical_request_id"]
    assert card["project_id"] == "proj_dw" and card["sa_id"] and card["sa_name"] == "purpose"
    assert card["sql"] == checked["normalized_sql"] and card["dialect"] == "Doris"
    assert card["scope"] == [dict(table=SALES, columns=["paid_cny"])]
    assert cli("execute_query", **ARGS)["isError"] and calls == []
    assert items(client) == [card]
    plan = data(decide(client, card))
    assert plan["physical_request_id"] == card["request_id"]
    assert plan["plan_summary"]["physical_scope"] == card["scope"]
    assert not plan["confirmed"] and plan["plan_summary"]["request_type"] == "physical_check"
    assert not items(client) and items(client, PLANS) == [plan]
    assert cli("execute_query", **ARGS)["isError"] and calls == []
    assert data(approve(client, plan))["confirmed"] and calls == []
    result = cli("execute_query", **ARGS)["structuredContent"]
    assert result["request_type"] == "physical_check" and not result["target_refs"]
    assert "未核验业务口径" in result["notice"]
    assert (
        cli("execute_query", **ARGS)["structuredContent"]["query_exec_id"]
        == result["query_exec_id"]
    )
    assert calls == [card["sql"]]
    with warehouse[2]() as db:
        assert db.scalars(select(Execution)).one().query_exec_id == result["query_exec_id"]


def start(client, suffix="owner"):
    issued = data(
        client.post(
            ACCOUNTS,
            json=dict(
                project_id="proj_dw",
                name_suffix=suffix,
                scope="knowledge_and_query",
                expires_days=30,
            ),
        )
    )
    auth = {
        "Authorization": "Bearer " + issued["client_secret"],
        "Accept": "application/json, text/event-stream",
    }
    return auth, search_warehouse(client, auth, SALES)


def request_card(client, headers):
    result = call(client, headers, "validate_sql", URL, **ARGS)["structuredContent"]
    (card,) = items(client)
    assert result["physical_request_id"] == card["request_id"] and not items(client, PLANS)
    return card


def denied(client, headers, calls, **changes):
    result = rpc(
        client,
        headers,
        "tools/call",
        dict(name="execute_query", arguments={**ARGS, **changes}),
        url=URL,
    )
    assert result.status_code in (401, 403, 404) or result.json()["result"]["isError"], result.text
    assert calls == []


def test_owner_and_original_session_only_cancel_and_forgery(warehouse, queries):
    client = warehouse[0]
    calls = queries[1]
    publish(warehouse)
    auth, h = start(client)
    peer = _seed_user(client.app.state.settings, user_id="other", username="other", role_id="admin")
    card = request_card(client, h)
    assert not items(client, headers=peer)
    for headers in (peer, h):
        for action in ("cancel", "declare"):
            assert not decide(client, card, action, headers=headers).is_success
    for forged in (dict(request_id="0" * 64), dict(sql_sha256="0" * 64)):
        assert decide(client, {**card, **forged}).status_code == 409
    path = f"{PURPOSES}/{card['request_id']}/declare"
    body = dict(sha256=card["sql_sha256"])
    assert not client.post(path + "?project_id=other", json=body).is_success
    assert client.post(path + PID, json=dict(body, sa_id="other")).status_code == 422
    assert decide(client, card, "cancel").is_success
    assert not items(client) and not decide(client, card).is_success
    denied(client, h, calls)
    next_card = request_card(client, h)
    assert next_card["request_id"] != card["request_id"] and not decide(client, card).is_success
    plan = data(decide(client, next_card))
    assert not decide(client, next_card).is_success
    assert not approve(client, plan, headers=peer).is_success
    assert not approve(client, plan, headers=h).is_success
    assert not approve(client, dict(plan, plan_id="fake")).is_success
    assert not approve(client, dict(plan, plan_summary={"sha256": "0" * 64})).is_success
    denied(client, h, calls)
    assert data(approve(client, plan))["confirmed"]
    other_auth, other = start(client, "second")
    for bad in (other, search_warehouse(client, auth, SALES), {**h, **other_auth}):
        denied(client, bad, calls)
    assert (
        call(client, h, "validate_sql", URL, **ARGS)["structuredContent"]["request_type"]
        == "unknown"
    )
    assert not approve(client, plan).is_success
    denied(client, h, calls)


def test_business_context_and_client_flags_never_offer_physical_fallback(warehouse, queries):
    client = warehouse[0]
    disable = publish(warehouse)
    _, h = start(client)
    read_only = search_warehouse(client, account(client, project="proj_dw")[0], SALES)
    assert call(client, read_only, "validate_sql", URL, **ARGS)["structuredContent"]["valid"]
    assert not items(client)
    for sql in (
        SELECT.replace(" FROM", " AS GMV FROM"),
        "DELETE FROM " + SALES,
        SELECT.replace("paid_cny", "missing"),
    ):
        call(client, h, "validate_sql", URL, sql=sql, dialect="Doris")
        assert not items(client)
    assert call(client, h, "validate_sql", URL, **ARGS, physical_check=True)["isError"]
    assert not items(client)
    card = request_card(client, h)
    for i, query in enumerate(("GMV", "查询利润率", "GMV")):
        if i == 2:
            disable()
        if i:
            _, h = start(client, "other" + str(i))
        result = call(client, h, url=URL, query=query)
        assert not result["isError"]
        if i == 2:
            assert "必要例外未落实" in str(result)
        for term in (query, SALES):
            assert not call(client, h, url=URL, query=term)["isError"]
            call(client, h, "validate_sql", URL, **ARGS)
            assert not items(client) and not items(client, PLANS)
            assert not decide(client, card).is_success
            denied(client, h, queries[1])


def test_identical_sql_on_two_sessions_is_independent_and_resolution_is_atomic(warehouse, queries):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    client = warehouse[0]
    publish(warehouse)
    auth, h = start(client)
    first = request_card(client, h)
    other = search_warehouse(client, auth, SALES)
    checked = call(client, other, "validate_sql", URL, **ARGS)["structuredContent"]
    assert checked["physical_request_id"] != first["request_id"]
    assert len(items(client)) == 2
    barrier = Barrier(2, timeout=15)

    def resolve(action):
        barrier.wait()
        return decide(client, first, action).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(resolve, ["declare", "cancel"]))
    assert sorted(statuses) == [200, 409]
    assert [r["request_id"] for r in items(client)] == [checked["physical_request_id"]]
    assert len(items(client, PLANS)) == int(statuses[0] == 200)
    denied(client, h, queries[1])
    denied(client, other, queries[1])


def test_ambiguous_metric_cannot_switch_to_physical_by_table_search(warehouse, queries):
    from native_query_helpers import ambiguous

    client = warehouse[0]
    ambiguous(warehouse)
    _, h = start(client)
    result = call(client, h, url=URL, query="GMV", zones=["C"], top_k=1)["structuredContent"]
    assert result["ambiguity_candidates"]
    assert call(client, h, "validate_sql", URL, **ARGS)["isError"]
    assert not call(client, h, url=URL, query=SALES, zones=["B", "C"])["isError"]
    assert call(client, h, "validate_sql", URL, **ARGS)["structuredContent"]["valid"]
    assert not items(client) and not items(client, PLANS)
    denied(client, h, queries[1])


def test_declaration_rechecks_current_field_mapping(warehouse, queries):
    from semantica_agent.modules.builds.models import Build, RuntimeDisable

    client, _, factory, _ = warehouse
    publish(warehouse)
    _, h = start(client)
    card = request_card(client, h)
    with factory.begin() as db:
        job = db.scalar(select(Build.job_id).where(Build.release_id == card["release_id"]))
        db.add(
            RuntimeDisable(
                project_id="proj_dw",
                ref="table:" + SALES,
                reasons='["withdrawn"]',
                source_job_id=job,
            )
        )
    assert decide(client, card).status_code == 409
    assert not items(client, PLANS)
    denied(client, h, queries[1])


def test_new_session_after_disabled_metric_needs_fresh_scope_and_two_steps(warehouse, queries):
    client = warehouse[0]
    disable = publish(warehouse)
    disable()
    auth, h = start(client)
    assert "必要例外未落实" in str(call(client, h, url=URL, query="GMV"))
    assert call(client, h, "validate_sql", URL, **ARGS)["isError"]
    assert not items(client)
    other = search_warehouse(client, auth, SALES)
    args = dict(
        sql=f"select sum(paid_cny) from {SALES} where order_no is not null", dialect="Presto"
    )
    checked = call(client, other, "validate_sql", URL, **args)["structuredContent"]
    assert checked["valid"] and "plan_summary" not in checked
    (card,) = items(client)
    assert card["scope"] == [dict(table=SALES, columns=["order_no", "paid_cny"])]
    assert card["dialect"] == "Presto" and card["sql"] == checked["normalized_sql"]
    denied(client, other, queries[1], **args)
    plan = data(decide(client, card))
    assert plan["plan_summary"]["physical_scope"] == card["scope"] and not plan["confirmed"]
    denied(client, other, queries[1], **args)
    assert data(approve(client, plan))["confirmed"]
    denied(client, h, queries[1], **args)


def test_changed_sql_or_dialect_consumes_even_unconfirmed_request(warehouse, queries):
    client = warehouse[0]
    publish(warehouse)
    _, h = start(client)
    for change in (dict(sql=SELECT + " LIMIT 1"), dict(dialect="Presto")):
        for stage in ("pending", "declared", "approved"):
            card = request_card(client, h)
            if stage != "pending":
                plan = data(decide(client, card))
                if stage == "approved":
                    assert data(approve(client, plan))["confirmed"]
            denied(client, h, queries[1], **change)
            denied(client, h, queries[1])
            assert not items(client) and not items(client, PLANS)
            assert not decide(client, card).is_success


@pytest.mark.parametrize(
    "change",
    ["sa", "expired_sa", "scope", "login", "permission", "expiry", "release", "rollback", "tamper"],
)
def test_revocation_and_drift_fence_both_steps(warehouse, queries, change):
    from native_adp_helpers import build_release
    from test_build_diff import _next

    from semantica_agent.modules.builds.models import Rollback
    from semantica_agent.modules.iam.models import AuthSession, IamRole

    client, _, factory, _ = warehouse
    publish(warehouse)
    _, h = start(client)
    card = request_card(client, h)
    plan = data(decide(client, card))
    assert data(approve(client, plan))["confirmed"]
    if change == "sa":
        assert client.delete(ACCOUNTS + "/" + card["sa_id"]).is_success
    elif change == "release":
        _next(warehouse)
        assert build_release(client) != card["release_id"]
    else:
        with factory.begin() as db:
            p = db.scalar(select(QueryPlan))
            sa = db.get(McpServiceAccount, card["sa_id"])
            if change == "expired_sa":
                sa.expires_at = _utc_now() - timedelta(seconds=5)
            elif change == "scope":
                sa.scope = "knowledge_read"
            elif change == "permission":
                db.get(IamRole, "admin").permissions_json = "[]"
            elif change == "login":
                db.get(AuthSession, p.cli_request["login_id"]).revoked_at = _utc_now()
            elif change == "expiry":
                p.validation = dict(p.validation, expires_at=1)
            elif change == "tamper":
                p.cli_request = dict(
                    p.cli_request, physical=dict(p.cli_request["physical"], scope=[])
                )
            elif change == "rollback":
                db.add(
                    Rollback(
                        rollback_id="back",
                        project_id=p.project_id,
                        previous=p.release_id,
                        target=p.release_id,
                        user_id=p.user_id,
                        created_at=_utc_now(),
                    )
                )
    assert not decide(client, card).is_success and not approve(client, plan).is_success
    denied(client, h, queries[1])
    denied(client, h, queries[1])
    with factory() as db:
        assert db.scalar(select(Execution)) is None


def test_pending_expiry_and_sa_recheck_during_declaration(warehouse, queries, monkeypatch):
    from semantica_agent.modules.query import cli_physical, plans

    client, _, factory, _ = warehouse
    publish(warehouse)
    _, h = start(client)
    card = request_card(client, h)
    with monkeypatch.context() as patch:
        patch.setattr(cli_physical, "_utc_now", lambda: _utc_now() + timedelta(minutes=16))
        assert not items(client) and decide(client, card).status_code == 409
        denied(client, h, queries[1])
    evaluate = plans.evaluate

    def revoke(*args, **kwargs):
        result = evaluate(*args, **kwargs)
        with factory.begin() as db:
            db.get(McpServiceAccount, card["sa_id"]).revoked_at = _utc_now()
        return result

    monkeypatch.setattr(plans, "evaluate", revoke)
    assert decide(client, card).status_code == 409
    assert not items(client, PLANS)
    denied(client, h, queries[1])


@pytest.mark.parametrize("revoke_kind", ["sa", "login"])
def test_final_submit_locks_and_blocks_sa_or_login_revocation(
    warehouse, queries, monkeypatch, revoke_kind
):
    from semantica_agent.modules.iam.models import AuthSession
    from semantica_agent.modules.query import worker as query_worker

    client, _, factory, _ = warehouse
    _, calls, _ = queries
    publish(warehouse)
    cli = cli_query(client, SALES)
    cli("validate_sql", **ARGS)
    (card,) = items(client)
    plan = data(decide(client, card))
    assert data(approve(client, plan))["confirmed"]

    orig_bounded = query_worker._bounded

    def revoke_before_final_lock(gateway, seconds):
        with factory.begin() as db:
            if revoke_kind == "sa":
                db.get(McpServiceAccount, card["sa_id"]).revoked_at = _utc_now()
            else:
                for sess in db.scalars(select(AuthSession)):
                    sess.revoked_at = _utc_now()
        return orig_bounded(gateway, seconds)

    monkeypatch.setattr(query_worker, "_bounded", revoke_before_final_lock)
    res = cli("execute_query", **ARGS)
    assert res["isError"]
    assert calls == []
    with factory() as db:
        row = db.scalar(select(Execution))
        assert row and row.status == "failed" and row.error_code == "QUERY_PLAN_STALE"
