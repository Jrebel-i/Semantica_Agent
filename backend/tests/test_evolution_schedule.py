"""Scheduled scans use the ordinary feedback outbox and the same platform worker."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select
from test_chat_runs import setup
from test_chat_sessions import chat as chat
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import database_session
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.distillation import scheduler
from semantica_agent.modules.distillation.feedback import Feedback
from semantica_agent.modules.distillation.interaction_traces import InteractionTrace
from semantica_agent.modules.distillation.investigation import HttpInvestigator
from semantica_agent.modules.iam.models import IamUser
from semantica_agent.modules.jobs.usecases import run_claimed_job


def admin(engine):
    with database_session(engine) as db:
        return db.scalar(select(IamUser.user_id).where(IamUser.role_id == "admin"))


def test_trace_replay_and_private_worker_context(chat, monkeypatch):
    client, _, _ = setup(chat)
    state = client.app.state
    engine = state.engine
    uid = admin(engine)
    attempts = [
        dict(sql="SELECT amount FROM sales", status="validation_failed"),
        dict(sql="SELECT net_amount FROM sales", status="executed"),
    ]

    def insert(key):
        now = datetime.now(UTC)
        with database_session(engine) as db:
            trace = InteractionTrace(
                trace_id=key * 32,
                user_id=uid,
                question="有效订单",
                answer="待核实的完整回答" * 90,
                project_id="kb_gamma",
                version=1,
                turn_id=key,
                session_id="test",
                source="external",
                release_id=db.get(CurrentRelease, "kb_gamma").release_id,
                sql_attempts=attempts,
                references_json=[],
                complete=True,
                completed_at=now,
                expires_at=now + timedelta(days=1),
            )
            db.add(trace)
            db.commit()
            return trace

    trace = insert("a")

    def scan(user=uid):
        return scheduler.run_once(
            engine,
            state.settings,
            project_id="kb_gamma",
            user_id=user,
            source="interaction",
            authorized=True,
        )

    with pytest.raises(AppError):
        scan("missing_actor")
    assert scan().queued == 1
    assert scan().queued == 0
    with database_session(engine) as db:
        item = db.scalars(select(Feedback).where(Feedback.channel == "conversation")).one()
        assert trace.answer not in str(item.details) and "SELECT" not in str(item.details)
        assert item.details["requires_manual_review"]
        job = item.job_id
    prompts = []

    def answer(self, **kwargs):
        prompts.append(json.loads(json.loads(kwargs["request"])["messages"][1]["content"]))
        return dict(definition=trace.answer, citations=[1])

    monkeypatch.setattr(HttpInvestigator, "complete", answer)
    run_claimed_job(engine, job, settings=state.settings)
    context = prompts[0]["interaction"]
    assert context["answer"] == trace.answer and context["question"] == trace.question
    assert context["sql_attempts"] == attempts
    assert trace.answer not in str(prompts[0]["sources"])
    with database_session(engine) as db:
        assert not db.get(Feedback, item.item_id).details["proposal_id"]
    second = insert("b")
    assert scan().queued == 1
    with database_session(engine) as db:
        next_job = db.scalar(select(Feedback.job_id).where(Feedback.job_id != job))
        db.get(InteractionTrace, second.trace_id).complete = False
        db.commit()
    run_claimed_job(engine, next_job, settings=state.settings)
    assert len(prompts) == 1


def test_bound_report_and_audit_feeds(warehouse, tmp_path, monkeypatch, capsys):
    from test_build_sources import prepare_warehouse
    from test_join_proofs import release
    from test_query_mapping import SALES

    client, _, factory, _ = warehouse
    prepare_warehouse(warehouse)
    release(warehouse)
    state = client.app.state
    file = tmp_path / "history.json"
    opts = dict(
        project_id="proj_dw",
        user_id=admin(state.engine),
        source="report",
        feed=file,
        min_frequency=2,
        authorized=True,
    )

    def run(**override):
        return scheduler.run_once(state.engine, state.settings, **dict(opts, **override))

    with pytest.raises(FileNotFoundError):
        run()
    for body in (b"{", b" " * 1048577):
        file.write_bytes(body)
        with pytest.raises(ValueError):
            run()
    records = [
        dict(
            source_id=str(i),
            occurred_at=datetime.now(UTC).isoformat(),
            dialect="Doris",
            sql=f"SELECT SUM(net_sales_amt) FROM {SALES} WHERE os_type='hidden-{i}'",
        )
        for i in range(2)
    ]

    def write(pid, source):
        file.write_text(json.dumps(dict(project_id=pid, source=source, records=records)))

    write("other", "report")
    with pytest.raises(ValueError):
        run()
    write("proj_dw", "report")
    with pytest.raises(ValueError):
        run(source="dtb_audit")
    with pytest.raises(ValueError):
        run(authorized=False)
    assert run(discovery=True).qualified == 1
    assert run(discovery=True).qualified == 0
    monkeypatch.setattr(scheduler, "get_settings", lambda: state.settings)
    monkeypatch.setattr(
        "sys.argv",
        [
            "scheduler",
            "--source",
            "report",
            "--feed",
            str(file),
            "--user-id",
            opts["user_id"],
            "--project-id",
            opts["project_id"],
            "--authorized",
            "--min-frequency",
            "2",
        ],
    )
    capsys.readouterr()
    assert scheduler.main() == 0
    output = capsys.readouterr().out
    assert "hidden" not in output and json.loads(output)["queued"] == 1
    assert run().queued == 0
    write("proj_dw", "dtb_audit")
    assert run(source="dtb_audit").queued == 0
    with factory() as db:
        item = db.scalars(select(Feedback).where(Feedback.channel == "coldstart")).one()
        assert item.trigger_count == 4
        assert "hidden" not in str(item.details)
        assert {"授权报表", "DTB 审计"} <= set(item.details["source_refs"])


def test_web_trace_uses_same_turn_correction_and_requires_independent_evidence(chat, monkeypatch):
    from test_agent_runners_and_probes import _seed_user
    from test_chat_runs import BODY, events
    from test_chat_sessions import data
    from test_distillation_scans import window

    client, _, path = setup(chat)
    state = client.app.state
    engine = state.engine
    event = events(client.post(path + "/messages", json=dict(BODY, content="有效订单")))[0]
    data(
        client.post(
            path + "/corrections",
            json=dict(
                message_id=event["message_id"],
                reason="范围待核实",
                expected_definition="已出票订单",
            ),
        )
    )
    path = "/api/v1/distillation/kb_gamma/conversation"
    payload = dict(window(), mode="interaction")
    viewer = _seed_user(state.settings, user_id="usr_viewer", username="viewer", role_id="user")
    assert client.post(path + "/extract", json=payload, headers=viewer).status_code == 403
    for bad in (dict(mode="mapped"), dict(authorized=False)):
        assert client.post(path + "/extract", json=dict(payload, **bad)).status_code == 422
    receipt = data(client.post(path + "/extract", json=payload))
    assert receipt["mode"] == "interaction" and receipt["queued"] == 1
    assert data(client.get(path + "/scans"))[0]["mode"] == "interaction"
    report = scheduler.run_once(
        engine,
        state.settings,
        project_id="kb_gamma",
        user_id=admin(engine),
        source="interaction",
        authorized=True,
    )
    assert report.queued == 0
    with database_session(engine) as db:
        item = db.scalars(select(Feedback).where(Feedback.channel == "conversation")).one()
    prompts = []

    def answer(self, **kwargs):
        prompt = json.loads(json.loads(kwargs["request"])["messages"][1]["content"])
        prompts.append(prompt["interaction"])
        return dict(definition="有效订单需已出票且非测试单。初版", citations=[1])

    monkeypatch.setattr(HttpInvestigator, "complete", answer)
    run_claimed_job(engine, item.job_id, settings=state.settings)
    assert prompts[0]["answer"] == "已出票且非测试单。"
    assert prompts[0]["corrections"][0]["reason"] == "范围待核实"
    assert prompts[0]["sql_attempts"] == []
    with database_session(engine) as db:
        assert db.get(Feedback, item.item_id).details["proposal_id"]
