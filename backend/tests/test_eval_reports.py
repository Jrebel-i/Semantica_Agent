"""S12 batch metrics, point actions and current citation visibility."""

import json
import os
from itertools import product
from types import SimpleNamespace

import pytest
from sqlalchemy import event, select
from sqlalchemy.orm import Session
from test_chat_runs import setup
from test_chat_sessions import chat as chat
from test_chat_sessions import data
from test_eval_runs import ROOT, START, approve, process
from test_job_properties import engine as engine
from test_postgres_projects import pg as pg

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build, RuntimeDisable
from semantica_agent.modules.chat import sandbox
from semantica_agent.modules.chat.models import ChatEvent, ChatRun
from semantica_agent.modules.evaluation import runs, scoring
from semantica_agent.modules.evaluation.gold import Gold
from semantica_agent.modules.evaluation.run_worker import _score, ready
from semantica_agent.modules.evaluation.runs import Batch, Task
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import (
    SubmitJobInput,
    submit_job_in_session,
    submit_jobs_in_session,
)


def test_report_averages_applicable_cases_once_for_every_subset(chat):
    """#68. A failed authorized pair counts, a pending or unauthorized pair does not."""
    client, _, _ = setup(chat)
    golds = [
        Gold(question="订单", references=["a", "a"], clarifications=["口径甲"]),
        Gold(question="退款", references=["b", "c"], clarifications=["口径乙"]),
        Gold(question="出票", expected_answer="出票日"),
        Gold(question="退票", expected_answer="退票日"),
    ]
    keys = [approve(client, gold.model_dump())["case_id"] for gold in golds]
    rid = data(client.post(ROOT, json=START))["run_id"]
    with Session(client.app.state.engine) as db:
        batch = db.get(Batch, rid)
        tasks = [db.get(Task, (rid, key)) for key in keys]
        states = ("completed", "failed", "unauthorized", "querying")
        for mask in product((False, True), repeat=4):
            for i, task in enumerate(tasks):
                task.status = states[i] if mask[i] else "queued"
                task.execution_ids = [f"gold{i}", f"candidate{i}"] if mask[i] and i != 2 else []
                task.report = {}
                if mask[i]:
                    task.report = scoring.score(
                        golds[i], refs=["a", "b"], choices=["口径甲"], answer="", k=8
                    )
                    if i == 0:
                        task.report["result_ok"] = True
            db.flush()
            report = runs.report(db, batch, client.app.state.settings)
            (summary,) = runs.summaries(db, [batch])
            assert summary.model_dump() == report.model_dump(
                include=set(runs.EvalSummary.model_fields)
            )
            assert summary.total == 4 and summary.failed == int(mask[1])
            assert summary.unauthorized == int(mask[2]) and summary.unfinished == 4 - sum(mask[:3])
            assert {i.case_id: i.recall_denominator for i in report.items} == dict(
                zip(keys, [1, 2, 0, 0], strict=True)
            )
            n = sum(mask[:2])
            for metric, total in (
                (report.recall, mask[0] + mask[1] / 2),
                (report.clarification, int(mask[0])),
                (report.consistency, int(mask[0])),
            ):
                assert metric.denominator == n and metric.value == (total / n if n else None)


def test_rejected_actions_do_not_fetch_any_journal_or_other_case(chat):
    client, _, _ = setup(chat)
    for n in range(2):
        approve(client, dict(question=f"订单 {n}", expected_answer="已出票"))
    run = data(client.post(ROOT, json=START))
    action = f"{ROOT}/{run['run_id']}/cases/{run['items'][0]['case_id']}"
    reads = []

    @event.listens_for(client.app.state.engine, "before_cursor_execute")
    def capture(conn, cursor, statement, params, context, many):
        if statement.startswith("SELECT"):
            reads.append(statement)

    for suffix, body in (("retry", None), ("confirm", dict(token="invalid"))):
        reads.clear()
        assert client.post(f"{action}/{suffix}", json=body).status_code == 409
        assert not any("chat_events" in sql for sql in reads)
        assert all(
            "eval_tasks.case_id =" in sql.split("WHERE")[-1] for sql in reads if "eval_tasks" in sql
        )


