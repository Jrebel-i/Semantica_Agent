"""Evaluation confirmations exercise the real S09 worker with a private gateway fixture."""

from uuid import uuid4

import pytest
from sqlalchemy import select
from test_query_execution import card as card
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.evaluation.gold import Gold
from semantica_agent.modules.query import plans


def isolate(settings, uid, monkeypatch):
    from semantica_agent.modules.query.execution import evaluation_target

    monkeypatch.setattr(settings, "evaluation_user_id", uid)
    monkeypatch.setattr(settings, "evaluation_gateway_url", settings.dtb_gateway_base_url)
    monkeypatch.setattr(settings, "evaluation_gateway_env", settings.dtb_gateway_env)
    return evaluation_target(settings, uid)


@pytest.fixture
def pair(card, monkeypatch):
    client, _, event, factory = card
    monkeypatch.setitem(client.app.state.settings.__dict__, "evaluation_data_version", "dataset1")
    sid = "eval_" + uuid4().hex
    with factory.begin() as db:
        run = db.scalar(select(ChatRun).where(ChatRun.message_id == event["message_id"]))
        chat = db.get(ChatSession, run.session_id)
        db.add(
            ChatSession(
                session_id=sid,
                lifecycle="evaluation",
                owner_user_id=run.user_id,
                project_id=run.project_id,
                title="test",
                agent_runner=run.agent_runner,
                model_id=run.model_id,
                dialect=run.dialect,
                updated_at=chat.updated_at,
            )
        )
        db.flush()
        run.session_id = sid
        run.is_evaluation = True
        run.context_manifest = dict(
            run.context_manifest,
            evaluation_data_version="dataset1",
            evaluation_target=isolate(client.app.state.settings, run.user_id, monkeypatch),
        )
        plan = db.get(plans.QueryPlan, plans.web_slot(chat.session_id, run.message_id))
        plan.chat_session = sid
        plan.slot = plans.web_slot(sid, run.message_id)

    # The evaluation session owns a different plan slot and requires its own intent digest.
    with factory() as db:
        candidate = db.get(plans.QueryPlan, plans.web_slot(sid, run.message_id))
        db.expunge(candidate)
    checked = plans.evaluate(client.app.state, candidate, event["sql"], run.dialect)
    assert checked["valid"] and candidate.validation, checked
    with factory.begin() as db:
        db.merge(candidate)

    gold = Gold(
        question=run.content,
        expected_answer="汇总",
        dialect=run.dialect,
        gold_sql=event["sql"] + " LIMIT 10",
        comparison=dict(columns=["amount"], ordered=True, tolerance=0),
    )
    return client, factory, run, gold


def test_isolated_candidate_may_be_rechecked_but_not_opened_in_web_history(pair):
    client, factory, run, _ = pair
    with factory() as db:
        plan = db.get(plans.QueryPlan, plans.web_slot(run.session_id, run.message_id))
        plans.require_active(db, plan)
    path = f"/api/v1/chat/sessions/{run.session_id}/messages/{run.message_id}"
    assert client.get(path + "/queries").status_code in (403, 404, 409)
    assert (
        client.post(
            path + "/revalidate-sql", json=dict(sql=plan.validation["sql"], dialect=run.dialect)
        ).status_code
        == 404
    )
    body = dict(version=plan.validation["version"], sha256=plan.validation["sha256"])
    assert client.post(path + "/execute-query", json=body).status_code == 404


