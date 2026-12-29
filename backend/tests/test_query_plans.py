"""Run S09 at the authenticated MCP entry and the server-owned message boundary."""

from itertools import product

import pytest
from native_query_helpers import choose_cli, pair_message
from test_eval_queries import card as card
from test_eval_queries import pair as pair
from test_join_proofs import report
from test_native_scoped_metrics import PAIR_SQL as SQL
from test_native_scoped_metrics import TOTAL, approved_pair
from test_project_mcp import account, call
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError

CHECKS = {"syntax_readonly", "catalog_schema", "partition_filter"}


def test_evaluation_slots_require_the_original_turn_and_stay_out_of_web_history(pair, monkeypatch):
    """#68. Both plans belong to one isolated question at one release."""
    from semantica_agent.modules.evaluation import run_queries
    from semantica_agent.modules.query import execution, plans

    client, factory, run, gold = pair
    state = client.app.state
    run_queries.prepare(state, run, gold)
    slots = (plans.web_slot(run.session_id, run.message_id), plans.gold_slot(run.run_id))
    with factory() as db:
        for slot in slots:
            plan = db.get(plans.QueryPlan, slot)
            db.expunge(plan)
            assert execution.require_evaluation(db, state.settings, plan).run_id == run.run_id
            with pytest.raises(AppError) as denied:
                execution._owned_plan(db, run.user_id, slot, run.project_id)
            assert denied.value.status_code == 404
            for field in (
                "slot",
                "user_id",
                "project_id",
                "message_id",
                "chat_session",
                "release_id",
                "mcp_session",
            ):
                with monkeypatch.context() as patch:
                    patch.setattr(plan, field, "other")
                    with pytest.raises(AppError) as error:
                        execution.require_evaluation(db, state.settings, plan)
                    assert error.value.code == "QUERY_PLAN_STALE"


def test_bounded_table_selection_merges_refs_physical_scope_and_sql():
    from semantica_agent.modules.query.plans import referenced_tables

    view = {
        "graph": [
            {"id": "table:hive.dw.Mixed"},
            {"id": "dataset:dw.mixed", "payload": {"table_ref": "hive.dw.Mixed"}},
            {"id": "dataset:dw.b", "payload": {"table_ref": "hive.dw.b"}},
        ]
    }
    args = dict(
        selected_refs=["table:hive.dw.metric"],
        physical_scope=[{"table": "hive.dw.physical", "columns": ["id"]}],
        dialect="Presto",
    )
    expected = {"hive.dw.metric", "hive.dw.physical"}
    assert referenced_tables(view, sql="SELECT FROM (", **args) == expected
    sql = (
        'WITH a AS (SELECT id FROM "HIVE"."dw"."MIXED") '
        "SELECT a.id FROM a JOIN hive.dw.b b ON a.id=b.id "
        "JOIN hive.dw.unmodeled u ON a.id=u.id"
    )
    assert referenced_tables(view, sql=sql, **args) == expected | {"hive.dw.Mixed", "hive.dw.b"}


def approved_cli(warehouse):
    approved_pair(warehouse)
    return _choose(warehouse[0])


def _choose(client):
    token, _ = account(client, project="proj_dw")
    h = choose_cli(client, token)
    return lambda name, **args: call(client, h, name, url="/mcp/proj_dw", **args)


def test_join_proof_and_invalidation_agree_at_all_three_query_boundaries(warehouse):
    """#50, #105, #121. Moving an equality is fine, dropping or duplicating it is not."""
    from semantica_agent.modules.query.plans import QueryPlan, live_schema_for
    from semantica_agent.modules.query.validation import validate

    client, _, factory, _ = warehouse
    release = approved_pair(warehouse)[0]()
    manifest = release.manifest
    static_args = (manifest, SQL, "Doris", {TOTAL})
    rejected, refs = validate(*static_args)
    assert not rejected["valid"] and not refs and "dependency_digest" not in rejected
    assert validate(*static_args, allow_manifest_fallback=True)[0]["valid"]
    with factory() as db:
        with pytest.raises(AppError) as missing_batch:
            live_schema_for(
                db, client.app.state.settings, "proj_dw", dict(manifest, b_version=None)
            )
        assert missing_batch.value.code == "QUERY_PLAN_STALE"
        schema = live_schema_for(
            db,
            client.app.state.settings,
            "proj_dw",
            manifest,
            selected_refs={TOTAL},
            sql=SQL,
            dialect="Doris",
        )
    ask = _choose(client)
    url = pair_message(client) + "/revalidate-sql"
    on = "a.order_no=b.order_no"
    predicates = (on, "b.order_no=a.order_no", f"{on} AND {on}", "a.v=b.v", "1=1")
    for dialect, predicate in product(("Doris", "Presto"), predicates):
        args = dict(sql=SQL.replace(on, predicate), dialect=dialect)
        expected = predicate in predicates[:2]
        business, _ = validate(
            manifest,
            **args,
            selected_refs={TOTAL},
            live_schema=schema,
            release_id=release.release_id,
            published_digest=release.manifest_digest,
        )
        mcp = ask("validate_sql", **args)["structuredContent"]
        web = client.post(url, json=args)
        assert business["valid"] == mcp["valid"] == web.is_success == expected
        if expected:
            rest = web.json()["data"]
            assert business["normalized_sql"] == mcp["normalized_sql"] == rest["normalized_sql"]
            for response in (rest, mcp):
                assert response["plan_summary"]["target_refs"] == [TOTAL]
                assert (
                    response["plan_summary"]["dependency_digest"] == business["dependency_digest"]
                )
        else:
            assert web.status_code == 422 and "plan_summary" not in mcp
            with factory() as db:
                assert [p.validation for p in db.query(QueryPlan)] == [None, None]


