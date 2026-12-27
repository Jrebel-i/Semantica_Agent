from sqlalchemy import select
from test_chat_runs import BODY, setup
from test_chat_sessions import API, data
from test_chat_sessions import chat as chat
from test_eval_cases import URL
from test_query_execution import card as card
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import run_claimed_job

ROOT = "/api/v1/eval/kb_gamma/runs"
START = dict(agent_runner="pi", model_id=BODY["model_id"], client_request_id="one")


def approve(client, gold, path=URL):
    (row,) = data(client.post(path, json=dict(preview=False, items=[gold])))["items"]
    return data(
        client.put(path + "/" + row["case_id"], json=dict(expected_revision=1, action="approve"))
    )


def process(client):
    state = client.app.state
    with create_session_factory(state.engine)() as db:
        job = db.scalars(
            select(BackgroundJob).where(
                BackgroundJob.kind == "evaluation.case", BackgroundJob.state == "pending_dispatch"
            )
        ).one()
    return run_claimed_job(state.engine, job.job_id, settings=state.settings)


def test_confirmation_checks_revisions_and_release_before_enqueue(chat):
    client, pi, _ = setup(chat)
    gold = dict(question="订单口径", expected_answer="已出票")
    (row,) = data(client.post(URL, json=dict(preview=False, items=[gold])))["items"]
    cid = row["case_id"]
    path = URL + "/" + cid

    def revise(revision, action):
        payload = dict(expected_revision=revision, action=action)
        if action == "edit":
            payload["gold"] = dict(gold, expected_answer=f"已出票 {revision}")
        return data(client.put(path, json=payload))

    revise(1, "edit")
    assert revise(2, "approve")["revision"] == 3
    confirmed = dict(START, case_ids=[cid], expected_case_revisions={cid: 3})
    revise(3, "edit")
    assert client.post(ROOT, json=confirmed).status_code == 409
    assert revise(4, "approve")["revision"] == 5
    latest = dict(confirmed, expected_case_revisions={cid: 5})
    for payload in (
        confirmed,
        dict(latest, expected_release_id="obsolete"),
        dict(latest, expected_case_revisions={}),
    ):
        response = client.post(ROOT, json=payload)
        assert response.status_code == 409
        assert response.json()["code"] == "EVAL_SNAPSHOT_CHANGED"
    # Omitting case_ids means all enabled cases. A new approval invalidates that set as well.
    second = approve(client, dict(question="第二题", expected_answer="核对范围"))
    all_enabled = dict(START, expected_case_revisions={cid: 5})
    assert client.post(ROOT, json=all_enabled).status_code == 409
    assert second["case_id"] != cid
    assert data(client.get(ROOT))["total"] == 0
    assert not pi.requests
    with create_session_factory(client.app.state.engine)() as db:
        assert not db.scalar(select(BackgroundJob).where(BackgroundJob.kind == "evaluation.case"))
    release = data(client.get(URL))["current_release_id"]
    assert release
    latest["expected_release_id"] = release
    result = data(client.post(ROOT, json=latest))
    assert result["items"][0]["revision"] == 5
    revise(5, "disable")
    assert data(client.post(ROOT, json=latest))["run_id"] == result["run_id"]
    # Reordered expected_case_revisions map must hash identically for idempotent replay.
    revise(6, "enable")
    pair = dict(
        START,
        client_request_id="reordered",
        case_ids=[cid, second["case_id"]],
        expected_case_revisions={cid: 7, second["case_id"]: second["revision"]},
        expected_release_id=release,
    )
    first_pair = data(client.post(ROOT, json=pair))
    reordered_pair = dict(
        pair,
        expected_case_revisions={second["case_id"]: second["revision"], cid: 7},
    )
    assert data(client.post(ROOT, json=reordered_pair))["run_id"] == first_pair["run_id"]