def test_only_exact_personal_pair_can_start_and_private_results_survive_poll_retry(
    pair, monkeypatch
):
    import secrets

    from test_chat_sessions import data
    from test_query_sample import KEY

    from semantica_agent.modules.evaluation import run_queries
    from semantica_agent.modules.jobs.usecases import run_claimed_job
    from semantica_agent.modules.query import execution, result_store, worker
    from semantica_agent.modules.warehouse.gateway import (
        DtbGatewayError,
        PollQueryResult,
        SubmitQueryResult,
    )

    client, factory, run, gold = pair
    uid = run.user_id
    state = client.app.state
    gateway = state.dtb_gateway_client
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    submitted = []
    polls = []

    def submit(**kwargs):
        submitted.append(kwargs["sql"])
        return SubmitQueryResult(query_key=str(len(submitted)))

    def poll(**kwargs):
        key = kwargs["query_key"]
        polls.append(key)
        if len(polls) == 1:
            raise DtbGatewayError(
                category="poll_transient", code="DTB_GATEWAY_UNREACHABLE", message="offline"
            )
        return PollQueryResult(
            completed=True,
            progress=1,
            total_count=2,
            columns=["amount"],
            rows=[{"amount": 10}, {"amount": None}],
        )

    gateway.submit_personal_query = submit
    gateway.poll_query_result = poll

    def confirm(token, user=uid):
        with factory.begin() as db:
            return run_queries.confirm(state, db, user, run.run_id, token)

    prepared = run_queries.prepare(state, run, gold)
    assert prepared == run_queries.prepare(state, run, gold)
    assert prepared["gold_sql"] != prepared["candidate_sql"]
    token = prepared["token"]
    with pytest.raises(AppError):
        confirm(token)
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    with pytest.raises(AppError):
        confirm(token, "another")
    with pytest.raises(AppError):
        confirm("0" * 64)
    with factory() as db:
        assert not db.scalar(select(execution.Execution))
    ids = confirm(token)
    assert len(set(ids)) == 2 and confirm(token) == ids
    assert run_queries.compare_results(state, uid, ids, gold) is None
    assert not submitted

    def work(i):
        with factory() as db:
            job = db.get(execution.Execution, ids[i]).job_id
        return run_claimed_job(state.engine, job, settings=state.settings)

    assert work(0) == "failed"
    with factory.begin() as db:
        first = db.get(execution.Execution, ids[0])
        plan = db.get(plans.QueryPlan, first.slot)
        first.validation = plan.validation = dict(plan.validation, expires_at=1)
    assert work(0) == "succeeded"
    assert work(1) == "succeeded"
    assert submitted == [prepared["gold_sql"], prepared["candidate_sql"]]
    assert polls == ["1", "1", "2"]
    assert run_queries.compare_results(state, uid, ids, gold) is True
    with pytest.raises(AppError):
        run_queries.compare_results(state, uid, ids[::-1], gold)
    with pytest.raises(AppError):
        run_queries.compare_results(state, "another", ids, gold)
    for key in ids:
        assert client.get(f"/api/v1/chat/queries/{key}/export?format=json").status_code in (
            403,
            404,
            409,
        )
    with factory() as db:
        manifest = db.get(execution.Execution, ids[0]).result_manifest
    folder = result_store.directory(state.settings, ids[0], manifest["token"])
    (folder / "data.parquet").write_bytes(b"wrong")
    with pytest.raises(AppError):
        run_queries.compare_results(state, uid, ids, gold)