def test_cli_revalidates_same_release_and_revocation_without_personal_key(warehouse):
    client, _, factory, _ = warehouse
    ask = approved_cli(warehouse)

    def validate(sql):
        result = ask("validate_sql", sql=sql, dialect="Presto")
        assert not result["isError"], result
        data = result["structuredContent"]
        assert set(data["checks"]) == CHECKS
        return data

    for sql in (
        "DROP TABLE x",
        SQL + ";SELECT 1",
        SQL.replace("paid_cny", "missing"),
        SQL.replace("a.v + b.v", "a.v"),
    ):
        assert not validate(sql)["valid"]
    missing = validate(SQL.replace("a.order_no=b.order_no", "1=1"))
    assert not missing["valid"] and "fanout_grain_check" in str(missing["errors"])
    good = validate(SQL)
    assert good["valid"] and good["normalized_sql"]
    from semantica_agent.modules.query.plans import QueryPlan, recheck

    with factory() as db:
        plan = db.query(QueryPlan).one()
        assert plan.mcp_session and plan.release_id
        db.expunge(plan)
    from semantica_agent.modules.query.web import ValidationResult

    checked = recheck(client.app.state, plan)
    assert ValidationResult.model_validate(dict(checked, warnings=["关联唯一性尚未核验"])).valid
    report(client, kind="sample")
    assert recheck(client.app.state, plan)["valid"]
    assert validate(SQL)["valid"]


def test_public_summary_filters_future_fields_across_web_cli_and_replay(warehouse, monkeypatch):
    from test_chat_sessions import data
    from test_cli_execution import PID, PLANS

    from semantica_agent.modules.chat.models import ChatEvent
    from semantica_agent.modules.query import confirmation_scope
    from semantica_agent.modules.query.plans import QueryPlan
    from semantica_agent.modules.query.summary import PlanSummary, public_summary

    client, _, factory, _ = warehouse
    describe = confirmation_scope.describe

    def extended(*args):
        return dict(describe(*args), future_private_field="internal-canary")

    monkeypatch.setattr(confirmation_scope, "describe", extended)
    cli = approved_cli(warehouse)
    cli_summary = cli("validate_sql", sql=SQL, dialect="Doris")["structuredContent"]["plan_summary"]
    base = pair_message(client)
    session = base.split("/messages/")[0]
    with factory.begin() as db:
        event = db.query(ChatEvent).filter_by(event="sql.validated").one()
        sse = event.payload["plan_summary"]
        event.payload = dict(
            event.payload, plan_summary=dict(sse, old_private_field="internal-canary")
        )
        for plan in db.query(QueryPlan):
            assert plan.validation["future_private_field"] == "internal-canary"
    history = data(client.get(session))["runs"][0]["events"]
    replay = next(e["data"]["plan_summary"] for e in history if e["event"] == "sql.validated")
    current = data(client.get(base + "/queries"))["plan"]["plan_summary"]
    edited = data(client.post(base + "/revalidate-sql", json=dict(sql=SQL, dialect="Doris")))[
        "plan_summary"
    ]
    for summary in (sse, replay, current, edited, cli_summary):
        assert set(summary) == set(PlanSummary.model_fields)
        assert "internal-canary" not in str(summary) and "manifest" not in summary
        assert len(summary["origin_digest"]) == 64 and summary["physical_scope"] is None
    # #128, #129. Web sends one table, CLI sends a list, including singletons.
    scopes = [dict(table=t, columns=["c"], private="internal-canary") for t in ("t", "u")]
    for raw in (scopes[0], scopes[:1], scopes, scopes[::-1]):
        public = public_summary(dict(sse, physical_scope=raw))["physical_scope"]
        expected = raw if isinstance(raw, list) else [raw]
        assert isinstance(public, list) == isinstance(raw, list)
        assert (public if isinstance(public, list) else [public]) == [
            dict(table=s["table"], columns=s["columns"]) for s in expected
        ]
        assert all("private" in scope for scope in scopes)
    assert data(client.get(PLANS + PID))["items"] == []  # read-only SA


