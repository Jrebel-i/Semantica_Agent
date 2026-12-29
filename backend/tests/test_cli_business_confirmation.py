"""D3 owner purpose and execution are separate, session-bound decisions."""

import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier, Event

import pytest
from native_adp_helpers import build_release, data
from native_search_helpers import SALES
from sqlalchemy import select
from test_agent_runners_and_probes import _seed_user
from test_cli_physical_confirmation import ARGS, PID, PLANS, approve, items
from test_document_snapshots import kb as kb
from test_mcp_metadata import URL, search_warehouse
from test_native_knowledge_topics import sources as sources
from test_native_scenarios_pending import GMV
from test_postgres_projects import pg as pg
from test_project_mcp import account, call
from test_query_business_target import cli_query, publish
from test_query_business_target import queries as queries
from test_zone_b_publication import warehouse as warehouse
from warehouse_build_helpers import _next

from semantica_agent.modules.iam.models import AuthAuditLog, IamRole
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.query import cli_business
from semantica_agent.modules.query.plans import QueryPlan
from semantica_agent.modules.workspace.models import McpServiceAccount

BUSINESS = "/api/v1/chat/business-requests"
SUMMARY = "/api/v1/chat/cli-tasks/summary"


def decide(client, card, action="confirm", **kwargs):
    return client.post(
        f"{BUSINESS}/{card['request_id']}/{action}{PID}", json={"sha256": card["sha256"]}, **kwargs
    )


def summary(client, **kwargs):
    response = client.get(SUMMARY + PID, **kwargs)
    result = data(response)
    assert response.headers["cache-control"] == "no-store"
    assert set(result) == {"project_id", "as_of", "counts", "total", "next_expiry_at"}
    assert result["project_id"] == "proj_dw" and result["total"] == sum(result["counts"].values())
    return result


def test_owner_confirms_purpose_then_exact_plan_before_one_submission(warehouse, queries):
    client, _, factory, _ = warehouse
    calls = queries[1]
    publish(warehouse)
    cli = cli_query(client, "GMV")
    checked = cli("validate_sql", **ARGS)["structuredContent"]
    assert (
        checked["valid"]
        and checked["request_type"] == "unknown"
        and checked["target_refs"] == [GMV]
    )
    assert (
        not {
            "business_request_id",
            "purpose_required",
            "action_url",
            "physical_request_id",
            "plan_summary",
        }
        & checked.keys()
    )
    assert "顶栏铃铛" in checked["reason"]
    with factory() as db:
        slot = db.scalar(select(QueryPlan))
        assert slot.validation is None and slot.cli_request["kind"] == "business_purpose"
        assert not {"approval", "credential"} & slot.cli_request.keys()
    assert cli("execute_query", **ARGS)["isError"] and calls == []
    (card,) = items(client, BUSINESS)
    assert card["metric_name"] == "机票成交金额" and card["definition"] and card["formula"]
    assert 0 < card["expires_at"] - datetime.fromisoformat(card["created_at"]).timestamp() <= 900
    assert summary(client)["counts"]["metric_purpose"] == 1
    plan = data(decide(client, card))
    assert not plan["confirmed"] and items(client, PLANS) == [plan] and not items(client, BUSINESS)
    assert plan["plan_summary"]["expires_at"] <= card["expires_at"]
    assert cli("execute_query", **ARGS)["isError"] and calls == []
    assert summary(client)["counts"] == dict(
        clarification=0, metric_purpose=0, physical_request=0, query_plan=1
    )
    assert data(approve(client, plan))["confirmed"] and calls == []
    assert summary(client)["total"] == 0
    result = cli("execute_query", **ARGS)["structuredContent"]
    assert result["target_refs"] == [GMV] and result["request_type"] == "business_metric"
    assert cli("execute_query", **ARGS)["structuredContent"] == result and calls == [plan["sql"]]
    with factory() as db:
        assert db.scalar(
            select(AuthAuditLog).where(AuthAuditLog.action == "cli_business_purpose_confirm")
        )