def test_freeze_history_and_exclusion(chat, monkeypatch):
    client, pi, _ = setup(chat)
    assert client.post(ROOT, json=START).status_code == 422
    from test_retrieval import search

    debug = search(client, url="/api/v1/retrieval/kb_gamma/debug-search")
    ref = debug["hits"][0]["source"].split("@")[0]
    case = approve(
        client,
        dict(question="订单口径", expected_answer="已出票且非测试单。", references=[ref, "absent"]),
    )
    before = data(client.get(API, params=dict(project_id="kb_gamma")))
    result = data(client.post(ROOT, json=START))
    rid = result["run_id"]
    assert data(client.post(ROOT, json=START))["run_id"] == rid
    assert result["total"] == result["unfinished"] == 1
    assert (
        client.post(
            ROOT, json=dict(START, case_ids=["foreign"], client_request_id="two")
        ).status_code
        == 422
    )
    assert client.get(ROOT.replace("kb_gamma", "dw_alpha") + "/" + rid).status_code == 404
    data(
        client.put(
            URL + "/" + case["case_id"],
            json=dict(expected_revision=case["revision"], action="disable"),
        )
    )
    from semantica_agent.modules.chat import sandbox

    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: pi)
    from semantica_agent.modules.builds import dispatch

    queued = []
    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", lambda _, jid: queued.append(jid))
    state = client.app.state
    dispatch.dispatch(state.engine, state.settings)
    dispatch.dispatch(state.engine, state.settings)
    assert len(queued) == len(set(queued))
    with create_session_factory(state.engine)() as db:
        (job,) = [jid for jid in queued if db.get(BackgroundJob, jid).kind == "evaluation.case"]
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    report = data(client.get(ROOT + "/" + rid))
    (item,) = report["items"]
    assert item["status"] == "completed", item
    assert item["answer_ok"] and item["missing_refs"] == ["absent"]
    assert item["revision"] == case["revision"] and report["release_id"] == debug["release_id"]
    assert report["recall"] == {"denominator": 1, "value": 0.5}
    assert report["consistency"] == report["clarification"] == {"denominator": 0, "value": None}
    assert len(pi.requests) == 1 and pi.requests[0].question == "订单口径"
    assert data(client.get(ROOT))["items"][0]["run_id"] == rid
    assert data(client.get(API, params=dict(project_id="kb_gamma"))) == before
    assert client.get(API + "/" + pi.requests[0].session_id).status_code == 404


def test_failed_inference_retry_preserves_batch(chat, monkeypatch):
    from semantica_agent.modules.chat import sandbox

    client, pi, _ = setup(chat)
    case = approve(client, dict(question="订单口径", references=["absent"]))
    url = ROOT + "/" + data(client.post(ROOT, json=START))["run_id"]
    retry = url + "/cases/" + case["case_id"] + "/retry"
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: None)
    process(client)
    failed = data(client.get(url))
    assert failed["failed"] == 1 and failed["recall"]["value"] == 0
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: pi)
    assert data(client.post(retry))["unfinished"] == 1
    assert client.post(retry).status_code == 409
    assert process(client) == "succeeded"
    assert data(client.get(url))["items"][0]["status"] == "completed"


def _check_comparison_states(state, factory):
    """An unfinished execution keeps the comparison job waiting, even if its peer failed."""
    import json
    from itertools import product
    from typing import get_args

    import pytest

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.evaluation.run_queries import _snapshots
    from semantica_agent.modules.evaluation.run_worker import ready
    from semantica_agent.modules.evaluation.runs import Task
    from semantica_agent.modules.query.execution import Execution, QueryExecution

    waiting = {"queued", "submitting", "polling"}
    failed = {"failed", "unknown"}
    statuses = get_args(QueryExecution.model_fields["status"].annotation)
    assert set(statuses) == waiting | failed | {"completed"}
    with factory() as db:
        task = db.scalars(select(Task).filter_by(status="querying")).one()
        job = db.get(BackgroundJob, task.job_id)
        ids = task.execution_ids
        left, right = [db.get(Execution, key) for key in ids]
        for pair in product(statuses, repeat=2):
            left.status, right.status = pair
            db.commit()
            terminal = waiting.isdisjoint(pair)
            assert ready(db, job, json.loads(job.payload_json)) is terminal, pair
            if failed.isdisjoint(pair):
                expected = [left.result_manifest, right.result_manifest] if terminal else None
                assert _snapshots(state, job.user_id, ids) == expected
            elif terminal:
                with pytest.raises(AppError) as err:
                    _snapshots(state, job.user_id, ids)
                assert err.value.code == "EVAL_QUERY_FAILED"
        left.status = right.status = "completed"
        db.commit()