def test_missing_web_origin_never_issues_summary(warehouse):
    from semantica_agent.modules.chat.models import ChatRun
    from semantica_agent.modules.query.plans import QueryPlan, evaluate
    from semantica_agent.modules.query.targets import purpose

    client, _, factory, _ = warehouse
    approved_pair(warehouse)
    base = pair_message(client)
    with factory.begin() as db:
        plan = db.query(QueryPlan).one()
        db.expunge(plan)
        assert purpose(db, plan)["target_refs"] == [TOTAL]
        for field in ("user_id", "project_id", "chat_session", "message_id", "release_id"):
            old = getattr(plan, field)
            setattr(plan, field, "different")
            assert purpose(db, plan) is None
            setattr(plan, field, old)
        db.delete(db.query(ChatRun).one())
    checked = evaluate(client.app.state, plan, SQL, "Doris")
    assert not checked["valid"] and "plan_summary" not in checked
    denied = client.post(base + "/revalidate-sql", json=dict(sql=SQL, dialect="Doris"))
    assert denied.status_code == 409 and "plan_summary" not in denied.text
    with factory() as db:
        assert db.query(QueryPlan).one().validation is None


def test_loss_of_original_run_during_web_revalidation(warehouse, monkeypatch):
    from semantica_agent.modules.chat.models import ChatRun
    from semantica_agent.modules.query import web

    client, _, factory, _ = warehouse
    approved_pair(warehouse)
    base = pair_message(client)
    evaluate = web.evaluate

    def withdraw(*args):
        checked = evaluate(*args)
        assert checked["valid"]
        with factory.begin() as db:
            db.delete(db.query(ChatRun).one())
        return checked

    monkeypatch.setattr(web, "evaluate", withdraw)
    denied = client.post(base + "/revalidate-sql", json=dict(sql=SQL, dialect="Doris"))
    assert denied.status_code == 409 and "plan_summary" not in denied.text
    with factory() as db:
        assert db.query(web.QueryPlan).one().validation is None


def test_web_revalidation_invalidates_plan_before_replacing_it(warehouse, monkeypatch):
    from semantica_agent.modules.iam.usecases import resolve_authenticated_session
    from semantica_agent.modules.query.plans import QueryPlan, recheck

    client, _, factory, _ = warehouse
    view = approved_pair(warehouse)[0]()
    state = client.app.state
    actor = resolve_authenticated_session(
        state.engine, state.settings, client.headers["Authorization"].split()[1]
    )
    base = pair_message(client)
    url = base + "/revalidate-sql"
    query = dict(sql=SQL, dialect="Doris")
    assert (
        client.post(base.rsplit("/", 1)[0] + "/missing/revalidate-sql", json=query).status_code
        == 404
    )
    valid = client.post(url, json=query)
    assert valid.is_success, valid.text
    data = valid.json()["data"]
    assert (
        data["plan_summary"]["release_id"] == view.release_id and data["checks"]["syntax"]["passed"]
    )
    with factory() as db:
        plan = db.query(QueryPlan).one()
        db.expunge(plan)
    assert recheck(state, plan)["valid"]
    invalid = client.post(url, json=query | {"sql": SQL + "; DROP TABLE t"})
    assert invalid.status_code == 422 and invalid.json()["code"] == "SQL_VALIDATION_FAILED"
    with pytest.raises(AppError):
        recheck(state, plan)
    with factory() as db:
        assert db.query(QueryPlan).one().validation is None

    from semantica_agent.modules.iam.models import IamUser
    from semantica_agent.modules.query import web

    original = web.evaluate

    def revoke(*args):
        result = original(*args)
        with factory.begin() as db:
            db.get(IamUser, actor.user.user_id).status = "disabled"
        return result

    monkeypatch.setattr(web, "evaluate", revoke)
    denied = client.post(url, json=query | {"sql": SQL.split("WHERE")[0]})
    assert denied.status_code in (401, 403) and "air_dw" not in denied.text


def test_cli_failed_read_and_concurrent_invalidation_never_restore_old_plan(warehouse, monkeypatch):
    from semantica_agent.modules.query import plans

    client, _, factory, _ = warehouse
    ask = approved_cli(warehouse)

    def issue():
        return ask("validate_sql", sql=SQL, dialect="Doris")

    assert issue()["structuredContent"]["valid"]
    with monkeypatch.context() as patch:

        def unavailable(*args, **kwargs):
            raise plans.stale()

        patch.setattr(plans, "read_release", unavailable)
        assert issue()["isError"]
    with factory() as db:
        assert db.query(plans.QueryPlan).one().validation is None
    assert issue()["structuredContent"]["valid"]
    with factory() as db:
        plan = db.query(plans.QueryPlan).one()
        db.expunge(plan)
    original = plans.evaluate

    def invalidate(*args):
        result = original(*args)
        with factory.begin() as db:
            db.get(plans.QueryPlan, plan.slot).validation = None
        return result

    monkeypatch.setattr(plans, "evaluate", invalidate)
    with pytest.raises(AppError):
        plans.recheck(client.app.state, plan)