def test_only_web_owner_can_decide_and_cancellation_cannot_change_purpose(warehouse, queries):
    client = warehouse[0]
    publish(warehouse)
    auth, _ = account(client, project="proj_dw")
    reader = search_warehouse(client, auth, "GMV")
    checked = call(client, reader, "validate_sql", URL, **ARGS)["structuredContent"]
    assert checked["valid"] and "顶栏铃铛" not in checked["reason"] and not items(client, BUSINESS)
    auth, _ = account(client, "owner", "proj_dw", scope="knowledge_and_query")
    h = search_warehouse(client, auth, "GMV")
    call(client, h, "validate_sql", URL, **ARGS)
    (card,) = items(client, BUSINESS)
    peer = _seed_user(client.app.state.settings, user_id="peer", username="peer", role_id="admin")
    assert not items(client, BUSINESS, headers=peer) and not summary(client, headers=peer)["total"]
    for action in ("confirm", "cancel"):
        for headers in (peer, h):
            assert not decide(client, card, action, headers=headers).is_success
        assert decide(client, dict(card, sha256=card["sql_sha256"]), action).status_code == 409
        assert decide(client, dict(card, sha256="A" * 64), action).status_code == 422
        assert (
            client.post(
                f"{BUSINESS}/{card['request_id']}/{action}{PID}",
                json=dict(sha256=card["sha256"], sql=ARGS["sql"]),
            ).status_code
            == 422
        )
    assert decide(client, card, "cancel").is_success
    assert decide(client, card).status_code == 409
    call(client, h, url=URL, query=SALES)
    call(client, h, "validate_sql", URL, **ARGS)
    assert not items(client) and not summary(client)["total"] and not queries[1]


def test_changed_sql_and_racing_decisions_consume_once(warehouse, queries, monkeypatch):
    client = warehouse[0]
    publish(warehouse)
    cli = cli_query(client, "GMV")
    cli("validate_sql", **ARGS)
    (old,) = items(client, BUSINESS)
    assert cli("execute_query", **dict(ARGS, sql=ARGS["sql"] + " LIMIT 1"))["isError"]
    assert decide(client, old).status_code == 409
    cli("validate_sql", **ARGS)
    (card,) = items(client, BUSINESS)
    assert card["sha256"] != old["sha256"]
    barrier = Barrier(2, timeout=15)

    from semantica_agent.modules.query import cli_plans

    lock_owner = cli_plans.lock_owner

    def synchronize(*args):
        barrier.wait()
        return lock_owner(*args)

    monkeypatch.setattr(cli_plans, "lock_owner", synchronize)

    def resolve(action):
        return decide(client, card, action).status_code

    with ThreadPoolExecutor(2) as pool:
        statuses = list(pool.map(resolve, ["confirm", "cancel"]))
    assert sorted(statuses) == [200, 409]
    assert not items(client, BUSINESS) and len(items(client, PLANS)) == int(statuses[0] == 200)
    assert cli("execute_query", **ARGS)["isError"] and not queries[1]


@pytest.mark.parametrize(
    "change",
    [
        "sa",
        "permission",
        "release",
        "disable",
        "expiry",
        "grain_proof_digest",
        "dependency_digest",
        "sql",
        "kind",
        "turn_id",
    ],
)
def test_stale_purpose_never_grants_a_plan(warehouse, queries, monkeypatch, change):
    client, _, factory, _ = warehouse
    disable = publish(warehouse)
    cli = cli_query(client, "GMV")
    cli("validate_sql", **ARGS)
    (card,) = items(client, BUSINESS)
    if change == "release":
        _next(warehouse)
        assert build_release(client) != card["release_id"]
    elif change == "disable":
        disable()
    elif change == "expiry":
        from semantica_agent.modules.chat import router as chat_router

        def expired():
            return _utc_now() + timedelta(minutes=16)

        monkeypatch.setattr(cli_business, "_utc_now", expired)
        monkeypatch.setattr(chat_router, "_utc_now", expired)
    else:
        with factory.begin() as db:
            p = db.scalar(select(QueryPlan))
            if change == "sa":
                db.get(McpServiceAccount, card["sa_id"]).revoked_at = _utc_now()
            elif change == "permission":
                role = db.get(IamRole, "admin")
                original = role.permissions_json
                role.permissions_json = "[]"
                role.version += 1
            else:
                p.cli_request = {**p.cli_request, change: "0" * 64}
    if change == "permission":
        assert decide(client, card).status_code == 403
        with factory.begin() as db:
            role = db.get(IamRole, "admin")
            role.permissions_json = original
            role.version += 1
    assert not items(client, BUSINESS) and not summary(client)["total"]
    assert decide(client, card).status_code == 409 and not queries[1]
    assert not items(client, PLANS)


