import secrets
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy import select
from test_chat_runs import BODY, events
from test_chat_sessions import data
from test_query_sample import KEY
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.jobs.usecases import run_claimed_job
from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult


@pytest.fixture
def card(warehouse):
    return make_card(warehouse)


def make_card(warehouse):
    from native_query_helpers import GMV, OTHER, QUESTION, ambiguous, chat_path, sql

    client, _, factory, _ = warehouse
    path = chat_path(client)
    state = client.app.state
    ambiguous(warehouse)
    fields = [GMV, OTHER]
    field = fields[0]

    def stream(req):
        yield {"type": "ready"}
        context = yield {"type": "search"}
        assert context["selected_meaning"]["evidence_ref"] == field
        assert not context["ambiguity_candidates"]
        yield {
            "type": "sql",
            "sql": sql(field),
        }
        yield {"type": "completed"}

    state.chat_sandbox.stream = stream
    response = client.post(
        path + "/messages",
        json=dict(
            BODY,
            client_request_id="query-card",
            content=QUESTION,
            dialect="Doris",
        ),
    )
    frame = events(response)[-1]
    assert "hitl.clarification" in response.text, response.text[-800:]
    assert {o["key"] for o in frame["options"]} == set(fields)
    url = path + "/clarifications/" + frame["clarification_id"]
    plan = events(
        client.post(url + "/resolve", json=dict(expected_revision=0, selected_option_key=field))
    )
    assert plan[-1]["can_generate_sql"] and field == plan[-1]["selected_option_key"]
    response = client.post(url + "/continue", json=dict(expected_revision=1))
    assert "sql.validated" in response.text and "run.completed" in response.text, response.text[
        -500:
    ]

    event = next(e for e in events(response) if e.get("ready_to_execute"))
    base = path + "/messages/" + frame["message_id"]
    return client, base, event, factory


@pytest.mark.parametrize(("dialect", "source"), [("Doris", "doris_ai"), ("Presto", "presto-emr")])
def test_exact_confirmation_and_replay(card, monkeypatch, dialect, source):
    """#61, #70. The confirmed dialect controls routing, independent of the project default."""
    client, base, event, factory = card
    url = base + "/execute-query"
    summary = event["plan_summary"]
    sql = event["sql"]
    if dialect != summary["dialect"]:
        edited = data(
            client.post(base + "/revalidate-sql", json=dict(sql=event["sql"], dialect=dialect))
        )
        summary = edited["plan_summary"]
        sql = edited["normalized_sql"]
    assert summary["dialect"] == dialect
    assert summary["filters"] and summary["time_filters"]
    body = dict(version=summary["version"], sha256=summary["sha256"])
    assert client.post(url, json=body).status_code == 412
    key = secrets.token_urlsafe(24)
    data(client.put(KEY, json=dict(dev_key=key)))
    assert client.post(url, json=dict(body, sha256="0" * 64)).status_code == 409
    with ThreadPoolExecutor(2) as pool:
        responses = [pool.submit(client.post, url, json=body) for _ in range(2)]
        one, two = [data(r.result()) for r in responses]
    assert one == two and one["status"] == "queued"
    from semantica_agent.modules.iam.models import AuthAuditLog
    from semantica_agent.modules.query import worker
    from semantica_agent.modules.query.execution import Execution

    with factory() as db:
        job = db.scalars(select(Execution)).one().job_id
    state = client.app.state
    gateway = state.dtb_gateway_client
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    calls = []

    def submit(**kw):
        assert kw["agent_key"] == key and kw["sql"] == sql
        assert kw["data_source"] == source
        with factory() as db:
            assert db.scalar(select(AuthAuditLog).where(AuthAuditLog.action == "query_submit"))
        calls.append(1)
        return SubmitQueryResult(query_key="1234")

    def poll(**kw):
        assert kw["agent_key"] == key and kw["query_key"] == "1234"
        return PollQueryResult(
            completed=True,
            progress=1,
            total_count=4,
            columns=["amount"],
            rows=[{"amount": i} for i in range(4)],
        )

    gateway.submit_personal_query = submit
    gateway.poll_query_result = poll
    assert run_claimed_job(state.engine, job, settings=state.settings) == "succeeded"
    result = data(client.post(url, json=body))
    assert len(calls) == 1 and result["status"] == "completed" and result["row_count"] == 4
    assert data(client.get(base + "/queries"))["executions"] == [result]
    from semantica_agent.modules.distillation.interaction_traces import (
        InteractionTrace,
        bind_trace_scope,
    )

    with factory() as db:
        bind_trace_scope(db, "proj_dw", mode="review")
        attempts = (
            db.scalars(select(InteractionTrace).filter_by(turn_id=base.rsplit("/", 1)[-1]))
            .one()
            .sql_attempts
        )
        assert len(attempts) == (1 if dialect == "Doris" else 2)
        assert attempts[-1]["verified_status"] == "executed"
        assert attempts[-1]["query_exec_id"] == result["query_exec_id"]
        assert attempts[-1]["version"] == body["version"]
        assert all(a["verified_status"] == "validated" for a in attempts[:-1])
        assert key not in str(attempts) and "rows" not in str(attempts)
    assert key not in str(result) and "1234" not in str(result.get("query_key", ""))
    # #66. Replays and worker transitions keep one audit trail for the original request.
    with factory() as db:
        row = db.get(Execution, result["query_exec_id"])
        audits = db.scalars(select(AuthAuditLog).where(AuthAuditLog.target_id == row.query_exec_id))
        actions = []
        for entry in audits:
            assert entry.request_id == row.origin_request_id
            assert entry.actor_user_id == row.user_id
            assert entry.project_id == row.project_id and entry.release_id == row.release_id
            actions.append(entry.action)
        assert sorted(actions) == ["query_complete", "query_confirm", "query_submit"]


