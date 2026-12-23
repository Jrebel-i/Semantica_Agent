import json
from collections import Counter
from hashlib import sha256
from threading import Barrier

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import ZONE, stage
from test_document_snapshots import kb as kb
from test_semantic_pipeline import Local, prepare
from test_synthesis_checkpoints import dispatch
from test_synthesis_control import command
from test_synthesis_router import ROOT
from test_synthesis_tasks import TASKS, ok

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation import (
    investigation,
    semantic_batches,
    semantic_pipeline,
    synthesis,
    synthesis_worker,
)
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.documents.checkpoints import Checkpoints, Superseded
from semantica_agent.modules.documents.migrator import DualModelCallError
from semantica_agent.modules.documents.models import ZoneAMigrationCall, ZoneAMigrationTask
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job


def split_batches(kb, count, limit):
    engine, settings, run = prepare(kb, count)
    settings.synthesis_map_batches_per_job = limit
    verifier = semantic_batches.platform(engine, settings)[1]
    settings.platform_model_budgets[verifier.model] = verifier.window.model_copy(
        update={"output": 1350}
    )
    return engine, settings, run


def test_configured_allowance_applies_to_preview_and_execution(kb):
    engine, settings, run = split_batches(kb, 7, 16)
    assert ok(kb[0].post(TASKS + "/preview", json={"mode": "full"}))["batch_limit"] == 16
    client = Local()
    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=client, job=dispatch(kb[0], run, "start")
    )
    assert done.phase == "merged" and done.usage["batches"] == 7
    assert len(client.requests) == 14


class Crash(BaseException):
    pass


class Gateway:
    def __init__(self):
        self.requests = []
        self.barrier = None

    def complete(self, *, request, **kwargs):
        stage = json.loads(json.loads(request)["messages"][-1]["content"])["stage"]
        self.requests.append(stage)
        if self.barrier:
            self.barrier.wait(timeout=15)
            if stage == "audit_2":
                raise Crash
        return synthesis.Answer({"stage": stage}, {"prompt_tokens": 10, "completion_tokens": 5})


def spec(journal, stage):
    model = journal.calls.models[stage != "extract"]
    request = synthesis.serialize(
        model.window,
        model.model,
        "review",
        {"stage": stage},
        disable_thinking=model.disable_thinking,
    )
    return dict(
        stage=stage,
        request_bytes=request,
        inputs=["source"],
        model_spec=model,
        role=stage,
        count_map_batch=stage == "extract",
    )


def test_parallel_crash_replays_only_unverified_requests(kb):
    engine, settings, run = prepare(kb)
    gateway = Gateway()

    def restart():
        return records.Journal(semantic_batches.Calls(engine, settings, run, gateway), None)

    first = restart()
    primary = spec(first, "extract")
    assert first.run_call(**primary) == ({"stage": "extract"}, False)
    journal = restart()
    assert journal.run_call(**primary) == ({"stage": "extract"}, True)
    assert not journal.progressed
    specs = [spec(journal, name) for name in ("audit_1", "audit_2")]
    gateway.barrier = Barrier(2)
    with pytest.raises(Crash):
        journal.run_calls_parallel(specs)
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        rows = {
            row.stage: row
            for row in db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id))
        }
        assert rows["audit_1"].state == "verified" and rows["audit_2"].state == "sent"
        (failed,) = rows["audit_2"].request_ids
        assert failed not in rows["audit_1"].request_ids
        rows["audit_2"].attempts = [{"request": "different"}]
        assert list(records.pending_requests(db, live)) == [(failed, "unknown")]
        with pytest.raises(AppError) as exc:
            records.reconcile(db, live, ack=False)
        assert exc.value.status_code == 409 and exc.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
        assert exc.value.data == {"unconfirmed_request_ids": [failed]}
        records.reconcile(db, live, ack=True)
    gateway.barrier = None
    assert restart().run_calls_parallel(specs) == [
        ({"stage": "audit_1"}, True),
        ({"stage": "audit_2"}, False),
    ]
    assert Counter(gateway.requests) == {"extract": 1, "audit_1": 1, "audit_2": 2}
    with Session(engine) as db:
        usage = db.get(Run, run.run_id).usage
        assert usage["requests"] == 4 and usage["batches"] == 1