def test_warehouse_pair_through_outbox(warehouse, monkeypatch):
    import secrets

    from native_query_helpers import chat_path
    from test_build_sources import prepare_warehouse
    from test_join_proofs import release
    from test_query_mapping import PERIOD, SALES
    from test_query_sample import KEY

    from semantica_agent.modules.chat import sandbox
    from semantica_agent.modules.query import worker
    from semantica_agent.modules.query.execution import Execution
    from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult

    client, _, factory, _ = warehouse
    chat_path(client)
    prepare_warehouse(warehouse)
    release(warehouse)
    ratio = "ROUND(100.0*SUM(refund_ticket_cnt)/NULLIF(SUM(issue_ticket_cnt),0),2)"
    sql = f"SELECT {ratio} AS rate FROM {SALES} WHERE {PERIOD}"
    state = client.app.state
    gateway = state.dtb_gateway_client
    calls = []

    def submit(**kw):
        calls.append(kw["sql"])
        return SubmitQueryResult(query_key=str(len(calls)))

    gateway.submit_personal_query = submit
    gateway.poll_query_result = lambda **kw: PollQueryResult(
        completed=True,
        progress=1,
        total_count=1,
        columns=["rate"],
        rows=[{"rate": None if "LIMIT 10" in calls[int(kw["query_key"]) - 1] else 0}],
    )
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))

    def stream(req):
        yield {"type": "ready"}
        yield {"type": "search"}
        yield {"type": "sql", "sql": sql}
        yield {"type": "completed"}

    state.chat_sandbox.stream = stream
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: state.chat_sandbox)
    root = ROOT.replace("kb_gamma", "proj_dw")
    case = approve(
        client,
        dict(
            question="当期退票张数率",
            expected_answer="分母为零时留空",
            dialect="Doris",
            gold_sql=sql + " LIMIT 10",
            comparison=dict(columns=["rate"], ordered=True, tolerance=0),
        ),
        root.replace("/runs", "/cases"),
    )
    from test_eval_queries import isolate

    from semantica_agent.modules.chat.models import ChatRun

    for version in (None, "unbound", "dataset1"):
        if version == "dataset1":
            with factory() as db:
                isolate(state.settings, db.scalar(select(ChatRun.user_id)), monkeypatch)
        monkeypatch.setattr(state.settings, "evaluation_data_version", version)
        url = (
            root
            + "/"
            + data(client.post(root, json=dict(START, client_request_id=version or "none")))[
                "run_id"
            ]
        )
        assert process(client) == "succeeded"
        report = data(client.get(url))
        item = report["items"][0]
        assert item["status"] == (
            "pending_confirmation" if version == "dataset1" else "unauthorized"
        ), str(item)
        assert report["unauthorized"] == 1 and not calls
    action = url + "/cases/" + case["case_id"]
    assert client.post(action + "/confirm", json=dict(token="invalid")).status_code == 409
    body = dict(token=item["query"]["token"])
    for _ in range(2):
        assert data(client.post(action + "/confirm", json=body))["items"][0]["status"] == "querying"
    with factory() as db:
        jobs = db.scalars(select(Execution.job_id)).all()
    assert len(jobs) == 2
    for job in jobs:
        assert process(client) == "not_claimed"
        assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    _check_comparison_states(state, factory)
    assert process(client) == "succeeded"
    final = data(client.get(url))
    assert final["release_id"] == report["release_id"]
    assert final["items"][0]["result_ok"] is False
    assert final["consistency"] == dict(denominator=1, value=0)
    assert client.post(action + "/retry").status_code == 409
    assert len(calls) == 2

    # Even an internally consistent pair from the same case, owner and release is turn-specific.
    from semantica_agent.modules.evaluation.runs import Task

    rid = data(client.post(root, json=dict(START, client_request_id="another")))["run_id"]
    sibling = root + "/" + rid
    assert process(client) == "succeeded"
    query = data(client.get(sibling))["items"][0]["query"]
    confirm = sibling + "/cases/" + case["case_id"] + "/confirm"
    current = data(client.post(confirm, json=dict(token=query["token"])))["items"][0]
    ids = final["items"][0]["query_exec_ids"]
    assert len(current["query_exec_ids"]) == 2 and set(ids).isdisjoint(current["query_exec_ids"])
    with factory.begin() as db:
        db.get(Task, (rid, case["case_id"])).execution_ids = ids
    assert process(client) == "succeeded" and len(calls) == 2
    item = data(client.get(sibling))["items"][0]
    assert item["status"] == "failed" and item["error_code"] == "QUERY_PLAN_STALE"
    assert item["result_ok"] is None