def test_version_change_blocks_initial_submit_and_resumed_poll(pair, monkeypatch):
    import secrets

    from test_chat_sessions import data
    from test_query_sample import KEY

    from semantica_agent.modules.evaluation import run_queries
    from semantica_agent.modules.jobs.usecases import run_claimed_job
    from semantica_agent.modules.query import execution, worker
    from semantica_agent.modules.warehouse.gateway import DtbGatewayError, SubmitQueryResult

    client, factory, run, gold = pair
    state = client.app.state
    gateway = state.dtb_gateway_client
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    calls = []

    def submit(**kwargs):
        calls.append("submit")
        return SubmitQueryResult(query_key="saved")

    def poll(**kwargs):
        calls.append("poll")
        raise DtbGatewayError(
            category="poll_transient", code="DTB_GATEWAY_UNREACHABLE", message="offline"
        )

    gateway.submit_personal_query = submit
    gateway.poll_query_result = poll
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    with pytest.raises(AppError):
        run_queries.prepare(
            state, run, gold.model_copy(update={"gold_sql": "SELECT 1 FROM unknown"})
        )
    token = run_queries.prepare(state, run, gold)["token"]

    def confirm():
        with factory.begin() as db:
            return run_queries.confirm(state, db, run.user_id, run.run_id, token)

    for version in ("", "other"):
        monkeypatch.setitem(state.settings.__dict__, "evaluation_data_version", version)
        with pytest.raises(AppError):
            confirm()
    monkeypatch.setitem(state.settings.__dict__, "evaluation_data_version", "dataset1")
    ids = confirm()
    with factory() as db:
        first, second = [db.get(execution.Execution, key).job_id for key in ids]
    assert run_claimed_job(state.engine, first, settings=state.settings) == "failed"
    monkeypatch.setitem(state.settings.__dict__, "evaluation_data_version", "other")
    for job in (second, first):
        assert run_claimed_job(state.engine, job, settings=state.settings) == "failed"
    assert calls == ["submit", "poll"]
    monkeypatch.setitem(state.settings.__dict__, "evaluation_data_version", "dataset1")
    with pytest.raises(AppError):
        run_queries.compare_results(state, run.user_id, ids, gold)


def test_evaluation_rechecks_project_permission_and_candidate_expiry(pair):
    import secrets

    from test_chat_sessions import data
    from test_query_sample import KEY

    from semantica_agent.modules.evaluation import run_queries
    from semantica_agent.modules.iam.models import IamUser
    from semantica_agent.modules.projects.models import ProjectMember
    from semantica_agent.modules.query.execution import Execution

    client, factory, run, gold = pair
    state = client.app.state
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    prepared = run_queries.prepare(state, run, gold)
    uid = run.user_id
    with factory.begin() as db:
        user = db.get(IamUser, uid)
        previous = user.role_id
        user.role_id = "user"
        db.merge(
            ProjectMember(
                project_id=run.project_id,
                user_id=uid,
                role_id="user",
                created_at=run.created_at,
                updated_at=run.created_at,
            )
        )
    with pytest.raises(AppError) as denied, factory.begin() as db:
        run_queries.confirm(state, db, uid, run.run_id, prepared["token"])
    assert denied.value.status_code == 403
    with factory.begin() as db:
        db.get(IamUser, uid).role_id = previous
        plan = db.get(plans.QueryPlan, plans.web_slot(run.session_id, run.message_id))
        plan.validation = dict(plan.validation, expires_at=1)
    with pytest.raises(AppError) as expired:
        run_queries.prepare(state, run, gold)
    assert expired.value.code == "QUERY_PLAN_STALE"
    with factory() as db:
        assert not db.scalar(select(Execution))


@pytest.mark.parametrize("operation", ["replay", "compare"])
def test_pair_replay_and_comparison_require_matching_execution_identity(pair, operation):
    """#68. Both saved executions must still belong to their frozen plans."""
    import secrets

    from test_chat_sessions import data
    from test_query_sample import KEY

    from semantica_agent.modules.evaluation import run_queries
    from semantica_agent.modules.query.execution import Execution

    client, factory, run, gold = pair
    state = client.app.state
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    token = run_queries.prepare(state, run, gold)["token"]

    def replay():
        with factory.begin() as db:
            return run_queries.confirm(state, db, run.user_id, run.run_id, token)

    ids = replay()
    for key in ids:
        for field in ("version", "release_id", "user_id", "project_id", "validation"):
            with factory.begin() as db:
                row = db.get(Execution, key)
                original = getattr(row, field)
                setattr(row, field, {} if field == "validation" else "changed")
            with pytest.raises(AppError) as rejected:
                if operation == "replay":
                    replay()
                else:
                    run_queries.compare_results(state, run.user_id, ids, gold)
            assert rejected.value.code == "QUERY_PLAN_STALE"
            with factory.begin() as db:
                setattr(db.get(Execution, key), field, original)
    assert replay() == ids
    assert run_queries.compare_results(state, run.user_id, ids, gold) is None