def test_parallel_pause_waits_for_both_receipts(kb):
    engine, settings, run = prepare(kb)
    job = dispatch(kb[0], run, "begin")
    with Session(engine) as db:
        live = db.get(Run, run.run_id)

    def pause():
        result = kb[0].post(ROOT + run.run_id + "/pause", json=command(live.version, "pause"))
        assert ok(result)["phase"] == "pausing"

    barrier = Barrier(2, action=pause, timeout=15)

    class Concurrent(Gateway):
        def complete(self, **kwargs):
            barrier.wait()
            return super().complete(**kwargs)

    journal = records.Journal(
        semantic_batches.Calls(engine, settings, live, Concurrent(), job), job
    )
    with pytest.raises(synthesis_worker.Paused):
        journal.run_calls_parallel([spec(journal, name) for name in ("audit_1", "audit_2")])
    with Session(engine) as db:
        saved = db.get(Run, run.run_id)
        assert saved.phase == "paused" and saved.usage["requests"] == 2
        assert list(db.scalars(select(records.BatchRecord.state))) == ["verified", "verified"]


def test_audit_envelope_uses_configured_reserve_and_response_limit(kb):
    from semantica_agent.request_budget import BudgetError

    engine, settings, run = prepare(kb)
    model = semantic_batches.platform(engine, settings)[1]
    settings.platform_model_budgets[model.model] = model.window.model_copy(
        update={"audit_output": 128, "audit_response_bytes": 8}
    )
    gateway = Gateway()
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    journal = records.Journal(calls, None)
    request = spec(journal, "red_audit_1")
    with pytest.raises(BudgetError):
        calls.invoke_request(
            calls.models[1], request["stage"], request["request_bytes"], key="invalid"
        )
    assert not gateway.requests
    request["request_bytes"] = semantic_batches.encoded(
        dict(json.loads(request["request_bytes"]), max_tokens=128)
    )
    with pytest.raises(BudgetError):
        journal.run_call(**request)
    assert gateway.requests == ["red_audit_1"]
    with Session(engine) as db:
        assert db.scalar(select(records.BatchRecord.state)) == "rejected"


def test_failed_enqueue_rolls_back_job_completion_and_continuation(kb, monkeypatch):
    from semantica_agent.modules.distillation import synthesis_control

    engine, settings, run = split_batches(kb, 2, 1)
    settings.synthesis_auto_continue = True
    job = dispatch(kb[0], run, "start")
    submit = synthesis_control.submit_job_in_session

    def interrupt(*args, **kwargs):
        submit(*args, **kwargs)
        raise Crash

    monkeypatch.setattr(synthesis_control, "submit_job_in_session", interrupt)
    with pytest.raises(Crash):
        semantic_pipeline.analyze(engine, settings, run.run_id, client=Local(), job=job)
    with Session(engine) as db:
        live = db.get(Run, run.run_id)
        assert live.version == job.payload["version"] and live.continuation_count == 0
        assert [j.state for j in jobs_for(db, run)] == ["running"]
        assert db.scalar(select(records.BatchRecord.state)) == "verified"