def test_promoted_ticket_not_in_evaluation_and_two_pinned_releases(chat, monkeypatch):
    from test_agent_runners_and_probes import _seed_user
    from test_chat_runs import publish
    from test_tickets import ROOT as tickets
    from test_tickets import prepare

    from semantica_agent.modules.chat import sandbox

    client, _, vote = prepare(chat)
    url = tickets + "/" + data(client.post(vote))["ticket_id"]
    data(client.post(url + "/approve"))
    key = data(client.post(url + "/promote-to-eval"))["case_id"]
    data(client.put(URL + "/" + key, json=dict(expected_revision=1, action="approve")))
    state = client.app.state
    contexts = []

    def stream(req):
        yield {"type": "ready"}
        contexts.append((yield {"type": "search"}))
        yield {"type": "text", "text": "已出票"}
        yield {"type": "completed"}

    state.chat_sandbox.stream = stream
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: state.chat_sandbox)
    peer = _seed_user(chat[1], user_id="peer", username="peer", role_id="admin")
    reports = []
    for n in range(2):
        if n:
            publish(client, chat[1], "新版")
        rid = data(client.post(ROOT, json=dict(START, client_request_id=str(n))))["run_id"]
        assert process(client) == "succeeded"
        path = ROOT + "/" + rid
        assert client.get(path, headers=peer).status_code == 404
        response = client.get(path)
        assert response.headers["cache-control"] == "no-store"
        reports.append(data(response))
        assert reports[-1]["items"][0]["case_id"] == key
    assert len(contexts) == 2 and all(not ctx["similar_tickets"] for ctx in contexts)
    assert reports[0]["release_id"] != reports[1]["release_id"]
    assert data(client.get(ROOT + "/" + reports[0]["run_id"])) == reports[0]


def test_metric_options_are_offered_before_answering(card, monkeypatch):
    from native_query_helpers import QUESTION

    from semantica_agent.modules.chat import sandbox
    from semantica_agent.modules.chat.models import ChatEvent
    from semantica_agent.modules.query.execution import Execution

    client, _, _, factory = card
    with factory() as db:
        prior = db.scalar(select(ChatEvent).where(ChatEvent.event == "hitl.clarification"))
        titles = [o["title"] for o in prior.payload["options"]]
    assert len(set(titles)) == 2
    state = client.app.state
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: state.chat_sandbox)
    root = ROOT.replace("kb_gamma", "proj_dw")
    approve(
        client,
        dict(question=QUESTION, references=["GMV"], clarifications=titles),
        root.replace("/runs", "/cases"),
    )
    run = data(client.post(root, json=START))
    assert process(client) == "succeeded"
    report = data(client.get(root + "/" + run["run_id"]))
    assert report["clarification"] == dict(denominator=1, value=1), report["items"]
    with factory() as db:
        assert db.scalar(select(Execution)) is None