def test_edit_losing_android_revokes_old_confirmation(card):
    client, base, event, _ = card
    summary = event["plan_summary"]
    import re

    sql = re.sub(r"(?i) AND [`]?client_os[`]?\s*=\s*'android'", "", event["sql"])
    assert "android" not in sql
    assert (
        client.post(base + "/revalidate-sql", json=dict(sql=sql, dialect="Doris")).status_code
        == 422
    )
    assert (
        client.post(
            base + "/execute-query", json=dict(version=summary["version"], sha256=summary["sha256"])
        ).status_code
        == 409
    )


def _confirm(card):
    client, base, event, _ = card
    summary = event["plan_summary"]
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    payload = dict(version=summary["version"], sha256=summary["sha256"])
    return data(client.post(base + "/execute-query", json=payload))


def test_live_column_rename_and_recovery_without_republishing(warehouse, monkeypatch):
    from types import SimpleNamespace

    from native_query_helpers import GMV, OTHER, TABLES, sql
    from test_chat_shares import publish
    from warehouse_build_helpers import _next

    from semantica_agent.modules.distillation.feedback import Feedback
    from semantica_agent.modules.query import worker
    from semantica_agent.modules.query.execution import Execution

    card = make_card(warehouse)
    client, base, event, factory = card
    path, mid = base.split("/messages/")
    state = client.app.state
    gateway = SimpleNamespace()
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    submitted = []

    def submit(**kwargs):
        submitted.append(kwargs["sql"])
        kwargs["on_dispatch"]()
        return SubmitQueryResult(query_key=str(1000 + len(submitted)))

    gateway.submit_personal_query = submit
    gateway.poll_query_result = lambda **kw: PollQueryResult(
        completed=True, progress=1, total_count=1, columns=["amount"], rows=[{"amount": 1}]
    )

    def dispatch(receipt):
        with factory() as db:
            job = db.get(Execution, receipt["query_exec_id"]).job_id
        return run_claimed_job(state.engine, job, settings=state.settings)

    def confirm(url, summary):
        payload = dict(version=summary["version"], sha256=summary["sha256"])
        return data(client.post(url + "/execute-query", json=payload))

    preview = data(client.post(path + "/share-preview", json=dict(message_id=mid)))
    link = publish(client, path, dict(
        message_id=mid, expires_days=7, preview_digest=preview["preview_digest"]
    ))
    original = event["plan_summary"]
    confirmed = _confirm(card)
    column = next(
        row for row in warehouse[1].tables_rows
        if row["table_name"] == "eligible_orders" and row["column_name"] == "paid_cny"
    )
    column["column_name"] = "renamed_amount"
    _next(warehouse)
    assert data(client.get(link))["answer_summary"] == preview["answer_summary"]
    assert dispatch(confirmed) == "failed" and not submitted
    with factory() as db:
        failed = db.get(Execution, confirmed["query_exec_id"])
        assert failed.error_code == "QUERY_TARGET_INVALID"
    query = dict(sql=event["sql"], dialect="Doris")
    rejected = client.post(base + "/revalidate-sql", json=query)
    assert rejected.status_code == 422 and "paid_cny" in rejected.text

    def stream(req):
        yield {"type": "ready"}
        context = yield {"type": "search"}
        if context["can_generate_sql"]:
            yield {"type": "sql", "sql": sql(OTHER)}
        else:
            assert any(h["entity_ref"] == GMV for h in context["c_zone_hits"])
            yield {"type": "text", "text": "仍可解释出票成交额"}
        yield {"type": "completed"}

    state.chat_sandbox.stream = stream
    for index, title in enumerate(("出票成交额", "主飞成交额")):
        body = dict(
            BODY, client_request_id=f"b2-{index}", content="统计一月" + title, dialect="Doris"
        )
        response = client.post(path + "/messages", json=body)
        frames = events(response)
        assert "gap.reported" not in response.text and "run.completed" in response.text
        if title == "出票成交额":
            assert "仍可解释出票成交额" in response.text and "paid_cny" in response.text
            assert "sql.validated" not in response.text
        else:
            healthy = next(f["plan_summary"] for f in frames if f.get("ready_to_execute"))
            assert healthy["target_refs"] == [OTHER]
            healthy_url = path + "/messages/" + frames[0]["message_id"]
            assert dispatch(confirm(healthy_url, healthy)) == "succeeded"
            assert len(submitted) == 1 and TABLES[OTHER] in submitted[0]

    column["column_name"] = "paid_cny"
    _next(warehouse)
    restored = data(client.post(base + "/revalidate-sql", json=query))["plan_summary"]
    assert restored["release_id"] == original["release_id"]
    assert restored["dependency_digest"] != original["dependency_digest"]
    assert restored["version"] != original["version"]
    assert dispatch(confirm(base, restored)) == "succeeded"
    assert len(submitted) == 2 and TABLES[GMV] in submitted[1]
    with factory() as db:
        assert db.scalar(select(Feedback)) is None