def test_settled_without_checkpoint_requires_ack_and_invalid_response_is_rejected(kb):
    engine, settings, run = prepare(kb)
    gateway = Gateway()
    journal = records.Journal(semantic_batches.Calls(engine, settings, run, gateway), None)
    request = spec(journal, "audit_1")

    def crash(_):
        raise Crash

    with pytest.raises(Crash):
        journal.run_call(**request, validate=crash)
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        (key,) = db.scalar(select(records.BatchRecord)).request_ids
        assert list(records.pending_requests(db, live)) == [(key, "settled")]
        with pytest.raises(AppError) as exc:
            records.reconcile(db, live, ack=False)
        assert exc.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
        records.reconcile(db, live, ack=True)
    with pytest.raises(KeyError):
        journal.run_call(**request, validate=lambda result: result["missing"])
    assert gateway.requests == ["audit_1"] * 3
    with Session(engine) as db:
        assert db.scalar(select(records.BatchRecord)).state == "rejected"
        records.reconcile(db, run, ack=False)
    with pytest.raises(synthesis.InvalidResponse):
        journal.run_call(**request)
    with Session(engine) as db, db.begin():
        db.get(Run, run.run_id).version += 1
    run.version += 1
    assert journal.run_call(**request)[1] is False


def jobs_for(db, run):
    return list(
        db.scalars(
            select(BackgroundJob)
            .filter_by(kind="synthesis")
            .where(BackgroundJob.dedupe_key.startswith(run.run_id + ":"))
        )
    )


def test_chained_jobs_commit_each_allocation_until_merged(kb, monkeypatch):
    engine, settings, run = split_batches(kb, 5, 2)
    settings.synthesis_auto_continue = True
    client = Local()
    monkeypatch.setattr(investigation, "HttpInvestigator", lambda *a, **kw: client)
    job = dispatch(kb[0], run, "start")
    for index, phase in enumerate(("queued", "queued", "merged")):
        outcome = synthesis_worker.execute(engine, settings, job)
        assert outcome.status == "succeeded" and outcome.result["phase"] == phase
        with Session(engine) as db:
            live = db.get(Run, run.run_id)
            current = db.get(BackgroundJob, job.job_id)
            assert current.state == "succeeded" and live.phase == phase
            assert live.continuation_count == min(index + 1, 2)
            jobs = jobs_for(db, run)
            if phase == "merged":
                assert len(jobs) == 3 and live.usage["batches"] == 5
                break
            assert outcome.result["continued"] and json.loads(current.result_json) == dict(
                run_id=run.run_id, phase="queued", version=live.version, continued=True
            )
            (next_id,) = [j.job_id for j in jobs if j.dedupe_key == f"{run.run_id}:{live.version}"]
        job = claim_job(engine, next_id)
    assert len(client.requests) == 10


def test_manual_resume_resets_continuation_window(kb):
    engine, settings, run = split_batches(kb, 3, 1)
    settings.synthesis_auto_continue = True
    settings.synthesis_max_continuations = 1
    job = dispatch(kb[0], run, "start")
    first = semantic_pipeline.analyze(engine, settings, run.run_id, client=Local(), job=job)
    with Session(engine) as db:
        (jid,) = [j.job_id for j in jobs_for(db, run) if j.job_id != job.job_id]
    assert first.phase == "queued"
    stopped = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=Local(), job=claim_job(engine, jid)
    )
    assert stopped.phase == "blocked" and "自动续扫上限" in stopped.blocker
    assert stopped.continuation_count == 1
    dispatch(kb[0], stopped, "again")
    with Session(engine) as db:
        assert db.get(Run, run.run_id).continuation_count == 0