def test_pending_disabled_and_inexact_metrics_never_issue(warehouse, queries):
    client = warehouse[0]
    disable = publish(warehouse)
    cli = cli_query(client, "查询利润率")
    assert cli("validate_sql", **ARGS)["isError"] and not items(client, BUSINESS)
    cli("search_knowledge", query="GMV")
    for sql in (ARGS["sql"].replace("SUM", "AVG"), "DELETE FROM " + SALES):
        assert not cli("validate_sql", sql=sql, dialect="Doris")["structuredContent"]["valid"]
        assert not items(client, BUSINESS)
    disable()
    cli("search_knowledge", query="GMV")
    assert (
        cli("validate_sql", **ARGS)["isError"] and not summary(client)["total"] and not queries[1]
    )


@pytest.mark.parametrize("stage", ["purpose", "plan", "execute", "worker"])
@pytest.mark.parametrize("proof", ["grain", "live_grain", "dependency"])
def test_server_proof_drift_with_intact_purpose_seal(warehouse, queries, monkeypatch, stage, proof):
    from semantica_agent.modules.query import plans, worker
    from semantica_agent.modules.query.execution import Execution

    client, _, factory, _ = warehouse
    publish(warehouse)
    cli = cli_query(client, "GMV")
    cli("validate_sql", **ARGS)
    (card,) = items(client, BUSINESS)
    if stage != "purpose":
        plan = data(decide(client, card))
        if stage != "plan":
            assert data(approve(client, plan))["confirmed"]
    original = plans.submission_scope
    changed = []
    if proof in ("grain", "live_grain"):
        from semantica_agent.modules.query import validation

        # Isolate the dedicated grain seal even if the general digest still matches.
        dependencies = validation.dependencies

        def unchanged_dependencies(view, refs):
            original_view = dict(view)
            original_view.pop("grain_proofs", None)
            return dependencies(original_view, refs)

        monkeypatch.setattr(validation, "dependencies", unchanged_dependencies)

    def drift(*args):
        manifest = original(*args)
        if proof == "grain":
            assert plans.targets.dependencies(manifest, {GMV}) != plans.targets.dependencies(
                dict(manifest, grain_proofs=[{"changed": True}]), {GMV}
            )
            manifest["grain_proofs"] = [{"changed": True}]
        elif proof == "live_grain":
            # Mutate the real published table grain_candidates in the manifest graph.
            table_nodes = [
                n for n in manifest["graph"] if n["id"].startswith("table:")
            ]
            assert table_nodes, "published warehouse manifest must include table nodes"
            for node in table_nodes:
                node["payload"] = dict(
                    node["payload"],
                    grain_candidates=[*node["payload"].get("grain_candidates", []), "extra_grain"],
                )
        else:
            evidence = manifest["evidence"][GMV]
            evidence["sources"] = [*evidence["sources"], "review:new"]
        changed.append(True)
        return manifest

    if stage == "worker":
        bounded = worker._bounded

        def before_dispatch(*args):
            monkeypatch.setattr(plans, "submission_scope", drift)
            return bounded(*args)

        monkeypatch.setattr(worker, "_bounded", before_dispatch)
    else:
        monkeypatch.setattr(plans, "submission_scope", drift)
    if stage == "purpose":
        assert decide(client, card).status_code == 409
    elif stage == "plan":
        assert approve(client, plan).status_code == 409
    else:
        assert cli("execute_query", **ARGS)["isError"]
    assert changed and not queries[1]
    with factory() as db:
        meta = db.scalar(select(QueryPlan)).cli_request
        assert meta["purpose_sha256"] == card["sha256"] == cli_business._seal(meta)
        row = db.scalar(select(Execution))
        if stage == "worker":
            assert row and row.status == "failed" and row.error_code == "QUERY_PLAN_STALE"
        else:
            assert row is None


@pytest.mark.parametrize("stage", ["purpose_confirmed", "approved", "worker"])
def test_release_switch_invalidates_intact_purpose(warehouse, queries, monkeypatch, stage):
    from semantica_agent.modules.query import worker
    from semantica_agent.modules.query.execution import Execution

    client, _, factory, _ = warehouse
    publish(warehouse)
    cli = cli_query(client, "GMV")
    cli("validate_sql", **ARGS)
    (card,) = items(client, BUSINESS)
    plan = data(decide(client, card))
    if stage != "purpose_confirmed":
        assert data(approve(client, plan))["confirmed"]

    def switch():
        _next(warehouse)
        assert build_release(client) != card["release_id"]

    if stage == "worker":
        bounded = worker._bounded

        def switch_before_dispatch(*args):
            switch()
            return bounded(*args)

        monkeypatch.setattr(worker, "_bounded", switch_before_dispatch)
    else:
        switch()
    assert cli("execute_query", **ARGS)["isError"] and not queries[1]
    assert approve(client, plan).status_code == 409
    assert not items(client, PLANS) and not summary(client)["total"]
    with factory() as db:
        meta = db.scalar(select(QueryPlan)).cli_request
        assert meta["purpose_sha256"] == card["sha256"] == cli_business._seal(meta)
        row = db.scalar(select(Execution))
        if stage == "worker":
            assert row and row.status == "failed" and row.error_code == "QUERY_PLAN_STALE"
        else:
            assert row is None