def test_exact_replays_survive_history_and_only_unresolved_attempts_block_new_versions(card):
    from semantica_agent.modules.query.execution import Execution

    client, base, event, factory = card
    url = base + "/execute-query"
    key = _confirm(card)["query_exec_id"]
    for terminal in ("completed", "failed"):
        old = data(client.get(base + "/queries"))["plan"]["plan_summary"]
        replay = dict(version=old["version"], sha256=old["sha256"])
        with factory.begin() as db:
            db.get(Execution, key).status = terminal
        assert data(client.post(url, json=replay))["query_exec_id"] == key
        query = dict(sql=event["sql"], dialect="Doris")
        live = data(client.post(base + "/revalidate-sql", json=query))["plan_summary"]
        fresh = dict(version=live["version"], sha256=live["sha256"])
        assert client.post(url, json=replay).status_code == 409
        for status in ("queued", "submitting", "polling", "unknown", terminal):
            with factory.begin() as db:
                db.get(Execution, key).status = status
            result = client.post(url, json=fresh)
            if status == terminal:
                next_key = data(result)["query_exec_id"]
                assert next_key != key
                key = next_key
            else:
                expected = "QUERY_SUBMIT_UNKNOWN" if status == "unknown" else "QUERY_IN_PROGRESS"
                assert result.status_code == 409 and result.json()["code"] == expected