@pytest.mark.parametrize("reason", ["invalid", "pause", "uncertain", "exhausted"])
def test_no_followup_when_unsafe(kb, reason):
    from semantica_agent.modules.distillation.budget_ledger import _Scope

    engine, settings, run = split_batches(kb, 3, 2)
    settings.synthesis_auto_continue = True
    job = dispatch(kb[0], run, "start")

    class Controlled(Local):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            if reason == "invalid":
                return {}
            if reason == "uncertain" and len(self.requests) == 3:
                raise TimeoutError
            if reason == "pause" and len(self.requests) == 1:
                response = kb[0].post(
                    ROOT + run.run_id + "/pause", json=command(job.payload["version"], "stop")
                )
                assert ok(response)["phase"] == "pausing"
            if reason == "exhausted" and len(self.requests) == 4:
                with Session(engine) as db, db.begin():
                    scope = db.get(_Scope, (run.project_id, run.task_id, "", ""))
                    scope.limits = dict(scope.limits, batches=2)
            return result

    if reason == "pause":
        with pytest.raises(synthesis_worker.Paused):
            semantic_pipeline.analyze(engine, settings, run.run_id, client=Controlled(), job=job)
    else:
        semantic_pipeline.analyze(engine, settings, run.run_id, client=Controlled(), job=job)
    with Session(engine) as db:
        assert len(jobs_for(db, run)) == 1
        assert db.get(Run, run.run_id).phase == ("paused" if reason == "pause" else "blocked")


@pytest.mark.parametrize(
    "outcomes", ["invalid,valid", "invalid,invalid", "invalid,json,valid", "json,invalid,json"]
)
def test_stage_one_validation_retry_receipts(kb, outcomes):
    client, _ = kb
    factory = create_session_factory(client.app.state.engine)
    response = client.post(
        ZONE + "/documents", files=[("files", ("source.md", "订单范围".encode(), "text/markdown"))]
    )
    task_id = ok(response)["items"][0]["task_id"]
    checkpoints = Checkpoints(factory, task_id, 1, "plan")
    calls = []
    sequence = outcomes.split(",")
    errors = {"invalid": "MODEL_RESPONSE_INVALID", "json": "MIGRATION_MODEL_INVALID_JSON"}

    def send(call_id):
        calls.append(call_id)
        outcome = sequence[len(calls) - 1]
        if outcome == "json":
            raise DualModelCallError(stage="extract", code=errors[outcome], message="invalid")
        return {"result": outcome}

    def validate(reply):
        if reply["result"] == "invalid":
            raise ValueError(f"  missing field {len(calls)}  ")

    def invoke():
        return checkpoints.invoke_call(
            1,
            "extract",
            "primary",
            "primary",
            sha256(b"extract").hexdigest(),
            lambda: None,
            send,
            validate_fn=validate,
        )

    if sequence[-1] == "valid":
        assert invoke() == {"result": "valid"}
        assert invoke() == {"result": "valid"}
    else:
        with pytest.raises(DualModelCallError) as caught:
            invoke()
        assert caught.value.code == errors[sequence[-1]]
        if sequence[-1] == "invalid":
            assert caught.value.message == "模型响应不完整"
    assert len(set(calls)) == len(calls) == len(sequence)
    with factory() as db:
        assert db.get(ZoneAMigrationTask, task_id).outstanding_call_id is None
        for call_id, outcome in zip(calls, sequence, strict=True):
            receipt = db.get(ZoneAMigrationCall, call_id)
            assert receipt.state == ("succeeded" if outcome == "valid" else "failed")
            assert receipt.error_code == errors.get(outcome)


def test_validation_retry_survives_reentry_and_is_request_scoped(kb):
    client, _ = kb
    factory = create_session_factory(client.app.state.engine)
    response = client.post(
        ZONE + "/documents", files=[("files", ("source.md", "订单范围".encode(), "text/markdown"))]
    )
    task_id = ok(response)["items"][0]["task_id"]
    calls = []

    def invoke(request, attempt=1):
        def send(call_id):
            calls.append(call_id)
            return {}

        with pytest.raises(DualModelCallError) as caught:
            Checkpoints(factory, task_id, attempt, "plan").invoke_call(
                1,
                "extract",
                "primary",
                "primary",
                sha256(request).hexdigest(),
                lambda: None,
                send,
                validate_fn=lambda reply: reply["required"],
            )
        assert caught.value.code == "MODEL_RESPONSE_INVALID"

    invoke(b"first")
    assert len(calls) == 2
    invoke(b"first")
    assert len(calls) == 3
    with factory.begin() as db:
        receipts = [db.get(ZoneAMigrationCall, key) for key in calls]
        assert json.loads(receipts[0].response_json) == {"invalid_response_retry_attempt": 1}
        assert all(r.response_json is None for r in receipts[1:])
    invoke(b"second")
    assert len(calls) == 5
    with factory.begin() as db:
        db.get(ZoneAMigrationTask, task_id).attempt_count = 2
    invoke(b"first", attempt=2)
    assert len(calls) == 7