@pytest.mark.parametrize("stage", ["purpose_confirmed", "approved", "worker"])
def test_revoke_and_restore_permission_cannot_revive_a_grant(
    warehouse, queries, monkeypatch, stage
):
    from semantica_agent.modules.query import worker
    from semantica_agent.modules.query.execution import Execution

    client, _, factory, _ = warehouse
    publish(warehouse)
    cli = cli_query(client, "GMV")
    cli("validate_sql", **ARGS)
    (card,) = items(client, BUSINESS)
    plan = data(decide(client, card))
    if stage != "purpose_confirmed":
        assert data(approve(client, plan))["confirmed"]
    with factory() as db:
        permissions = db.get(IamRole, "admin").permissions_json

    def set_permissions(value):
        with factory.begin() as db:
            role = db.get(IamRole, "admin")
            role.permissions_json = value
            role.version += 1

    if stage == "worker":
        bounded = worker._bounded

        def revoke(*args):
            set_permissions("[]")
            return bounded(*args)

        monkeypatch.setattr(worker, "_bounded", revoke)
        assert cli("execute_query", **ARGS)["isError"]
        with factory() as db:
            assert db.scalar(select(Execution)).status == "failed"
    else:
        set_permissions("[]")
    assert approve(client, plan).status_code == 403
    set_permissions(permissions)
    assert approve(client, plan).status_code == 409
    assert cli("execute_query", **ARGS)["isError"] and not queries[1]


def test_gap_waiting_for_project_cannot_erase_next_turn(warehouse, queries, monkeypatch):
    from sqlalchemy.orm import Session
    from test_feedback import GAP

    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.mcp.models import McpSession
    from semantica_agent.modules.projects.models import Project

    client, _, factory, _ = warehouse
    publish(warehouse)
    cli = cli_query(client, SALES)
    with factory() as db:
        before = db.scalar(select(McpSession))
    waiting, resume = Event(), Event()
    get = Session.get

    def wait(self, model, *args, **kwargs):
        if model is Project and kwargs.get("with_for_update") and not waiting.is_set():
            waiting.set()
            assert resume.wait(20)
        return get(self, model, *args, **kwargs)

    monkeypatch.setattr(Session, "get", wait)
    with ThreadPoolExecutor(1) as pool:
        gap = pool.submit(cli, "report_knowledge_gap", **GAP)
        try:
            assert waiting.wait(15)
            assert not cli("search_knowledge", query="GMV")["isError"]
            assert cli("validate_sql", **ARGS)["structuredContent"]["valid"]
            (card,) = items(client, BUSINESS)
        finally:
            resume.set()
        assert "MCP_SESSION_CHANGED" in str(gap.result())
    with factory() as db:
        after = db.get(McpSession, before.session_hash)
        assert after.release_id == before.release_id
        assert after.decision["turn_id"] != before.decision["turn_id"]
        assert not db.scalar(select(Feedback))
    assert items(client, BUSINESS) == [card] and not queries[1]


def test_summary_uses_one_clock_and_does_not_reparse_live_sql(warehouse, queries, monkeypatch):
    from semantica_agent.modules.chat import router as chat_router
    from semantica_agent.modules.query import cli_physical, cli_plans, plans

    client = warehouse[0]
    publish(warehouse)
    cli = cli_query(client, "GMV")
    cli("validate_sql", **ARGS)
    (card,) = items(client, BUSINESS)
    token, _ = account(client, "other", "proj_dw", scope="knowledge_and_query")
    for _ in range(2):
        h = search_warehouse(client, token, SALES)
        call(client, h, "validate_sql", URL, **ARGS)
    from test_cli_physical_confirmation import decide as declare

    first, second = items(client)
    plan = data(declare(client, first))
    deadline = min(card["expires_at"], second["expires_at"], plan["plan_summary"]["expires_at"])
    instant = datetime.fromtimestamp(deadline, tz=_utc_now().tzinfo)
    for module in (cli_business, cli_physical, cli_plans, plans):
        monkeypatch.setattr(module, "_utc_now", lambda: instant + timedelta(hours=1))
    monkeypatch.setattr(plans, "validate", lambda *a, **kw: pytest.fail("poll parsed SQL"))
    monkeypatch.setattr(chat_router, "_utc_now", lambda: instant - timedelta(microseconds=1))
    assert summary(client)["total"] == 3
    monkeypatch.setattr(chat_router, "_utc_now", lambda: instant)
    assert summary(client)["total"] == sum(
        ts > deadline
        for ts in (card["expires_at"], second["expires_at"], plan["plan_summary"]["expires_at"])
    )
    assert not queries[1]