@pytest.mark.parametrize(
    "change", ["field", "disabled", "mapping", "permission", "release", "expire", "edit", "audit"]
)
def test_after_confirmation_changes_stop_before_gateway(card, monkeypatch, change):
    from semantica_agent.modules.builds.models import CurrentRelease
    from semantica_agent.modules.iam.models import IamUser
    from semantica_agent.modules.query import plans, worker
    from semantica_agent.modules.query.execution import Execution

    client, base, event, factory = card
    confirmed = _confirm(card)
    state = client.app.state
    gateway = state.dtb_gateway_client
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    calls = []
    gateway.submit_personal_query = lambda **kwargs: calls.append("submit")
    gateway.poll_query_result = lambda **kwargs: calls.append("poll")
    with factory.begin() as db:
        row = db.get(Execution, confirmed["query_exec_id"])
        job = row.job_id
        if change == "permission":
            db.get(IamUser, row.user_id).status = "disabled"
        elif change == "release":
            db.delete(db.get(CurrentRelease, row.project_id))
        elif change == "expire":
            plan = db.get(plans.QueryPlan, row.slot)
            plan.validation = dict(plan.validation, expires_at=1)
    if change == "field":
        from semantica_agent.modules.warehouse.models import ZoneBTableSnapshot

        with factory.begin() as db:
            row = db.get(Execution, confirmed["query_exec_id"])
            table = db.scalars(
                select(ZoneBTableSnapshot).filter_by(
                    batch_id=row.validation["batch"], table_fqn=row.validation["tables"][0]
                )
            ).one()
            db.delete(table)
    elif change in {"mapping", "disabled"}:
        original = plans.read_release

        def changed(*args, **kw):
            view = original(*args, **kw)
            if change == "disabled":
                view.manifest["quarantine"]["field:air_order.orders.pay_amount"] = ["已废弃"]
            else:
                view.manifest["c_commit"] = "new-mapping"
            return view

        monkeypatch.setattr(plans, "read_release", changed)
    elif change == "edit":
        edit = data(
            client.post(base + "/revalidate-sql", json=dict(sql=event["sql"], dialect="Doris"))
        )
        assert edit["plan_summary"]["version"] != confirmed["version"]
    elif change == "audit":
        from semantica_agent.modules.query import execution

        record = execution._record_audit

        def deny(*a, **kw):
            if kw["action"] == "query_submit":
                raise RuntimeError("audit unavailable")
            record(*a, **kw)

        monkeypatch.setattr(execution, "_record_audit", deny)
    result = run_claimed_job(state.engine, job, settings=state.settings)
    assert not calls
    assert result == "failed"
    with factory() as db:
        row = db.get(Execution, confirmed["query_exec_id"])
        assert row.status == "failed" and not row.query_key


def test_confirmation_audit_is_atomic_and_expired_plan_cannot_be_claimed(card, monkeypatch):
    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.iam.models import AuthAuditLog
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.query import execution, plans

    client, base, event, factory = card

    summary = event["plan_summary"]
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
    payload = dict(version=summary["version"], sha256=summary["sha256"])
    record = execution._record_audit

    def no_confirmation():
        with factory() as db:
            assert not db.scalar(select(execution.Execution))
            assert not db.scalar(select(BackgroundJob).where(BackgroundJob.kind == "query.execute"))
            assert not db.scalar(select(AuthAuditLog).where(AuthAuditLog.action == "query_confirm"))

    for stage in ("before", "inserted", "flushed"):

        def deny(db, stage=stage, **kw):
            if stage != "before":
                record(db, **kw)
            if stage == "flushed":
                db.flush()
            raise AppError(status_code=503, code="AUDIT", message="不可写")

        with monkeypatch.context() as scope:
            scope.setattr(execution, "_record_audit", deny)
            assert client.post(base + "/execute-query", json=payload).status_code == 503
        no_confirmation()

    now = plans._utc_now().replace(microsecond=0)
    monkeypatch.setattr(plans, "_utc_now", lambda: now)
    monkeypatch.setattr(execution, "_utc_now", lambda: now)
    cutoff = int(now.timestamp())
    for expiry in (1, cutoff - 1, cutoff, cutoff + 1):
        with factory.begin() as db:
            plan = db.scalar(
                select(execution.QueryPlan).where(execution.QueryPlan.chat_session.is_not(None))
            )
            plan.validation = dict(plan.validation, expires_at=expiry)
        reply = client.post(base + "/execute-query", json=payload)
        if expiry > cutoff:
            assert data(reply)["status"] == "queued"
        else:
            assert reply.status_code == 409 and reply.json()["code"] == "QUERY_PLAN_STALE"
            no_confirmation()
    assert client.get(base + "/queries?project_id=other").status_code == 404