@pytest.mark.parametrize("interruption", [TimeoutError, Crash])
def test_stage_one_reconciles_only_missing_call(kb, interruption):
    client, _ = kb
    factory = create_session_factory(client.app.state.engine)
    response = client.post(
        ZONE + "/documents", files=[("files", ("source.md", "订单范围".encode(), "text/markdown"))]
    )
    task_id = ok(response)["items"][0]["task_id"]
    checkpoints = Checkpoints(factory, task_id, 1, "plan")
    calls = []

    def invoke(name):
        def send(call_id):
            with factory() as db:
                assert db.get(ZoneAMigrationTask, task_id).outstanding_call_id == call_id
                assert db.get(ZoneAMigrationCall, call_id).state == "sent"
            calls.append(name)
            if name == "audit_2" and calls.count(name) == 1:
                raise interruption
            return {"result": name}

        return checkpoints.invoke_call(
            1, name, name, name, sha256(name.encode()).hexdigest(), lambda: None, send
        )

    for name in ("generate", "audit_1"):
        assert invoke(name) == {"result": name}
    with pytest.raises((DualModelCallError, Crash)) as exc:
        invoke("audit_2")
    if interruption is TimeoutError:
        assert exc.value.code == "MODEL_RESULT_UNKNOWN"
    with factory() as db:
        call_id = db.get(ZoneAMigrationTask, task_id).outstanding_call_id
        assert call_id
        assert db.get(ZoneAMigrationCall, call_id).state == (
            "unknown" if interruption is TimeoutError else "sent"
        )
    with pytest.raises(Superseded):
        invoke("audit_2")
    url = f"{ZONE}/migration-tasks/{task_id}/retry"
    assert client.post(url).status_code == 409
    retried = ok(client.post(url, params={"reconciled_call_id": call_id}))
    checkpoints = Checkpoints(factory, task_id, retried["attempt_count"], "plan")
    for name in ("generate", "audit_1", "audit_2"):
        assert invoke(name) == {"result": name}
    assert calls == ["generate", "audit_1", "audit_2", "audit_2"]
    with factory() as db:
        assert db.get(ZoneAMigrationTask, task_id).outstanding_call_id is None
        assert db.get(ZoneAMigrationCall, call_id).state == "unknown"

    def invalid(_):
        raise DualModelCallError(
            stage="repair", code="MIGRATION_MODEL_INVALID_JSON", message="invalid"
        )

    with pytest.raises(DualModelCallError):
        checkpoints.invoke_call(
            1, "repair", "", "primary", sha256(b"repair").hexdigest(), lambda: None, invalid
        )
    with factory() as db:
        receipt = db.scalar(select(ZoneAMigrationCall).filter_by(stage="repair"))
        assert receipt.state == "failed" and receipt.error_code == "MIGRATION_MODEL_INVALID_JSON"
        assert db.get(ZoneAMigrationTask, task_id).outstanding_call_id is None


def test_legacy_migration_persists_both_successful_receipts(kb):
    task = stage(kb[0])
    with Session(kb[0].app.state.engine) as db:
        calls = list(db.scalars(select(ZoneAMigrationCall).filter_by(task_id=task["task_id"])))
        assert sorted(c.stage for c in calls) == ["generate", "verify"]
        assert all(c.state == "succeeded" and json.loads(c.response_json) for c in calls)