def test_report_sources_follow_turn_identity_and_cursor_ignoring_legacy_ledger(chat, monkeypatch):
    client, pi, _ = setup(chat)
    gold = Gold(question="订单口径", references=["a"])
    key = approve(client, gold.model_dump())["case_id"]
    rid = data(client.post(ROOT, json=START))["run_id"]
    monkeypatch.setattr(sandbox, "for_gateway", lambda *a, **kw: pi)
    assert process(client) == "succeeded"
    with Session(client.app.state.engine) as db:
        batch = db.get(Batch, rid)
        task = db.get(Task, (rid, key))
        run = db.get(ChatRun, task.turn_id)
        frame = db.scalar(select(ChatEvent).filter_by(run_id=run.run_id, event="tool.result"))
        source = dict(
            zone="C",
            ref="a",
            source_path="topic.md",
            anchor="p",
            start_line=1,
            end_line=2,
            release_id=run.release_id,
        )
        frame.payload = dict(
            citations=[
                source,
                dict(source, zone="A"),
                dict(source, source_path=None),
                dict(source, release_id="obsolete"),
                dict(source, ref="b"),
            ]
        )

        def refs():
            db.flush()
            (item,) = runs.report(db, batch, client.app.state.settings).items
            return [s.ref for s in item.sources]

        assert refs() == ["a", "b"]
        job = db.scalar(select(Build.job_id).filter_by(release_id=run.release_id))
        db.add(
            RuntimeDisable(
                project_id=batch.project_id, ref="b", reasons='["已禁用"]', source_job_id=job
            )
        )
        assert refs() == ["a", "b"]
        db.commit()
        assert _score(client.app.state, batch, task, gold)[0] == "completed"
        old = SimpleNamespace(turn_id=task.turn_id, case_id="replaced")
        with pytest.raises(AppError) as exc:
            _score(client.app.state, batch, old, gold)
        assert exc.value.code == "EVAL_SNAPSHOT_CHANGED"
        for name, wrong in (
            ("is_evaluation", False),
            ("release_id", "old"),
            ("project_id", "dw_alpha"),
            ("user_id", "other"),
            ("seq", frame.seq - 1),
        ):
            original = getattr(run, name)
            setattr(run, name, wrong)
            assert not refs(), name
            if name != "seq":
                db.commit()
                with pytest.raises(AppError) as exc:
                    _score(client.app.state, batch, task, gold)
                assert exc.value.code == "EVAL_SNAPSHOT_CHANGED"
            setattr(run, name, original)
            assert refs() == ["a", "b"]
        run.seq += 1
        db.add(
            ChatEvent(
                run_id=run.run_id,
                seq=run.seq,
                event="tool.result",
                payload=dict(citations=[dict(source, ref="c"), source]),
            )
        )
        assert refs() == ["a", "b", "c", "a"]
        report = runs.report(db, batch, client.app.state.settings)
        assert report.total == report.recall.denominator == 1


def test_ready_reads_only_scoped_task_state_and_rejects_replaced_jobs(chat):
    client, _, _ = setup(chat)
    key = approve(client, dict(question="订单口径", references=["a"]))["case_id"]
    rid = data(client.post(ROOT, json=START))["run_id"]
    engine = client.app.state.engine
    with Session(engine) as db:
        job = db.get(BackgroundJob, db.get(Task, (rid, key)).job_id)
        identity = dict(job_id=job.job_id, project_id=job.project_id, user_id=job.user_id)
        payload = dict(run_id=rid, case_id=key)
        reads = []

        @event.listens_for(db.connection(), "before_cursor_execute")
        def capture(conn, cursor, statement, params, context, many):
            reads.append(statement)

        for mask in product((False, True), repeat=5):
            values = {
                name: value if keep else "other"
                for (name, value), keep in zip((identity | payload).items(), mask, strict=True)
            }
            row = SimpleNamespace(**{key: values.pop(key) for key in identity})
            reads.clear()
            assert ready(db, row, values) is all(mask)
            assert len(reads) == 1
            assert "eval_tasks.report" not in reads[0] and "eval_runs.snapshot" not in reads[0]


def test_batch_jobs_keep_input_order_dedupe_scope_and_the_callers_transaction(engine):
    """Only (project, kind, key) determines active conflicts, never payload or user."""
    spec = SubmitJobInput(kind="evaluation.case", project_id="p", dedupe_key="b")
    other = spec.model_copy(update=dict(dedupe_key="a"))
    scoped = [
        spec,
        spec.model_copy(update=dict(project_id="q")),
        spec.model_copy(update=dict(kind="system.noop")),
        other.model_copy(
            update=dict(
                input_version="v2", idempotent=False, max_attempts=1, payload=dict(item="题")
            )
        ),
    ]
    with Session(engine) as db:
        assert not submit_jobs_in_session(db, [])
        batch = submit_jobs_in_session(db, scoped, user_id="owner")
        for job, request in zip(batch, scoped, strict=True):
            saved = db.get(BackgroundJob, job.job_id)
            assert (saved.user_id, job.state, job.attempt) == ("owner", "pending_dispatch", 0)
            assert json.loads(saved.payload_json) == request.payload
            for field in (
                "kind",
                "project_id",
                "dedupe_key",
                "max_attempts",
                "idempotent",
                "input_version",
            ):
                assert getattr(saved, field) == getattr(job, field) == getattr(request, field)
        with pytest.raises(AppError) as error:
            submit_job_in_session(db, spec)
        assert error.value.data == dict(existing_job_id=batch[0].job_id)
        db.rollback()
        assert not db.scalar(select(BackgroundJob))
        existing = submit_job_in_session(db, spec)
        changed = spec.model_copy(update=dict(payload=dict(changed=True)))
        for requests in ([other, changed], [changed, other], [other, other]):
            with pytest.raises(AppError) as conflict:
                submit_jobs_in_session(db, requests, user_id="another")
            assert conflict.value.code == "JOB_ALREADY_ACTIVE"
            if changed in requests:
                assert conflict.value.data == dict(existing_job_id=existing.job_id)
            assert db.scalars(select(BackgroundJob.job_id)).all() == [existing.job_id]
        db.get(BackgroundJob, existing.job_id).state = "succeeded"
        jobs = submit_jobs_in_session(db, [changed, other])
        assert len(jobs) == 2 and existing.job_id not in {j.job_id for j in jobs}


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="needs isolated PostgreSQL")
def test_competing_batches_cannot_commit_a_partial_outbox(pg):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    engine = pg[0].app.state.engine

    def race(pid, first):
        start = Barrier(2, timeout=30)

        def submit(keys):
            inputs = [SubmitJobInput(project_id=pid, kind=runs.KIND, dedupe_key=k) for k in keys]
            with Session(engine) as db, db.begin():
                start.wait()
                try:
                    if len(inputs) == 1:
                        submit_job_in_session(db, inputs[0])
                    else:
                        submit_jobs_in_session(db, inputs)
                except AppError as exc:
                    assert exc.code == "JOB_ALREADY_ACTIVE"
                    return exc.data["existing_job_id"]
                return None

        second = ["b", "a", "y"]
        with ThreadPoolExecutor(2) as pool:
            losses = list(pool.map(submit, [first, second]))
        assert losses.count(None) == 1
        with Session(engine) as db:
            rows = db.scalars(select(BackgroundJob).filter_by(project_id=pid)).all()
            assert {r.dedupe_key for r in rows} == set(first if losses[0] is None else second)
            assert next(k for k in losses if k) in {r.job_id for r in rows}

    race("single-vs-many", ["a"])
    race("reverse-order", ["x", "a", "b"])