def test_summary_drops_disabled_clarification(warehouse, queries, monkeypatch):
    from native_query_helpers import OTHER, TOTAL
    from test_native_scoped_metrics import approved_pair

    from semantica_agent.modules.builds.models import Build, RuntimeDisable
    from semantica_agent.modules.chat import router as chat_router
    from semantica_agent.modules.mcp.models import McpSession

    client, _, factory, _ = warehouse
    approved_pair(warehouse)
    auth, _ = account(client, project="proj_dw")
    for _ in range(2):
        h = search_warehouse(client, auth, "GMV")
        options = [dict(key=r, title=r, description=r, evidence_ref=r) for r in (GMV, OTHER, TOTAL)]
        assert not call(
            client, h, "request_clarification", URL, question="选择成交金额", options=options
        )["isError"]
    url = "/api/v1/chat/clarifications" + PID
    reads = []
    snapshot = chat_router._snapshot_view

    def count_reads(db, settings, project, release_id, **kwargs):
        reads.append(release_id)
        return snapshot(db, settings, project, release_id, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(chat_router, "_snapshot_view", count_reads)
        assert summary(client)["counts"]["clarification"] == 2
        assert len(reads) == 1
    assert len(data(client.get(url))) == 2
    with factory.begin() as db:
        ctx = db.scalar(select(McpSession))
        ctx.evidence = {ref: item for ref, item in ctx.evidence.items() if ref != GMV}
    assert summary(client)["counts"]["clarification"] == len(data(client.get(url))) == 1
    with factory.begin() as db:
        job = db.scalar(select(Build.job_id).where(Build.stage == "published"))
        db.add(RuntimeDisable(project_id="proj_dw", ref=GMV, reasons='["停用"]', source_job_id=job))
    assert not data(client.get(url)) and not summary(client)["total"] and not queries[1]


def test_knowledge_only_summary_drops_withdrawn_document(kb):
    from test_build_incremental import execute, submit
    from test_document_snapshots import ZONE, publish_version
    from test_project_mcp import initialize

    client, settings = kb
    doc = publish_version(client, settings, "\n另一口径包含测试订单。")
    execute(client, submit(client, "full"))
    auth, _ = account(client)
    h = initialize(client, auth)
    assert not call(client, h, query="订单")["isError"]
    options = [
        dict(
            key=str(i), title="订单", description="定义", evidence_ref=f"quick_base/orders.md#L{i}"
        )
        for i in (2, 3)
    ]
    assert not call(client, h, "request_clarification", question="选择订单定义", options=options)[
        "isError"
    ]
    pid = "?project_id=proj_kb"
    url = "/api/v1/chat/clarifications" + pid
    assert len(data(client.get(url))) == 1
    assert data(client.get(SUMMARY + pid))["counts"] == dict(
        clarification=1, metric_purpose=0, physical_request=0, query_plan=0
    )
    assert client.patch(
        f"{ZONE}/documents/{doc['doc_id']}/flags", json={"is_deprecated": True}
    ).is_success
    assert not data(client.get(url)) and not data(client.get(SUMMARY + pid))["total"]


def test_summary_persists_first_discovered_evidence_damage(warehouse, sources):
    import json

    from native_adp_helpers import JOBS
    from native_query_helpers import OTHER, TOTAL
    from test_native_knowledge_topics import REF, bind, commit, propose, topic
    from test_native_scoped_metrics import approved_pair

    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.views import read_for_search
    from semantica_agent.modules.distillation.models import DistillationRevision
    from semantica_agent.modules.jobs.models import BackgroundJob

    client, _, factory, _ = warehouse
    approved_pair(warehouse)
    span = sources("结算流程")
    prop = propose(client, [topic()], bind([span]))
    commit(client, prop)
    rid = build_release(client)
    auth, _ = account(client, project="proj_dw")
    h = search_warehouse(client, auth, "GMV")
    options = [dict(key=r, title=r, description=r, evidence_ref=r) for r in (GMV, OTHER, TOTAL)]
    clar = call(client, h, "request_clarification", URL, question="选择成交金额", options=options)
    assert not clar["isError"], clar
    assert summary(client)["counts"]["clarification"] == 1
    with factory.begin() as db:
        row = db.scalar(select(DistillationRevision).filter_by(proposal_id=prop["proposal_id"]))
        original = row.impact_summary_json
        row.impact_summary_json = json.dumps({})
    # Summary is the FIRST reader to discover evidence damage on the outer impact_snapshot session.
    summary(client)
    with factory.begin() as db:
        row = db.scalar(select(DistillationRevision).filter_by(proposal_id=prop["proposal_id"]))
        row.impact_summary_json = original
    # Even after restoring the revision record, persisted damage keeps REF blocked and reported.
    with factory() as db:
        build = db.scalar(select(Build).where(Build.release_id == rid))
        uid = db.get(BackgroundJob, build.job_id).user_id
    view = read_for_search(
        client.app.state.engine,
        client.app.state.settings,
        "proj_dw",
        uid,
        rid,
        permission="ask:chat",
    ).manifest
    assert REF not in view["topics"]
    assert data(client.get(JOBS))["impacts"][0]["causes"][0]["cause_code"] == "evidence_damaged"


def test_concurrent_identical_gap_retries_cannot_supersede_new_turn(
    warehouse, queries, monkeypatch
):
    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.mcp import router as mcp_router

    client, _, factory, _ = warehouse
    publish(warehouse)
    cli = cli_query(client, "GMV")
    gap_args = dict(
        user_question="老轮次缺口问题",
        missing_concepts=["老口径"],
        searched_scope="GMV",
    )
    entered = Barrier(3)
    release = Event()
    original_call = mcp_router.call_tool

    def paused_call(request, session, context, actor, rid, params, tool):
        if params.get("name") == "report_knowledge_gap":
            entered.wait(timeout=10)
            assert release.wait(timeout=10)
        return original_call(request, session, context, actor, rid, params, tool)

    monkeypatch.setattr(mcp_router, "call_tool", paused_call)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(cli, "report_knowledge_gap", **gap_args)
        second = pool.submit(cli, "report_knowledge_gap", **gap_args)
        # Wait until BOTH identical gap requests have read the old turn & paused before locks.
        entered.wait(timeout=10)
        monkeypatch.setattr(mcp_router, "call_tool", original_call)
        # Advance the same MCP session to a new search + validated business purpose card.
        assert not cli("search_knowledge", query="GMV")["isError"]
        assert not cli("validate_sql", **ARGS)["isError"]
        (card,) = items(client, BUSINESS)
        release.set()
        res_a = first.result(timeout=15)
        res_b = second.result(timeout=15)
    assert res_a["isError"] and "MCP_SESSION_CHANGED" in str(res_a)
    assert res_b["isError"] and "MCP_SESSION_CHANGED" in str(res_b)
    # Neither stale retry may register a gap or invalidate the new turn's business purpose card.
    assert [c["request_id"] for c in items(client, BUSINESS)] == [card["request_id"]]
    with factory() as db:
        assert not db.scalars(select(Feedback)).all()
    assert not queries[1]


def test_card_shows_effective_dialect_binding_and_segment_conditions(warehouse, queries):
    from test_native_scoped_metrics import MAPPING, MODEL, extension, roles

    docs = roles()
    metric = docs[MODEL]["datasets"][0]["metrics"][0]
    metric["expression"]["nonportable_dialects"] = [
        dict(dialect="Doris", expression="sum(pay_amount)")
    ]
    for binding in extension(docs[MAPPING])["bindings"]:
        if binding.get("role_alias") == "departure":
            binding["filter_predicate"] = "departure = 'SZX'"
    publish(warehouse, docs)
    client = warehouse[0]
    cli = cli_query(client, "GMV 安卓 机场 departure")
    sql = (
        ARGS["sql"] + " WHERE client_os = 'Android' AND departure_code = 'SZX'"
        " AND day_num BETWEEN '20260101' AND '20260131' GROUP BY departure_code"
    )
    result = cli("validate_sql", sql=sql, dialect="Doris")
    assert result["structuredContent"]["valid"], result
    (card,) = items(client, BUSINESS)
    assert card["formula"] == "sum(pay_amount)"
    assert card["selected_dimensions"] == ["departure"] and card["selected_segments"] == ["安卓"]
    assert set(card["required_filters"]) == {
        "day_num BETWEEN :start_day AND :end_day",
        "os_type = 'Android'",
        "departure = 'SZX'",
    }
    assert not queries[1]


def test_derived_metric_dependencies_do_not_count_as_direct_targets(warehouse, queries):
    from test_native_scoped_metrics import MODEL, TOTAL, derived, extension

    client = warehouse[0]
    docs = derived()
    for metric in docs[MODEL]["datasets"][0]["metrics"]:
        extension(metric)["required_filters"] = ["os_type = 'Android'"]
    publish(warehouse, docs)
    cli = cli_query(client, TOTAL)
    sql = (
        ARGS["sql"].replace(
            "SUM(paid_cny)", "ROUND((SUM(paid_cny)-SUM(cost_cny))/NULLIF(SUM(paid_cny),0),2)*100"
        )
        + " WHERE client_os = 'Android'"
    )
    checked = cli("validate_sql", sql=sql, dialect="Doris")["structuredContent"]
    assert checked["valid"] and checked["target_refs"] == [TOTAL]
    (card,) = items(client, BUSINESS)
    assert card["target_refs"] == [TOTAL]
    assert card["required_filters"] == ["os_type = 'Android'"]
    assert GMV in card["upstream_formulas"]
    cli("search_knowledge", query=TOTAL + " 和 " + GMV, top_k=1)
    multi = cli("validate_sql", sql=sql.replace(" FROM", ", SUM(paid_cny) FROM"), dialect="Doris")[
        "structuredContent"
    ]
    assert multi["valid"] and sorted(multi["target_refs"]) == sorted([TOTAL, GMV])
    assert not items(client, BUSINESS) and not queries[1]


def test_summary_counts_only_live_unselected_cards_and_unapproved_plans(warehouse, queries):
    from native_query_helpers import OTHER, TOTAL
    from test_cli_clarifications import resolve
    from test_cli_physical_confirmation import decide as declare
    from test_native_scoped_metrics import approved_pair

    client = warehouse[0]
    approved_pair(warehouse)
    token, _ = account(client, "all", "proj_dw", scope="knowledge_and_query")
    h = search_warehouse(client, token, "GMV")
    opts = [dict(key=r, title=r, description=r, evidence_ref=r) for r in (GMV, OTHER, TOTAL)]
    card = call(client, h, "request_clarification", URL, question="选择成交金额", options=opts)[
        "structuredContent"
    ]
    for _ in range(2):
        physical = search_warehouse(client, token, SALES)
        call(client, physical, "validate_sql", URL, **ARGS)
    first, second = items(client)
    plan = data(declare(client, first))
    business = search_warehouse(client, token, GMV)
    call(client, business, "validate_sql", URL, **ARGS)
    (purpose,) = items(client, BUSINESS)
    result = summary(client)
    assert result["counts"] == dict(
        clarification=1, metric_purpose=1, physical_request=1, query_plan=1
    )
    assert datetime.fromisoformat(result["next_expiry_at"]).timestamp() == min(
        purpose["expires_at"], second["expires_at"], plan["plan_summary"]["expires_at"]
    )
    assert "SELECT" not in str(result) and purpose["sha256"] not in str(result)
    data(resolve(client, "proj_dw", card, TOTAL))
    data(approve(client, plan))
    assert summary(client)["counts"] == dict(
        clarification=0, metric_purpose=1, physical_request=1, query_plan=0
    )
    assert not queries[1]


@pytest.mark.skipif(
    not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL tools"
)
def test_pg_recovery_and_old_worker_serialize_job_before_execution(pg):
    from sqlalchemy import event, text
    from sqlalchemy.orm import Session

    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import claim_job, scan_and_recover_jobs
    from semantica_agent.modules.mcp.models import McpSession
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.query import worker
    from semantica_agent.modules.query.execution import Execution

    _, engine, _, _, uid = pg
    now = _utc_now()
    pid = "wt9"
    with Session(engine) as db, db.begin():
        db.add(
            Project(
                project_id=pid,
                name=pid,
                project_type="warehouse",
                status="active",
                provision_state_json="{}",
                owner_token=pid,
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        db.add(
            McpServiceAccount(
                sa_id=pid,
                owner_user_id=uid,
                project_id=pid,
                client_id=pid,
                name_suffix=pid,
                scope="knowledge_and_query",
                required_permissions_json='["ask:chat"]',
                secret_prefix=pid,
                secret_salt=pid,
                secret_hash=pid,
                expires_at=now + timedelta(hours=1),
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        db.add(
            McpSession(
                session_hash=pid,
                project_id=pid,
                user_id=uid,
                sa_id=pid,
                protocol="2025-03-26",
                initialized=True,
                evidence={},
            )
        )
        db.flush()
        db.add(
            QueryPlan(
                slot=pid,
                project_id=pid,
                user_id=uid,
                release_id=pid,
                mcp_session=pid,
                selected_refs=[],
                cli_request={"login_id": "sess_member_only_1"},
            )
        )
        db.add(
            BackgroundJob(
                job_id=pid,
                project_id=pid,
                user_id=uid,
                kind="query.execute",
                dedupe_key=pid,
                input_version=pid,
                payload_json='{"query_exec_id":"wt9"}',
                state="queued",
                max_attempts=1,
                created_at=now,
                updated_at=now,
            )
        )
        db.flush()
        db.add(
            Execution(
                query_exec_id=pid,
                slot=pid,
                job_id=pid,
                version=pid,
                user_id=uid,
                project_id=pid,
                status="submitting",
                validation={},
                credential_digest=pid,
                created_at=now,
                updated_at=now,
            )
        )
    job = claim_job(engine, pid, lease_seconds=120)

    def wait_for_blocked_worker(observer, blocker):
        deadline = time.monotonic() + 10
        while not observer.scalar(
            text(
                "SELECT EXISTS (SELECT FROM pg_stat_activity "
                "WHERE :pid = ANY(pg_blocking_pids(pid)))"
            ),
            {"pid": blocker},
        ):
            observer.rollback()
            assert time.monotonic() < deadline

    # The plan's login can change after the unlocked ID read but before Project is acquired.
    with ThreadPoolExecutor(1) as pool:
        with Session(engine) as db, db.begin():
            db.get(Project, pid, with_for_update=True)
            blocker = db.scalar(text("SELECT pg_backend_pid()"))
            attempt = pool.submit(worker.execute, engine, None, job)
            with engine.connect() as observer:
                wait_for_blocked_worker(observer, blocker)
            db.get(QueryPlan, pid, with_for_update=True).cli_request = {}
        assert attempt.result().error_code == "QUERY_LEASE_LOST"
    with Session(engine) as db, db.begin():
        assert db.get(Execution, pid).status == "submitting"
        assert db.get(BackgroundJob, pid).state == "running"
        db.get(QueryPlan, pid).cli_request = {"login_id": "sess_member_only_1"}

    recovering, resume = Event(), Event()
    locks = []
    recovery_pid = []

    def intercept(conn, cursor, sql, params, context, many):
        if "FOR UPDATE" not in sql or "NOWAIT" in sql:
            return
        table = sql.split("FROM ")[1].split()[0]
        if table == "query_executions" and not recovering.is_set():
            recovery_pid.append(conn.connection.driver_connection.info.backend_pid)
            recovering.set()
            assert resume.wait(15)
        else:
            locks.append(table)

    def recover():
        return scan_and_recover_jobs(
            engine,
            lambda _: pytest.fail("unexpected retry"),
            job_filter=BackgroundJob.job_id == pid,
            now=job.lease_until + timedelta(seconds=1),
        )

    event.listen(engine, "before_cursor_execute", intercept)
    try:
        with ThreadPoolExecutor(2) as pool:
            recovery = pool.submit(recover)
            try:
                assert recovering.wait(15)
                stale_worker = pool.submit(worker.execute, engine, None, job)
                with engine.connect() as observer:
                    wait_for_blocked_worker(observer, recovery_pid[0])
                    assert locks == [
                        "projects",
                        "iam_users",
                        "auth_sessions",
                        "mcp_sessions",
                        "mcp_service_accounts",
                        "query_plans",
                        "background_jobs",
                    ]
                    assert (
                        observer.scalar(
                            text(
                                "SELECT query_exec_id FROM query_executions "
                                "WHERE query_exec_id='wt9' FOR UPDATE NOWAIT"
                            )
                        )
                        == pid
                    )
            finally:
                resume.set()
            assert recovery.result().marked_failed == 1
            assert stale_worker.result().error_code == "QUERY_LEASE_LOST"
            assert "query_executions" not in locks
    finally:
        event.remove(engine, "before_cursor_execute", intercept)
    with Session(engine) as db:
        assert db.get(Execution, pid).status == "unknown"
        assert db.get(BackgroundJob, pid).state == "failed"