def test_expired_abandoned_reservation_recovers_on_acknowledged_reconcile(kb):
    from datetime import UTC, datetime, timedelta

    from semantica_agent.modules.distillation.budget_ledger import Ledger, _Reservation

    engine, settings, run = prepare(kb)
    calls = semantic_batches.Calls(engine, settings, run, Local())
    journal = records.Journal(calls, None)
    spec = calls.models[0]
    req = synthesis.serialize(spec.window, spec.model, "sys", {"id": "abandoned"})
    token = "deadbeef"
    req_id = semantic_batches.request_id(run.run_id, token, "extract")
    ledger = Ledger(engine, run.project_id, run.task_id, run.run_id, req_id)
    ledger.reserve(f"{req_id}/model/1", rounds=1, input_tokens=100, output_tokens=50, timeout=10)
    with Session(engine) as db, db.begin():
        res = db.get(_Reservation, (run.project_id, run.task_id, f"{req_id}/model/1"))
        res.expires_at = datetime.now(UTC) - timedelta(seconds=5)
        db.add(
            records.BatchRecord(
                run_id=run.run_id,
                stage="extract",
                digest=sha256(b"abandoned").hexdigest(),
                ordinal=1,
                inputs=["s1"],
                state="sent",
                request_ids=[req_id],
                attempts=[{"job": None, "generation": 0, "version": run.version, "request": token}],
            )
        )
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        with pytest.raises(AppError) as err:
            records.reconcile(db, live, ack=False)
        assert err.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
        assert err.value.data == {"unconfirmed_request_ids": [req_id]}
        records.reconcile(db, live, ack=True)
    with Session(engine) as db:
        res = db.get(_Reservation, (run.project_id, run.task_id, f"{req_id}/model/1"))
        assert res.status == "unknown"
        row = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id, stage="extract"))
        assert row.state == "retry"
    assert req and journal


@pytest.mark.parametrize(
    ("body", "expected_exc"),
    [
        (b"not-json", semantic_batches.InvalidResponse),
        (
            json.dumps(
                {
                    "choices": [{"finish_reason": "length", "message": {"content": "{}"}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 10},
                }
            ).encode(),
            semantic_batches.ResponseBudgetError,
        ),
        (
            json.dumps(
                {
                    "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 999999},
                }
            ).encode(),
            semantic_batches.ResponseBudgetError,
        ),
        (
            json.dumps(
                {
                    "choices": [{"finish_reason": "stop", "message": {"content": None}}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": None},
                }
            ).encode(),
            semantic_batches.InvalidResponse,
        ),
        (
            json.dumps(
                {
                    "choices": [{"finish_reason": "stop", "message": {"content": '{"ok": true}'}}],
                    "usage": "bad-usage",
                }
            ).encode(),
            semantic_batches.InvalidResponse,
        ),
    ],
)
def test_http_received_invalid_responses_mark_batch_rejected(kb, body, expected_exc):
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        engine, settings, run = prepare(kb)
        url = f"http://127.0.0.1:{server.server_port}/v1"
        settings.approved_litellm_base_urls = f"{settings.approved_litellm_base_urls},{url}"
        from semantica_agent.modules.operations.models import PlatformModelConfig

        with Session(engine) as db, db.begin():
            db.get(PlatformModelConfig, "default").base_url = url
        calls = semantic_batches.Calls(engine, settings, run, client=None)
        journal = records.Journal(calls, None)
        spec = calls.models[0]
        req = synthesis.serialize(spec.window, spec.model, "sys", {"k": "v"})
        with pytest.raises(expected_exc):
            journal.run_call("extract", req, ["s1"], model_spec=spec)
        with Session(engine) as db:
            row = db.scalar(
                select(records.BatchRecord).filter_by(run_id=run.run_id, stage="extract")
            )
            assert row.state == "rejected"
            assert not list(records.pending_requests(db, db.get(Run, run.run_id)))
    finally:
        server.shutdown()
        server.server_close()


def test_reduce_invalid_and_preflight_failures_avoid_false_uncertain(kb):
    from semantica_agent.request_budget import BudgetError

    engine, settings, run = prepare(kb)

    class BadReduce(Local):
        def complete(self, **kwargs):
            return "not-a-dict"

    calls = semantic_batches.Calls(engine, settings, run, BadReduce())
    journal = records.Journal(calls, None)
    spec = calls.models[0]
    req = synthesis.serialize(spec.window, spec.model, "sys", {"rules": {"r1": []}})
    with pytest.raises(semantic_batches.InvalidResponse):
        journal.reduce("reduce", req)
    with Session(engine) as db:
        row = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id, stage="reduce"))
        assert row.state == "rejected"
        assert not list(records.pending_requests(db, db.get(Run, run.run_id)))

    bad_req = json.dumps(
        {
            "model": "wrong-model",
            "max_tokens": spec.window.output_reserve,
            "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "{}"}],
        }
    ).encode()
    with pytest.raises(BudgetError):
        journal.run_call("audit_1", bad_req, ["s1"], model_spec=spec)
    with Session(engine) as db:
        assert (
            db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id, stage="audit_1"))
            is None
        )

    from semantica_agent.modules.distillation.budget_ledger import Ledger, _Scope

    Ledger(engine, run.project_id, run.task_id, run.run_id, "seed")
    with Session(engine) as db, db.begin():
        scope = db.get(_Scope, (run.project_id, run.task_id, "", ""))
        scope.limits = dict(scope.limits, rounds=0)
    valid_req = synthesis.serialize(spec.window, spec.model, "sys", {"k": "budget"})
    with pytest.raises(semantic_batches.PreDispatchError):
        journal.run_call("audit_2", valid_req, ["s1"], model_spec=spec, count_map_batch=True)
    with Session(engine) as db:
        row = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id, stage="audit_2"))
        assert row.state == "retry" and row.request_ids == [] and row.attempts == []
        assert not list(records.pending_requests(db, db.get(Run, run.run_id)))


