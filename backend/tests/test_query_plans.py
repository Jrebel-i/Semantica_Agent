"""Run S09 at the authenticated MCP entry and the server-owned message boundary."""

import pytest
from test_build_sources import prepare_warehouse
from test_join_proofs import approved, release, report
from test_mcp_metadata import cli
from test_query_grain import SQL
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError

CHECKS = {"syntax_readonly", "catalog_schema", "partition_filter"}


def test_cli_revalidates_same_release_and_revocation_without_personal_key(warehouse):
    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    approved(client)
    release(warehouse)
    ask = cli(client)

    def validate(sql):
        result = ask("validate_sql", sql=sql, dialect="Presto")
        assert not result["isError"], result
        data = result["structuredContent"]
        assert set(data["checks"]) == CHECKS
        return data

    for sql in (
        "DROP TABLE x",
        SQL + ";SELECT 1",
        SQL.split("WHERE")[0] + "WHERE 1=1",
        SQL.replace("t.ticket_no", "day_num"),
    ):
        assert not validate(sql)["valid"]
    missing = validate(SQL.replace(" AND t.day_num = d.day_num", ""))
    assert not missing["valid"] and "fanout_grain_check" in str(missing["errors"])
    good = validate(SQL)
    assert good["valid"] and good["normalized_sql"]
    from semantica_agent.modules.query.plans import QueryPlan, recheck

    with factory() as db:
        plan = db.query(QueryPlan).one()
        assert plan.mcp_session and plan.release_id
        db.expunge(plan)
    assert recheck(client.app.state, plan)["valid"]
    report(client, kind="sample")
    with pytest.raises(AppError):
        recheck(client.app.state, plan)
    assert not validate(SQL)["valid"]
    with factory() as db:
        assert db.query(QueryPlan).one().validation is None


def test_web_revalidation_invalidates_plan_before_replacing_it(warehouse, monkeypatch):
    from semantica_agent.modules.chat.models import ChatSession
    from semantica_agent.modules.iam.usecases import _utc_now
    from semantica_agent.modules.query.plans import QueryPlan, message_plan, recheck

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    approved(client)
    view = release(warehouse)()
    with factory.begin() as db:
        from semantica_agent.modules.iam.usecases import resolve_authenticated_session

        state = client.app.state
        actor = resolve_authenticated_session(
            state.engine, state.settings, client.headers["Authorization"].split()[1]
        )
        chat = ChatSession(
            session_id="owned",
            owner_user_id=actor.user.user_id,
            project_id="proj_dw",
            title="plan",
            agent_runner="pi",
            model_id="local",
            lifecycle="active",
            updated_at=_utc_now(),
        )
        db.add(chat)
        db.flush()
        db.add(message_plan(chat, "m1", view.release_id, []))
    url = "/api/v1/chat/sessions/owned/messages/m1/revalidate-sql"
    query = dict(sql=SQL, dialect="Doris")
    assert client.post(url.replace("m1", "m2"), json=query).status_code == 404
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
    prepare_warehouse(warehouse)
    approved(client)
    release(warehouse)
    ask = cli(client)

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