def test_prevent_other_tabs_or_cross_project_confirmations(card, monkeypatch):
    from test_agent_runners_and_probes import _seed_user

    from semantica_agent.modules.query import worker
    from semantica_agent.modules.query.execution import Execution

    client, base, event, factory = card
    state = client.app.state
    peer = _seed_user(state.settings, user_id="other_admin", username="peer", role_id="admin")
    summary = event["plan_summary"]
    old = dict(version=summary["version"], sha256=summary["sha256"])
    assert client.get(base + "/queries", headers=peer).status_code == 404
    assert client.post(base + "/execute-query", json=old, headers=peer).status_code == 404
    assert (
        client.post(
            base + "/execute-query", json=old, headers={"X-Semantica-Project": "other"}
        ).status_code
        == 404
    )
    data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))

    def edit():
        plan = data(
            client.post(base + "/revalidate-sql", json=dict(sql=event["sql"], dialect="Presto"))
        )
        assert data(client.get(base + "/queries"))["plan"] == plan
        v = plan["plan_summary"]
        return dict(version=v["version"], sha256=v["sha256"])

    url = base + "/execute-query"
    fresh = edit()
    assert client.post(url, json=old).status_code == 409
    queued = data(client.post(url, json=fresh))
    with factory() as db:
        job = db.get(Execution, queued["query_exec_id"]).job_id
    gateway = state.dtb_gateway_client
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    calls = []

    def timeout(**kw):
        assert kw["data_source"] == "presto-emr"
        calls.append(1)
        raise TimeoutError

    gateway.submit_personal_query = timeout
    assert run_claimed_job(state.engine, job, settings=state.settings) == "needs_reconcile"
    assert data(client.post(url, json=fresh))["status"] == "unknown"
    assert client.post(url, json=edit()).json()["code"] == "QUERY_SUBMIT_UNKNOWN"
    assert calls == [1]


def test_deleting_a_session_never_orphans_a_live_query(card):
    from semantica_agent.modules.query.execution import Execution

    client, base, _, factory = card
    key = _confirm(card)["query_exec_id"]
    path = base.split("/messages/")[0]
    for status in ("queued", "submitting", "polling"):
        with factory.begin() as db:
            db.get(Execution, key).status = status
        response = client.delete(path)
        assert response.status_code == 409 and response.json()["code"] == "QUERY_IN_PROGRESS"
        assert data(client.get(base + "/queries"))["executions"][0]["status"] == status
    with factory.begin() as db:
        db.get(Execution, key).status = "completed"
    data(client.delete(path))
    assert client.get(base + "/queries").status_code == 404


def damage_evidence(db, release_id, ref):
    from semantica_agent.modules.builds.policy import baseline
    from semantica_agent.modules.distillation.models import DistillationRevision

    view = baseline(db, "proj_dw", release_id)
    review = view["asset_reviews"][ref]
    revision = db.scalars(
        select(DistillationRevision).filter_by(
            project_id="proj_dw", proposal_id=review["proposal_id"], revision=review["revision"]
        )
    ).one()
    original = revision.evidence_sha256
    revision.evidence_sha256 = "0" * 64
    return revision.revision_id, original


def test_dispatch_and_lock_time_disable(card, monkeypatch):
    from semantica_agent.modules.builds import dispatch
    from semantica_agent.modules.query import plans, worker
    from semantica_agent.modules.query.execution import Execution

    client, base, event, factory = card
    key = _confirm(card)["query_exec_id"]
    state = client.app.state
    with factory() as db:
        job = db.get(Execution, key).job_id
    queued = []
    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", lambda _, jid: queued.append(jid))
    dispatch.dispatch(state.engine, state.settings)
    dispatch.dispatch(state.engine, state.settings)
    assert queued.count(job) == 1
    jobs = "/api/v1/system/jobs"
    from test_agent_runners_and_probes import _seed_user

    peer = _seed_user(state.settings, user_id="other_admin", username="peer", role_id="admin")
    for headers in ({}, peer):
        assert not data(client.get(jobs + "?kind=query.execute", headers=headers))["total"]
        assert client.get(jobs + "/" + job, headers=headers).status_code == 404
    anonymous = client.build_request("GET", jobs + "/" + job)
    del anonymous.headers["authorization"]
    assert client.send(anonymous).status_code in (401, 404)
    original = plans.recheck

    def late(state, plan):
        result = original(state, plan)
        with factory.begin() as db:
            damage_evidence(db, plan.release_id, plan.validation["target_refs"][0])
        return result

    monkeypatch.setattr(plans, "recheck", late)
    gateway = state.dtb_gateway_client
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    gateway.submit_personal_query = lambda **kw: pytest.fail("禁用后不允许提交")
    assert run_claimed_job(state.engine, job, settings=state.settings) == "failed"
    assert data(client.get(base + "/queries"))["executions"][0]["status"] == "failed"


def test_lost_original_scope_blocks_revalidation(card):
    from sqlalchemy import delete

    from semantica_agent.modules.chat.models import ChatEvent

    client, base, event, factory = card
    with factory.begin() as db:
        db.execute(delete(ChatEvent).where(ChatEvent.event == "sql.validated"))
    assert (
        client.post(
            base + "/revalidate-sql", json=dict(sql=event["sql"], dialect="Doris")
        ).status_code
        == 409
    )
    assert not data(client.get(base + "/queries"))["plan"]