def test_auto_continue_stops_when_discovery_conflict_has_empty_rules(kb):
    from semantica_agent.modules.distillation.evidence_ledger import Evidence

    engine, settings, run = prepare(kb, 3)
    settings.synthesis_map_batches_per_job = 1
    settings.synthesis_auto_continue = True
    limits = settings.platform_model_budgets
    limits["qwen-max"] = limits["qwen-max"].model_copy(update={"output": 1350})
    with Session(engine) as db, db.begin():
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        rows[0].status = "CONFLICTED"
        rows[0].rules = []
    job = dispatch(kb[0], run, "conflict-empty")
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=Local(), job=job)
    assert done.phase == "blocked"
    with Session(engine) as db:
        assert len(jobs_for(db, run)) == 1


def test_per_request_cache_isolates_verification_metadata(kb):
    engine, settings, run = prepare(kb)
    hits = []

    class Counting(Local):
        def complete(self, **kwargs):
            hits.append(kwargs["request"])
            return {"verdict": "PASS", "n": len(hits)}

    calls = semantic_batches.Calls(engine, settings, run, Counting())
    journal = records.Journal(calls, None)
    spec = calls.models[0]
    req = synthesis.serialize(spec.window, spec.model, "sys", {"x": 1})
    r1, c1 = journal.run_call("audit_1", req, ["s1"], model_spec=spec, role="verifier_1")
    r2, c2 = journal.run_call("audit_1", req, ["s1"], model_spec=spec, role="verifier_1")
    r3, c3 = journal.run_call(
        "audit_1", req, ["s1"], model_spec=spec, role="verifier_1", repair_round=1
    )
    r4, c4 = journal.run_call("audit_1", req, ["s1"], model_spec=spec, role="verifier_2")
    assert not c1 and c2 and not c3 and not c4
    assert r1 == r2 and r1["n"] == 1 and r3["n"] == 2 and r4["n"] == 3 and len(hits) == 3