def test_history_groups_keep_pending_deadlines_and_interrupted_jobs_separate(chat, monkeypatch):
    from datetime import UTC, datetime, timedelta, timezone

    client, _, _ = setup(chat)
    for n in range(8):
        approve(client, dict(question=f"订单 {n}", expected_answer="已出票"))
    rid = data(client.post(ROOT, json=START))["run_id"]
    now = datetime(2026, 3, 8, 10, tzinfo=UTC)
    with Session(client.app.state.engine) as db:
        batch = db.get(Batch, rid)
        tasks = db.scalars(select(Task).filter_by(run_id=rid)).all()
        for task, offset in zip(tasks[:5], (-1, 0, 0, 1, 1), strict=True):
            task.status = "pending_confirmation"
            deadline = (now + timedelta(microseconds=offset)).astimezone(
                timezone(timedelta(hours=-8))
            )
            task.report = dict(
                query=dict(
                    candidate_sql="SELECT 1",
                    gold_sql="SELECT 2",
                    dialect="Doris",
                    token="sample",
                    expires_at=deadline.isoformat(),
                )
            )
        for task, state in zip(tasks[5:], ("failed", "needs_reconcile", "running"), strict=True):
            task.status = "querying"
            db.get(BackgroundJob, task.job_id).state = state
        db.flush()
        for tick, expired in ((-2, 0), (0, 3), (2, 5)):
            clock = now + timedelta(microseconds=tick)
            monkeypatch.setattr(runs, "_utc_now", lambda clock=clock: clock)
            (summary,) = runs.summaries(db, [batch])
            assert summary.total == 8 and summary.failed == 2 + expired
            assert summary.unauthorized == 5 - expired and summary.unfinished == 1
            full = runs.report(db, batch, client.app.state.settings)
            assert summary.model_dump() == full.model_dump(
                include=set(runs.EvalSummary.model_fields)
            )


def test_start_rolls_back_every_task_on_a_late_active_key_conflict(chat, monkeypatch):
    from uuid import UUID

    from semantica_agent.modules.evaluation import run_router

    client, _, _ = setup(chat)
    for n in range(3):
        approve(client, dict(question=f"订单 {n}", expected_answer="已出票"))
    turns = [UUID(int=n) for n in range(1, 4)]
    engine = client.app.state.engine
    with Session(engine) as db, db.begin():
        occupied = submit_job_in_session(
            db,
            SubmitJobInput(
                kind=runs.KIND, project_id="kb_gamma", dedupe_key=turns[-1].hex + "-infer"
            ),
        )
    monkeypatch.setattr(run_router, "uuid4", iter(turns).__next__)
    first = client.post(ROOT, json=START)
    assert first.status_code == 409 and first.json()["code"] == "JOB_ALREADY_ACTIVE"
    with Session(engine) as db, db.begin():
        assert not db.scalar(select(Batch)) and not db.scalar(select(Task))
        (job,) = db.scalars(select(BackgroundJob).filter_by(kind=runs.KIND)).all()
        assert job.job_id == occupied.job_id
        job.state = "succeeded"
    monkeypatch.setattr(run_router, "uuid4", iter(turns).__next__)
    response = data(client.post(ROOT, json=START))
    assert response == data(client.post(ROOT, json=START))
    with Session(engine) as db:
        assert sorted(db.scalars(select(Task.turn_id))) == [t.hex for t in turns]
        jobs = db.scalars(
            select(BackgroundJob).filter_by(kind=runs.KIND, state="pending_dispatch")
        ).all()
        assert len(jobs) == response["total"] == 3
