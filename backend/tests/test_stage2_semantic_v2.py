import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier, Event
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from stage2_wire_fixtures import WireGateway, pointer, source_text
from test_document_snapshots import kb as kb
from test_native_plan import physical_item
from test_phase2_checkpoints import Crash, jobs_for
from test_semantic_pipeline import Local, prepare, reply
from test_sql_variant_integration import TABLE, setup_release
from test_sql_variant_integration import sources as sources
from test_sql_variant_integration import warehouse as warehouse
from test_synthesis_checkpoints import dispatch

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import (
    budget_ledger,
    semantic_batches,
    semantic_pipeline,
    semantic_reduce,
    synthesis,
    synthesis_worker,
)
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run, coverage
from semantica_agent.modules.iam.usecases import _as_utc
from semantica_agent.modules.jobs import usecases as jobs
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job
from semantica_agent.modules.operations.models import PlatformModelConfig


def setup(kb, count=1, dual=True, tails=None):
    engine, settings, run = prepare(kb, count, tails=tails)
    settings.stage2_verification_protocol = "semantic_v2"
    with Session(engine) as db, db.begin():
        config = db.get(PlatformModelConfig, "default")
        if dual:
            config.secondary_verify_model = "second"
            settings.platform_model_budgets["second"] = settings.platform_model_budgets[
                config.default_verify_model
            ]
    return engine, settings, run


class ScriptedGateway:
    def __init__(self, *replies):
        self.replies = iter(replies)
        self.timeouts = []

    def complete(self, *, timeout, **kwargs):
        self.timeouts.append(timeout)
        return next(self.replies)


def stage2_request(calls):
    model = calls.models[0]
    request = synthesis.serialize(
        model.window, model.model, "extract", {}, disable_thinking=model.disable_thinking
    )
    return dict(
        stage="extract", request_bytes=request, inputs=[], model_spec=model, count_map_batch=True
    )


@pytest.mark.parametrize(
    "configured,seconds,expected", [(300, 500, 300), (45, 120, 45), (300, 20, 20)]
)
def test_stage2_timeout_respects_configuration_and_remaining_budget(
    kb, monkeypatch, configured, seconds, expected
):
    engine, settings, run = setup(kb)
    settings.zone_a_migration_timeout_seconds = configured
    now = budget_ledger._utc_now()
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    budget_ledger.Ledger(
        engine,
        run.project_id,
        run.task_id,
        run.run_id,
        "seed",
        concept=budget_ledger.Limits(seconds, 256_000, 32_000, 12, 1),
    )
    gateway = ScriptedGateway({})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    records.Journal(calls, None).run_call(**stage2_request(calls))
    assert gateway.timeouts == [expected]


@pytest.mark.parametrize("first", [None, {"private": "invalid reply"}])
def test_stage2_validation_retry_bills_two_calls_and_one_map_batch(kb, first):
    engine, settings, run = setup(kb)
    gateway = ScriptedGateway(first, {"ok": True})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    journal = records.Journal(calls, None)

    def validate(reply):
        if reply != {"ok": True}:
            raise ValueError("private validation detail")

    spec = stage2_request(calls)
    assert journal.run_call(**spec, validate=validate) == ({"ok": True}, False)
    assert journal.run_call(**spec, validate=validate) == ({"ok": True}, True)
    assert journal.remaining == settings.synthesis_map_batches_per_job - 1
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state == "verified" and row.result == {"ok": True}
        assert [a["count_map_batch"] for a in row.attempts] == [True, False]
        assert len({a["request"] for a in row.attempts}) == 2
        assert row.usage["requests"] == 2 and row.usage["batches"] == 1


def test_stage2_strict_gateway_and_reasoning_metrics(kb, monkeypatch, caplog):
    import logging
    from contextlib import nullcontext
    from unittest.mock import MagicMock

    from semantica_agent.modules.distillation import investigation

    engine, settings, run = setup(kb)
    logger = logging.Logger(records.__name__)
    logger.addHandler(caplog.handler)
    monkeypatch.setattr(records, "logger", logger)
    response = MagicMock(status=200)
    conn = MagicMock()
    conn.getresponse.return_value = nullcontext(response)
    for scheme in ("HTTPConnection", "HTTPSConnection"):
        monkeypatch.setattr("http.client." + scheme, lambda *a, **kw: conn)

    def envelope(raw):
        return json.dumps(
            dict(
                choices=[dict(finish_reason="stop", message=dict(content=raw))],
                usage=dict(
                    prompt_tokens=5,
                    completion_tokens=4,
                    completion_tokens_details=dict(reasoning_tokens=3),
                ),
            )
        ).encode()

    bad = [
        '{"physical_evidence":[],"physical_evidence":[]}',
        '{"x":NaN}',
        '{"x":Infinity}',
        '{"x":-Infinity}',
    ]
    for raw in bad:
        response.read.return_value = envelope(raw)
        with pytest.raises(synthesis.InvalidResponse):
            investigation.HttpInvestigator(semantic=True).complete(
                base_url="https://example.invalid",
                model="fixture",
                api_key="",
                request=b'{"max_tokens":10}',
                timeout=5,
            )
    response.read.side_effect = [envelope(bad[0]), envelope('{"ok":true}')]
    calls = semantic_batches.Calls(engine, settings, run, None)
    answer, _ = records.Journal(calls, None).run_call(
        **stage2_request(calls), protocol_version="verify-v3"
    )
    assert answer == {"ok": True}
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert [a["usage"]["reasoning_tokens"] for a in row.attempts] == [3, 3]
        assert row.usage["output_tokens"] == 8
    assert any(
        getattr(r, "reasoning_tokens", None) == 3 and "reasoning_tokens=3" in r.getMessage()
        for r in caplog.records
    )


def test_reanalysis_reconciles_historical_parent_before_creating_child(kb):
    from test_synthesis_control import command, post

    engine, _, run = setup(kb)
    with Session(engine) as db, db.begin():
        parent = db.get(Run, run.run_id)
        parent.phase = "blocked"
        parent.config = dict(protocol="verify-v2", rules="semantic-v10")
        db.add(
            records.BatchRecord(
                run_id=run.run_id,
                stage="extract",
                digest="a" * 64,
                ordinal=0,
                inputs=[],
                state="sent",
                attempts=[dict(request="unknown")],
            )
        )
    body = command(run.version, "retry-parent")
    denied = post(kb[0], run, "reanalyze", body)
    assert (denied.status_code, denied.json()["code"]) == (409, "SYNTHESIS_USAGE_UNCERTAIN")
    with Session(engine) as db:
        assert db.get(Run, run.run_id).version == run.version
        assert db.scalar(select(Run).filter_by(previous_id=run.run_id)) is None
        assert db.scalar(select(BackgroundJob).filter_by(kind="synthesis")) is None
    accepted = post(kb[0], run, "reanalyze", dict(body, retry_uncertain=True))
    assert accepted.status_code == 200, accepted.text
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state == "retry" and row.attempts[-1]["reconciled"]
        child = db.scalars(select(Run).filter_by(previous_id=run.run_id)).one()
        job = db.scalars(select(BackgroundJob).filter_by(kind="synthesis")).one()
        assert json.loads(job.payload_json)["run_id"] == child.run_id


def test_stage2_rejected_attempt_diagnostics(kb, caplog, monkeypatch):
    import logging

    engine, settings, run = setup(kb)
    logger = logging.Logger(records.__name__)
    logger.addHandler(caplog.handler)
    monkeypatch.setattr(records, "logger", logger)
    private = "private document fragment"
    calls = semantic_batches.Calls(engine, settings, run, ScriptedGateway(None, {"text": private}))

    def reject(reply):
        raise ValueError(f"引文不属于冻结来源 '{reply['text']}'")

    with pytest.raises(ValueError, match="引文"):
        records.Journal(calls, None).run_call(**stage2_request(calls), validate=reject)
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state == "rejected" and row.result == {}
        assert [a.get("error_reason") for a in row.attempts] == [
            "invalid_structure",
            "quote_mismatch",
        ]
        assert private not in json.dumps(row.attempts)
    warnings = [r for r in caplog.records if getattr(r, "run_id", None) == run.run_id]
    assert [r.error_reason for r in warnings] == ["invalid_structure", "quote_mismatch"]
    assert all(r.stage == "extract" and r.model == calls.models[0].model for r in warnings)
    rendered = [r.getMessage() for r in warnings]
    assert f"run_id={run.run_id}" in rendered[0] and "error_reason=invalid_structure" in rendered[0]
    assert f"run_id={run.run_id}" in rendered[1] and "error_reason=quote_mismatch" in rendered[1]
    assert private not in " ".join(rendered) and private not in str([vars(r) for r in warnings])


def verifier_specs(calls):
    return [
        dict(
            stage="verify",
            request_bytes=synthesis.serialize(
                model.window, model.model, "verify", {}, disable_thinking=model.disable_thinking
            ),
            inputs=[],
            model_spec=model,
            role=model.model,
        )
        for model in calls.models[1:]
    ]


def persist_parallel_rejections(kb):
    engine, settings, run = setup(kb)
    ready = Barrier(2, timeout=10)
    recorded = Event()
    dispatched = []

    class Journal(records.Journal):
        def run_call(self, **spec):
            try:
                return super().run_call(**spec)
            except synthesis.ResponseBudgetError:
                recorded.set()
                raise

    class Gateway:
        def complete(self, *, model, **kwargs):
            dispatched.append(model)
            if len(dispatched) > 2:
                return {}
            ready.wait()
            if model == "second":
                assert recorded.wait(timeout=10)
                return None
            return {"text": "x" * calls.models[1].window.response_byte_limit}

    calls = semantic_batches.Calls(engine, settings, run, Gateway())
    with pytest.raises(synthesis.ResponseBudgetError):
        Journal(calls, None).run_calls_parallel(verifier_specs(calls))
    assert Counter(dispatched) == Counter(model.model for model in calls.models[1:])
    with Session(engine) as db:
        rows = {row.role: row for row in db.scalars(select(records.BatchRecord))}
        for row in rows.values():
            assert row.state == "rejected" and len(row.attempts) == 1
            assert row.attempts[0]["version"] == run.version
        assert rows[calls.models[1].model].attempts[0]["budget_error"] is True
        assert not rows["second"].attempts[0].get("budget_error")
    return engine, settings, run


def test_parallel_budget_failure_prevents_sibling_validation_retry(kb):
    persist_parallel_rejections(kb)


def test_failed_reservation_blocks_smaller_retry_before_snapshot(kb, monkeypatch):
    engine, settings, run = setup(kb)
    retry_registered = Event()
    snapshot_started = Event()
    retry_finished = Event()
    denied = []
    snapshot = budget_ledger.Ledger.snapshot

    def hold_failure(self):
        if retry_registered.is_set() and not snapshot_started.is_set():
            snapshot_started.set()
            assert retry_finished.wait(timeout=10)
        return snapshot(self)

    monkeypatch.setattr(budget_ledger.Ledger, "snapshot", hold_failure)

    class Journal(records.Journal):
        def _begin(self, *args, **kwargs):
            result = super()._begin(*args, **kwargs)
            if kwargs["role"] != "second":
                assert retry_registered.wait(timeout=10)
            elif kwargs["retry_error"] is not None:
                retry_registered.set()
                assert snapshot_started.wait(timeout=10)
            return result

        def run_call(self, **spec):
            try:
                return super().run_call(**spec)
            except synthesis.PreDispatchError:
                denied.append(spec["role"])
                raise
            finally:
                if spec["role"] == "second":
                    retry_finished.set()

    gateway = ScriptedGateway(None, {})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    large, small = verifier_specs(calls)
    large["request_bytes"] = large["request_bytes"] + b" " * 500
    limit = 2 * len(small["request_bytes"])
    assert len(large["request_bytes"]) > limit
    ledger = budget_ledger.Ledger(
        engine,
        run.project_id,
        run.task_id,
        run.run_id,
        "seed",
        concept=budget_ledger.Limits(120, limit, 128_000, 12, 2),
    )
    with pytest.raises(synthesis.PreDispatchError):
        Journal(calls, None).run_calls_parallel([large, small])
    assert snapshot_started.is_set() and retry_finished.is_set()
    assert denied == ["second", large["role"]]
    assert len(gateway.timeouts) == 1
    usage = ledger.snapshot()
    assert usage["task"]["requests"] == usage["concept"]["requests"] == 1
    assert usage["concept"]["failed_version"] == run.version


@pytest.mark.parametrize("direct", [False, True], ids=["oversized-reply", "gateway-error"])
def test_registered_retry_skips_reservation_after_sibling_budget_failure(kb, direct):
    engine, settings, run = setup(kb)
    retry_registered = Event()
    failure_committed = Event()
    dispatched = []

    class Journal(records.Journal):
        def _begin(self, *args, **kwargs):
            result = super()._begin(*args, **kwargs)
            if kwargs["role"] == "second" and kwargs["retry_error"] is not None:
                retry_registered.set()
                assert failure_committed.wait(timeout=10)
            return result

        def run_call(self, **spec):
            try:
                return super().run_call(**spec)
            except synthesis.ResponseBudgetError:
                failure_committed.set()
                raise

    class Gateway:
        def complete(self, *, model, **kwargs):
            dispatched.append(model)
            if model == "second":
                return None
            assert retry_registered.wait(timeout=10)
            if direct:
                raise synthesis.ResponseBudgetError("wire limit")
            return {"text": "x" * calls.models[1].window.response_byte_limit}

    calls = semantic_batches.Calls(engine, settings, run, Gateway())
    spec_a, spec_b = verifier_specs(calls)
    with pytest.raises(synthesis.ResponseBudgetError):
        Journal(calls, None).run_calls_parallel([spec_b, spec_a])
    assert retry_registered.is_set() and failure_committed.is_set()
    assert Counter(dispatched) == Counter([calls.models[1].model, "second"])
    with Session(engine) as db:
        assert len(db.scalars(select(budget_ledger._Reservation)).all()) == 2
        row = db.scalars(select(records.BatchRecord).filter_by(role="second")).one()
        assert row.state == "rejected" and len(row.attempts) == 1
        assert row.request_ids == []


@pytest.mark.parametrize("failure", ["gateway", "preflight"])
def test_registered_retry_denied_at_reservation_on_sibling_failure(kb, monkeypatch, failure):
    engine, settings, run = setup(kb)
    registered, resume = Event(), Event()
    dispatched, denied = [], []
    reserve = budget_ledger.Ledger.reserve
    settle = budget_ledger.Ledger.settle

    def hold_retry(self, key, **kwargs):
        if dispatched != ["second"] or registered.is_set():
            return reserve(self, key, **kwargs)
        registered.set()
        assert resume.wait(timeout=10)
        try:
            return reserve(self, key, **kwargs)
        except synthesis.PreDispatchError:
            denied.append(key)
            raise

    def release_at_settlement(self, key, **kwargs):
        settle(self, key, **kwargs)
        if registered.is_set() and not resume.is_set():
            resume.set()
            assert isinstance(retry.exception(timeout=10), synthesis.PreDispatchError)

    class Gateway:
        def complete(self, *, model, **kwargs):
            dispatched.append(model)
            if model == "second":
                return None
            raise synthesis.ResponseBudgetError("wire limit")

    class Calls(semantic_batches.Calls):
        def preflight_request(self, model, stage, request):
            if failure == "preflight" and model.model != "second":
                with Session(engine) as db:
                    if db.scalar(select(records.BatchRecord).filter_by(role=model.model)):
                        raise synthesis.BudgetError("input limit")
            return super().preflight_request(model, stage, request)

    monkeypatch.setattr(budget_ledger.Ledger, "reserve", hold_retry)
    monkeypatch.setattr(budget_ledger.Ledger, "settle", release_at_settlement)
    calls = Calls(engine, settings, run, Gateway())
    journal = records.Journal(calls, None)
    first, second = verifier_specs(calls)
    with ThreadPoolExecutor(max_workers=1) as pool:
        retry = pool.submit(journal.run_call, **second)
        try:
            assert registered.wait(timeout=10)
            if failure == "gateway":
                with pytest.raises(synthesis.ResponseBudgetError):
                    journal.run_call(**first)
                assert resume.is_set()
            else:
                with pytest.raises(synthesis.PreDispatchError):
                    journal.run_call(**first)
                with Session(engine) as db:
                    row = db.scalars(
                        select(records.BatchRecord).filter_by(role=first["role"])
                    ).one()
                    assert row.usage["pre_dispatch_budget_version"] == run.version
                    assert (
                        budget_ledger.concept_failed_version(
                            db, run.project_id, run.task_id, run.run_id
                        )
                        is None
                    )
        finally:
            resume.set()
        with pytest.raises(synthesis.PreDispatchError):
            retry.result(timeout=10)
    assert len(denied) == 1
    assert dispatched == (["second", first["role"]] if failure == "gateway" else ["second"])
    with Session(engine) as db:
        reservations = set(db.scalars(select(budget_ledger._Reservation.request_id)))
        assert denied[0] not in reservations and len(reservations) == len(dispatched)


def test_parallel_budget_failure_blocks_both_orders_after_worker_restart(kb):
    engine, settings, run = persist_parallel_rejections(kb)
    gateway = ScriptedGateway({}, {})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    spec_a, spec_b = verifier_specs(calls)
    for specs in ([spec_b, spec_a], [spec_a, spec_b]):
        with pytest.raises(synthesis.ResponseBudgetError):
            records.Journal(calls, None).run_calls_parallel(specs)
        assert gateway.timeouts == []


def test_parallel_pre_dispatch_error_prevents_sibling_validation_retry(kb):
    engine, settings, run = setup(kb)
    in_flight = Event()
    denied = Event()
    dispatched = []

    class Calls(semantic_batches.Calls):
        def invoke_request(self, model, *args, **kwargs):
            if model.model != "second":
                assert in_flight.wait(timeout=10)
                raise synthesis.PreDispatchError("reservation denied")
            return super().invoke_request(model, *args, **kwargs)

    class Journal(records.Journal):
        def run_call(self, **spec):
            try:
                return super().run_call(**spec)
            except synthesis.PreDispatchError:
                denied.set()
                raise

    class Gateway:
        def complete(self, *, model, **kwargs):
            dispatched.append(model)
            in_flight.set()
            assert denied.wait(timeout=10)
            return None

    calls = Calls(engine, settings, run, Gateway())
    with pytest.raises(synthesis.PreDispatchError, match="reservation denied"):
        Journal(calls, None).run_calls_parallel(verifier_specs(calls))
    assert dispatched == ["second"]
    with Session(engine) as db:
        rows = {row.role: row for row in db.scalars(select(records.BatchRecord))}
        unsent = rows[calls.models[1].model]
        assert unsent.state == "retry" and unsent.attempts == [] and unsent.request_ids == []
        assert rows["second"].state == "rejected" and len(rows["second"].attempts) == 1

    gateway = ScriptedGateway({}, {})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    spec_a, spec_b = verifier_specs(calls)
    for specs in ([spec_b, spec_a], [spec_a, spec_b]):
        with pytest.raises(synthesis.PreDispatchError):
            records.Journal(calls, None).run_calls_parallel(specs)
        assert gateway.timeouts == []

    with Session(engine) as db, db.begin():
        db.get(Run, run.run_id).version += 1
    run.version += 1
    results = records.Journal(calls, None).run_calls_parallel([spec_a, spec_b])
    assert results == [({}, False), ({}, False)]
    assert len(gateway.timeouts) == 2


def run_parallel_with_pending_pause(kb, expected_error, *, dual=True):
    from test_synthesis_control import command, post

    engine, settings, run = setup(kb, dual=dual)
    job = dispatch(kb[0], run, "start")
    with Session(engine) as db:
        run = db.get(Run, run.run_id)
    ready = Barrier(2 if dual else 1, timeout=10)
    dispatched = []

    class Gateway:
        def complete(self, *, model, **kwargs):
            dispatched.append(model)
            ready.wait()
            if not dual or model == "second":
                response = post(kb[0], run, "pause", command(run.version, "pause"))
                assert response.json()["data"]["phase"] == "pausing"
                if expected_error is TimeoutError:
                    raise TimeoutError
                if expected_error is synthesis.ResponseBudgetError:
                    return {"text": "x" * calls.models[-1].window.response_byte_limit}
                return None
            return {"ok": True}

    calls = semantic_batches.Calls(engine, settings, run, Gateway(), job)
    journal = records.Journal(calls, job)
    with pytest.raises(expected_error):
        journal.run_calls_parallel(verifier_specs(calls))
    assert Counter(dispatched) == Counter(model.model for model in calls.models[1:])
    return engine, run


def test_parallel_validation_failure_honors_pending_pause(kb):
    from semantica_agent.modules.distillation.synthesis_worker import Paused

    engine, run = run_parallel_with_pending_pause(kb, Paused)
    with Session(engine) as db:
        paused = db.get(Run, run.run_id)
        assert paused.phase == "paused" and paused.version == run.version + 1
        assert sorted(db.scalars(select(records.BatchRecord.state))) == ["rejected", "verified"]


@pytest.mark.parametrize(
    "error,state", [(TimeoutError, "sent"), (synthesis.ResponseBudgetError, "rejected")]
)
def test_parallel_worker_error_precedes_pending_pause(kb, error, state):
    engine, run = run_parallel_with_pending_pause(kb, error)
    with Session(engine) as db:
        current = db.get(Run, run.run_id)
        assert current.phase == "queued" and current.version == run.version
        rows = db.scalars(select(records.BatchRecord)).all()
        assert sorted(row.state for row in rows) == [state, "verified"]
        if error is synthesis.ResponseBudgetError:
            rejected = next(row for row in rows if row.state == "rejected")
            assert rejected.attempts[-1]["budget_error"] is True


def test_single_verifier_budget_error_precedes_pending_pause(kb):
    engine, run = run_parallel_with_pending_pause(kb, synthesis.ResponseBudgetError, dual=False)
    with Session(engine) as db:
        current = db.get(Run, run.run_id)
        assert current.phase == "queued" and current.version == run.version
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state == "rejected" and row.attempts[-1]["budget_error"] is True


def test_response_budget_error_prevents_retry_after_journal_restart(kb):
    engine, settings, run = setup(kb)
    oversized = {}
    gateway = ScriptedGateway(oversized, {"ok": True})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    oversized["text"] = "x" * calls.models[0].window.response_byte_limit
    spec = stage2_request(calls)
    for _ in range(2):
        with pytest.raises(synthesis.ResponseBudgetError):
            records.Journal(calls, None).run_call(**spec)
        assert len(gateway.timeouts) == 1
        with Session(engine) as db:
            row = db.scalars(select(records.BatchRecord)).one()
            assert row.state == "rejected" and len(row.attempts) == 1
            assert row.attempts[0]["budget_error"] is True


def test_stage2_validation_retry_limit_survives_journal_restart_per_version(kb):
    engine, settings, run = setup(kb)
    gateway = ScriptedGateway(None, None, {"ok": True})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    spec = stage2_request(calls)
    for _ in range(2):
        with pytest.raises(synthesis.InvalidResponse):
            records.Journal(calls, None).run_call(**spec)
        assert len(gateway.timeouts) == 2
        with Session(engine) as db:
            row = db.scalars(select(records.BatchRecord)).one()
            assert row.state == "rejected" and row.result == {}
            assert [a["version"] for a in row.attempts] == [run.version, run.version]
    with Session(engine) as db, db.begin():
        db.get(Run, run.run_id).version += 1
    run.version += 1
    assert records.Journal(calls, None).run_call(**spec) == ({"ok": True}, False)
    assert len(gateway.timeouts) == 3


@pytest.mark.parametrize("reserved", [False, True])
def test_interrupted_validation_retry_requires_receipt_to_be_uncertain(kb, monkeypatch, reserved):
    from semantica_agent.core.errors import AppError

    engine, settings, run = setup(kb)
    gateway = ScriptedGateway(None, {"ok": True})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    spec = stage2_request(calls)
    reserve = budget_ledger.Ledger.reserve

    def interrupt_retry(self, key, **kwargs):
        if gateway.timeouts:
            if reserved:
                reserve(self, key, **kwargs)
            raise Crash
        return reserve(self, key, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(budget_ledger.Ledger, "reserve", interrupt_retry)
        with pytest.raises(Crash):
            records.Journal(calls, None).run_call(**spec)
    with Session(engine) as db, db.begin():
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state == "sent" and len(row.attempts) == 2
        (req_id,) = row.request_ids
        if reserved:
            with pytest.raises(AppError) as error:
                records.reconcile(db, run, ack=False)
            assert error.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
            assert error.value.data["unconfirmed_request_ids"] == [req_id]
            return
        records.reconcile(db, run, ack=False)
        assert row.state == "rejected" and len(row.attempts) == 1 and row.request_ids == []
    assert records.Journal(calls, None).run_call(**spec) == ({"ok": True}, False)
    assert len(gateway.timeouts) == 2


def test_stage2_retry_reservation_denied_preserves_rejection(kb):
    engine, settings, run = setup(kb)
    budget_ledger.Ledger(
        engine,
        run.project_id,
        run.task_id,
        run.run_id,
        "seed",
        concept=budget_ledger.Limits(120, 256_000, 32_000, 12, 1, rounds=1),
    )
    gateway = ScriptedGateway(None)
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    with pytest.raises(synthesis.PreDispatchError):
        records.Journal(calls, None).run_call(**stage2_request(calls))
    assert len(gateway.timeouts) == 1
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state == "rejected" and row.request_ids == []
        assert len(row.attempts) == 1 and row.attempts[0]["count_map_batch"]
        assert row.usage["requests"] == 1


def test_stage2_rejected_replies_keep_private_details_out_of_status(kb):
    engine, settings, run = setup(kb, dual=False)
    gateway = ScriptedGateway({"private": "raw reply"}, {"private": "raw reply"})
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "blocked" and len(gateway.timeouts) == 2
    with Session(engine) as db:
        reason = db.scalars(select(Evidence)).one().reason
        assert done.blocker and reason
        for detail in ("private", "raw reply", "validation error"):
            assert detail not in done.blocker and detail not in reason


class Gateway(WireGateway):
    def __init__(self, relation="EQUIVALENT", mutation=None, crash=False):
        self.calls = []
        self.relation = relation
        self.mutation = mutation
        self.crash = crash

    def respond(self, *, request, model, **kwargs):
        body = json.loads(request)
        system, user = body["messages"]
        payload = json.loads(user["content"])
        name = next(
            k
            for k in (
                "InventoryWireV3",
                "AuditWireV3",
                "ReduceRelationResponse",
                "Stage2ExtractWireV3",
            )
            if k in system["content"]
        )
        self.calls.append((model, name, payload))
        if name == "InventoryWireV3":
            assert set(payload) == {"target", "sources"}
            assert all(
                {"id", "rows"} <= set(s) <= {"id", "rows", "literals"} for s in payload["sources"]
            )
            return dict(
                inventories=[
                    dict(
                        source_id=s["id"],
                        obligations=[
                            dict(
                                kind="EXCEPTION",
                                polarity="EXCLUDED",
                                evidence=pointer(s, "非测试单"),
                            )
                        ],
                    )
                    for s in payload["sources"]
                ]
            )
        if name == "AuditWireV3":
            assert set(payload) == {"target", "sources"}
            if self.crash and model == "second":
                self.crash = False
                raise Crash
            return dict(
                verdicts=[
                    dict(
                        source_id=s["id"],
                        verdict="PASS",
                        dispositions=[
                            dict(
                                obligation_id=o["id"],
                                disposition="COVERED",
                                claim_ids=[c["id"] for c in s["claims"]],
                            )
                            for o in s["own_inventory"]
                        ],
                    )
                    for s in payload["sources"]
                ]
            )
        if name == "ReduceRelationResponse":
            return dict(
                relations=[
                    dict(left_id=a, right_id=b, relation=self.relation) for a, b in payload["pairs"]
                ]
            )
        data = reply(
            dict(payload, sources=[dict(s, text=source_text(s)) for s in payload["sources"]])
        )
        for i, c in enumerate(data["core_definitions"]):
            r = c["rule"]
            r["assertion"] = (
                "出票且非测试的订单有效" if not i else "有效订单指排除测试单后的出票订单"
            )
            if "不含税" in c["quote"]:
                r["assertion"] += "，不含税"
            if self.mutation == "skip":
                c["rule"] = dict(
                    target=r["target"],
                    statement_type="skip",
                    assertion="无业务信息",
                    business_domain=r["business_domain"],
                    applicable_scope=r["applicable_scope"],
                )
            if self.mutation in ("exception", "negation"):
                r.update(
                    assertion="已出票" if self.mutation == "exception" else "测试单有效",
                    exceptions=[],
                )
            if self.mutation == "comparison":
                r.update(statement_type="formula", assertion="金额 >= 100", formula="金额 >= 100")
                data["formulas_and_grains"].append(c)
                data["core_definitions"].remove(c)
            if self.mutation == "date":
                r.update(effective_from="2026-01-01")
        return data


def test_analyze_pauses_between_parallel_verifier_registrations(kb, monkeypatch):
    from test_synthesis_control import command, post

    engine, settings, run = setup(kb)
    job = dispatch(kb[0], run, "start")
    pause_requested = Event()
    second_checked = Event()
    begin = records.Journal._begin

    def wait_for_pause(self, key, *args, **kwargs):
        if key[1] != "inv_2":
            return begin(self, key, *args, **kwargs)
        assert pause_requested.wait(timeout=10)
        try:
            return begin(self, key, *args, **kwargs)
        finally:
            second_checked.set()

    monkeypatch.setattr(records.Journal, "_begin", wait_for_pause)

    class PausingGateway(Gateway):
        def respond(self, *, model, **kwargs):
            result = super().respond(model=model, **kwargs)
            if "inventories" in result and model != "second":
                response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
                assert response.json()["data"]["phase"] == "pausing"
                pause_requested.set()
                assert second_checked.wait(timeout=10)
            return result

    gateway = PausingGateway()
    with pytest.raises(synthesis_worker.Paused):
        semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    assert second_checked.is_set()
    assert all(model != "second" for model, _, _ in gateway.calls)
    with Session(engine) as db:
        assert db.get(Run, run.run_id).phase == "paused"
        rows = db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)).all()
        assert all(row.state != "sent" for row in rows)
        assert [row.state for row in rows if row.stage == "inv_1"] == ["verified"]
        assert all(row.stage != "inv_2" for row in rows)


@pytest.mark.parametrize("dual", [False, True], ids=["single_budget", "parallel_timeout"])
def test_analyze_verifier_failure_precedes_pending_pause(kb, dual):
    from test_synthesis_control import command, post

    engine, settings, run = setup(kb, dual=dual)
    job = dispatch(kb[0], run, "start")
    ready = Barrier(2 if dual else 1, timeout=10)
    pauses = []

    class PausingGateway(Gateway):
        def respond(self, *, request, model, **kwargs):
            result = super().respond(request=request, model=model, **kwargs)
            if "inventories" in result:
                ready.wait()
                if not dual or model == "second":
                    response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
                    pauses.append(response.json()["data"]["phase"])
                    if dual:
                        raise TimeoutError
                    raise synthesis.ResponseBudgetError("usage overrun")
            return result

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=PausingGateway(), job=job)
    assert pauses == ["pausing"]
    assert done.phase == "blocked"
    with Session(engine) as db:
        assert db.get(Run, run.run_id).phase == "blocked"
        rows = {row.stage: row for row in db.scalars(select(records.BatchRecord))}
        if dual:
            assert rows["inv_2"].state == "sent"
            assert rows["inv_1"].state == "verified"
        else:
            assert "预算" in done.blocker
            assert rows["inv_1"].state == "rejected"
            assert rows["inv_1"].attempts[-1]["budget_error"] is True


def replace_expired_job(engine, job):
    with Session(engine) as db, db.begin():
        db.get(BackgroundJob, job.job_id).lease_until = budget_ledger._utc_now() - timedelta(
            seconds=1
        )
    replacement = claim_job(engine, job.job_id)
    assert replacement.attempt == job.attempt + 1 and replacement.payload == job.payload
    assert replacement.lease_token != job.lease_token
    return replacement


@pytest.mark.parametrize("stage", ["map", "verify"])
def test_legacy_takeover_denies_reservation_before_dispatch(kb, monkeypatch, stage):
    engine, settings, run = prepare(kb)
    assert "stage2_verification_protocol" not in settings.model_fields_set
    job = dispatch(kb[0], run, "start")
    gateway = Local()
    prior_calls = int(stage == "verify")
    reserve = budget_ledger.Ledger.reserve
    denied = []
    replacement = None

    def takeover_before_reservation(self, key, **kwargs):
        nonlocal replacement
        if len(gateway.requests) != prior_calls:
            return reserve(self, key, **kwargs)
        with Session(engine) as db:
            row = db.scalars(select(records.BatchRecord)).one()
            assert row.state == "sent" and key == f"{row.request_ids[prior_calls]}/model/1"
        replacement = replace_expired_job(engine, job)
        try:
            return reserve(self, key, **kwargs)
        except AppError as exc:
            denied.append(exc.code)
            raise

    monkeypatch.setattr(budget_ledger.Ledger, "reserve", takeover_before_reservation)
    with pytest.raises(AppError) as error:
        semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    assert error.value.code == synthesis_worker.LEASE_LOST
    assert denied == [synthesis_worker.LEASE_LOST]
    assert len(gateway.requests) == prior_calls
    with Session(engine) as db:
        from semantica_agent.modules.distillation.synthesis_router import run_detail

        live = db.get(Run, run.run_id)
        detail = run_detail(db, live)
        assert len(db.scalars(select(budget_ledger._Reservation)).all()) == prior_calls
        assert (
            budget_ledger.concept_failed_version(db, run.project_id, run.task_id, run.run_id)
            is None
        )
        assert detail.uncertain_batches == prior_calls
        assert len(detail.unconfirmed_request_ids) == prior_calls
    monkeypatch.setattr(budget_ledger.Ledger, "reserve", reserve)
    if stage == "map":
        recovered = semantic_pipeline.analyze(
            engine, settings, run.run_id, client=Local(), job=replacement
        )
        assert recovered.phase == "merged", recovered.blocker
    else:
        with pytest.raises(AppError) as uncertain_err:
            semantic_pipeline.analyze(engine, settings, run.run_id, client=Local(), job=replacement)
        assert uncertain_err.value.code == "SYNTHESIS_USAGE_UNCERTAIN"


def test_suspended_validation_retry_loses_lease_before_reservation(kb, monkeypatch):
    engine, settings, run = setup(kb, dual=False)
    job = dispatch(kb[0], run, "start")
    stale = ScriptedGateway(None, {})
    registered, resume = Event(), Event()
    reserve = budget_ledger.Ledger.reserve

    def suspend_retry(self, key, **kwargs):
        if stale.timeouts and not registered.is_set():
            registered.set()
            assert resume.wait(timeout=30)
        return reserve(self, key, **kwargs)

    def snapshot():
        with Session(engine) as db:
            assert (
                budget_ledger.concept_failed_version(db, run.project_id, run.task_id, run.run_id)
                is None
            )
            return (
                db.execute(select(Run.__table__).filter_by(run_id=run.run_id)).one(),
                db.execute(
                    select(records.BatchRecord.__table__).order_by(records.BatchRecord.digest)
                ).all(),
                set(db.scalars(select(budget_ledger._Reservation.request_id))),
            )

    monkeypatch.setattr(budget_ledger.Ledger, "reserve", suspend_retry)
    with ThreadPoolExecutor(max_workers=1) as pool:
        worker = pool.submit(
            semantic_pipeline.analyze, engine, settings, run.run_id, client=stale, job=job
        )
        try:
            assert registered.wait(timeout=10)
            with Session(engine) as db:
                row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
                assert row.state == "sent" and len(row.attempts) == 2
                assert row.attempts[-1]["fenced_dispatch"]
                first, abandoned = row.attempts
                assert not list(records.pending_requests(db, db.get(Run, run.run_id)))
            replacement = replace_expired_job(engine, job)
            gateway = Gateway()
            done = semantic_pipeline.analyze(
                engine, settings, run.run_id, client=gateway, job=replacement
            )
            assert done.phase == "merged"
            assert sum(name == "Stage2ExtractWireV3" for _, name, _ in gateway.calls) == 1
            with Session(engine) as db:
                row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
                assert row.state == "verified" and len(row.attempts) == 2
                assert (
                    row.attempts[0] == first
                    and row.attempts[1]["generation"] == replacement.attempt
                )
                assert row.attempts[1]["request"] != abandoned["request"]
            saved = snapshot()
        finally:
            resume.set()
        with pytest.raises(AppError) as error:
            worker.result(timeout=10)
    assert error.value.code == synthesis_worker.LEASE_LOST
    assert len(stale.timeouts) == 1
    assert snapshot() == saved


def test_unsent_first_extraction_takeover_preserves_batch_allowance(kb, monkeypatch):
    engine, settings, run = setup(kb, dual=False)
    settings.synthesis_map_batches_per_job = 1
    job = dispatch(kb[0], run, "start")

    def crash_before_reserve(*args, **kwargs):
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(budget_ledger.Ledger, "reserve", crash_before_reserve)
        with pytest.raises(Crash):
            semantic_pipeline.analyze(
                engine, settings, run.run_id, client=ScriptedGateway(), job=job
            )
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        assert row.state == "sent" and len(row.attempts) == 1
        assert row.attempts[0]["count_map_batch"] is True
        assert not list(records.pending_requests(db, db.get(Run, run.run_id)))
    replacement = replace_expired_job(engine, job)
    gateway = Gateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=replacement)
    assert done.phase == "merged", done.blocker
    assert sum(name == "Stage2ExtractWireV3" for _, name, _ in gateway.calls) == 1


def test_pending_pause_after_unsent_serial_retry_crash_commits_paused_on_takeover(kb, monkeypatch):
    from test_synthesis_control import command, post

    engine, settings, run = setup(kb, dual=False)
    job = dispatch(kb[0], run, "start")
    original_reserve = budget_ledger.Ledger.reserve
    calls = 0

    def crash_second_reserve(self, *args, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 2:
            response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
            assert response.json()["data"]["phase"] == "pausing"
            raise Crash
        return original_reserve(self, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(budget_ledger.Ledger, "reserve", crash_second_reserve)
        with pytest.raises(Crash):
            semantic_pipeline.analyze(
                engine, settings, run.run_id, client=ScriptedGateway(None), job=job
            )
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        assert row.state == "sent" and len(row.attempts) == 2
        assert not list(records.pending_requests(db, db.get(Run, run.run_id)))
    replacement = replace_expired_job(engine, job)
    gateway = ScriptedGateway()
    with pytest.raises(synthesis_worker.Paused):
        semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=replacement)
    assert not gateway.timeouts
    with Session(engine) as db:
        paused = db.get(Run, run.run_id)
        assert paused.phase == "paused" and paused.version == job.payload["version"] + 1
        row = db.scalars(select(records.BatchRecord).filter_by(stage="extract")).one()
        assert row.state == "rejected" and len(row.attempts) == 1


@pytest.mark.parametrize(
    "case",
    ["prompt", "completion", "prompt_overflow", "completion_overflow", "mixed_overflow"],
)
def test_partial_usage_overrun_prevents_validation_retry_and_keeps_upper_bound(kb, case):
    from semantica_agent.modules.distillation import evidence_ledger as ledger_mod
    from semantica_agent.modules.distillation import synthesis_control

    engine, settings, run = setup(kb, dual=False)
    calls = semantic_batches.Calls(engine, settings, run, None)
    spec = stage2_request(calls)
    req_len = len(spec["request_bytes"])
    reserve = calls.models[0].window.output_reserve
    huge = 2**63
    usage_by_case = {
        "prompt": (
            {"prompt_tokens": req_len + 100, "completion_tokens": 0},
            req_len + 100,
            reserve,
        ),
        "completion": (
            {"prompt_tokens": 0, "completion_tokens": reserve + 50},
            req_len,
            reserve + 50,
        ),
        "prompt_overflow": ({"prompt_tokens": huge, "completion_tokens": 0}, req_len, reserve),
        "completion_overflow": ({"prompt_tokens": 0, "completion_tokens": huge}, req_len, reserve),
        "mixed_overflow": (
            {"prompt_tokens": huge, "completion_tokens": reserve + 50},
            req_len,
            reserve + 50,
        ),
    }
    usage_reply, expected_in, expected_out = usage_by_case[case]
    overrun_answer = synthesis.Answer({"invalid": True}, usage_reply)
    gateway = ScriptedGateway(overrun_answer, {"ok": True})
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    with pytest.raises(synthesis.ResponseBudgetError):
        records.Journal(calls, None).run_call(**spec, validate=lambda r: r["ok"])
    assert len(gateway.timeouts) == 1
    with Session(engine) as db:
        row = db.scalars(select(records.BatchRecord)).one()
        assert row.state == "rejected" and len(row.attempts) == 1
        assert row.attempts[0]["budget_error"] is True
        assert row.usage["unknown"] == 1 and row.usage["overruns"] == 1
        assert (row.usage["input_tokens"], row.usage["output_tokens"]) == (
            expected_in,
            expected_out,
        )
        assert (
            budget_ledger.concept_failed_version(db, run.project_id, run.task_id, run.run_id)
            == run.version
        )
        live = db.get(Run, run.run_id)
        assert not synthesis_control.budget_available(db, live)
        task_scope = db.get(budget_ledger._Scope, (run.project_id, run.task_id, "", ""))
        assert task_scope.usage["overruns"] == 1 and task_scope.usage["unknown"] == 1
        assert (task_scope.usage["input_tokens"], task_scope.usage["output_tokens"]) == (
            expected_in,
            expected_out,
        )
        reservation = db.scalars(select(budget_ledger._Reservation)).one()
        assert reservation.status == "unknown"
        assert all(not (type(v) is int and v >= huge) for v in (reservation.actual or {}).values())

    with Session(engine) as db, db.begin():
        db.get(Run, run.run_id).version += 1
        sibling = ledger_mod.create(
            db,
            user_id=run.user_id,
            task_id=run.task_id,
            target="兄弟指标",
            source=run.source,
            frozen=run.frozen,
        )
        sibling_id = sibling.run_id
    run.version += 1
    with pytest.raises(synthesis.PreDispatchError):
        records.Journal(calls, None).run_call(**spec, validate=lambda r: r["ok"])
    with Session(engine) as db:
        sibling = db.get(Run, sibling_id)
        assert not synthesis_control.budget_available(db, sibling)
    sibling_calls = semantic_batches.Calls(engine, settings, sibling, gateway)
    with pytest.raises(synthesis.PreDispatchError):
        records.Journal(sibling_calls, None).run_call(**stage2_request(sibling_calls))
    assert len(gateway.timeouts) == 1


def test_admit_registered_call_preloads_evidence_before_row_locks(warehouse, monkeypatch):
    from test_migration_delivery import baseline, scanned

    from semantica_agent.modules.distillation import evidence_ledger as ledger_mod
    from semantica_agent.modules.distillation import synthesis_locks
    from semantica_agent.modules.documents import snapshots

    client = warehouse[0]
    engine = client.app.state.engine
    settings = client.app.state.settings
    baseline(warehouse, "coldstart")
    prior = scanned(warehouse, "coldstart", monkeypatch, unedited=True)
    with Session(engine) as db, db.begin():
        from semantica_agent.modules.distillation.feedback import Feedback
        from semantica_agent.modules.iam.models import IamUser

        feedback = db.scalars(select(Feedback).filter_by(channel="coldstart")).one()
        user_id = db.scalars(select(IamUser.user_id).where(IamUser.status == "active")).first()
        run = ledger_mod.create(
            db,
            user_id=user_id,
            task_id="task-preload-linked",
            target="工单指标",
            source="coldstart",
            frozen=feedback.details["frozen"],
        )
        run.proposal_id = prior["proposal_id"]
        run.revision = prior["current_revision"]
        run.phase = "queued"
        submitted = jobs.submit_job_in_session(
            db,
            jobs.SubmitJobInput(
                project_id=run.project_id,
                kind="synthesis",
                dedupe_key=f"{run.run_id}:1",
                input_version="1",
                payload=dict(run_id=run.run_id, version=1),
            ),
            user_id=user_id,
        )
        rid, jid = run.run_id, submitted.job_id
    job = claim_job(engine, jid)
    with Session(engine) as db:
        live = db.get(Run, rid)

    locked = False
    reads_before_lock = 0
    events: list[str] = []
    orig_read = snapshots.read_snapshot
    orig_lock_scope = synthesis_locks.lock_scope
    orig_reauth = records.reauthorize

    def guarded_read(*args, **kwargs):
        nonlocal reads_before_lock
        assert not locked, "snapshot read occurred while holding DB locks"
        reads_before_lock += 1
        events.append("read_snapshot")
        return orig_read(*args, **kwargs)

    def tracked_lock_scope(*args, **kwargs):
        nonlocal locked
        locked = True
        events.append("lock_scope")
        return orig_lock_scope(*args, **kwargs)

    def tracked_reauth(*args, **kwargs):
        events.append("reauthorize")
        return orig_reauth(*args, **kwargs)

    from sqlalchemy import event as sa_event

    def on_sql(_conn, _cursor, statement, _params, _context, _executemany):
        nonlocal locked
        if "BEGIN IMMEDIATE" in statement.upper():
            locked = True
            events.append("begin_immediate")

    def on_flush(session, _flush_context):
        if any(isinstance(obj, budget_ledger._Reservation) for obj in session.new):
            events.append("reservation_flushed")

    monkeypatch.setattr(snapshots, "read_snapshot", guarded_read)
    monkeypatch.setattr(synthesis_locks, "lock_scope", tracked_lock_scope)
    monkeypatch.setattr(records, "reauthorize", tracked_reauth)

    ledger = budget_ledger.Ledger(engine, live.project_id, live.task_id, rid, "attempt-preload")
    sa_event.listen(engine, "before_cursor_execute", on_sql)
    sa_event.listen(ledger._factory, "after_flush", on_flush)
    try:
        calls = semantic_batches.Calls(engine, settings, live, Gateway(), job)
        records.Journal(calls, job)
        assert locked and reads_before_lock >= 1
        with Session(engine) as db, db.begin():
            db.add(
                records.BatchRecord(
                    run_id=rid,
                    stage="extract",
                    digest="batch-preload",
                    ordinal=1,
                    inputs=[],
                    state="sent",
                    attempts=[{"request": "tok-preload"}],
                    request_ids=["req-preload"],
                )
            )
        locked = False
        events.clear()
        reads_before_lock = 0
        ledger.reserve(
            "req-preload/model/1",
            calls=1,
            fail_version=live.version,
            admit=records.call_admitter(
                run=live,
                job=job,
                key=(rid, "extract", "batch-preload"),
                token="tok-preload",
                req_id="req-preload",
                settings=settings,
            ),
        )
    finally:
        sa_event.remove(engine, "before_cursor_execute", on_sql)
        sa_event.remove(ledger._factory, "after_flush", on_flush)
    assert locked
    assert reads_before_lock >= 1
    first_lock_idx = min(events.index("begin_immediate"), events.index("lock_scope"))
    last_read_idx = max(i for i, e in enumerate(events) if e == "read_snapshot")
    assert last_read_idx < first_lock_idx
    flush_idx = events.index("reservation_flushed")
    reauth_indices = [i for i, e in enumerate(events) if e == "reauthorize"]
    assert reauth_indices and reauth_indices[-1] > flush_idx


def test_delayed_final_reauthorization_aborts_on_lease_expiry(kb, monkeypatch):
    from sqlalchemy import event as sa_event

    engine, settings, run = setup(kb, dual=False)
    job = dispatch(kb[0], run, "start")
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        db.add(
            records.BatchRecord(
                run_id=live.run_id,
                stage="extract",
                digest="batch-reauth-delay",
                ordinal=1,
                inputs=[],
                state="sent",
                attempts=[{"request": "tok-reauth-delay"}],
                request_ids=["req-reauth-delay"],
            )
        )
    with Session(engine) as db:
        live = db.get(Run, run.run_id)

    now = job.lease_until - timedelta(seconds=10)
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    monkeypatch.setattr(synthesis_worker, "_utc_now", lambda: now)
    orig_reauth = records.reauthorize
    events: list[str] = []

    def on_flush(session, _flush_context):
        if any(isinstance(obj, budget_ledger._Reservation) for obj in session.new):
            events.append("reservation_flushed")

    def slow_final_reauth(*args, **kwargs):
        nonlocal now
        events.append("reauthorize")
        result = orig_reauth(*args, **kwargs)
        if "reservation_flushed" in events:
            now = job.lease_until + timedelta(seconds=1)
        return result

    monkeypatch.setattr(records, "reauthorize", slow_final_reauth)
    ledger = budget_ledger.Ledger(engine, live.project_id, live.task_id, live.run_id, "att-delay")
    sa_event.listen(ledger._factory, "after_flush", on_flush)
    try:
        with pytest.raises(AppError) as error:
            ledger.reserve(
                "req-reauth-delay/model/1",
                calls=1,
                fail_version=live.version,
                admit=records.call_admitter(
                    run=live,
                    job=job,
                    key=(live.run_id, "extract", "batch-reauth-delay"),
                    token="tok-reauth-delay",
                    req_id="req-reauth-delay",
                    settings=settings,
                ),
            )
    finally:
        sa_event.remove(ledger._factory, "after_flush", on_flush)
    assert error.value.code == synthesis_worker.LEASE_LOST
    assert "reservation_flushed" in events
    flush_idx = events.index("reservation_flushed")
    assert max(i for i, e in enumerate(events) if e == "reauthorize") > flush_idx
    with Session(engine) as db:
        assert not db.scalars(select(budget_ledger._Reservation)).all()
        assert (
            budget_ledger.concept_failed_version(db, live.project_id, live.task_id, live.run_id)
            is None
        )


def test_reduce_audit_input_limit_classified_as_window_limit(kb):
    engine, settings, run = setup(kb, 6, dual=False)
    primary, verifier = semantic_batches.platform(engine, settings)
    settings.platform_model_budgets[primary.model] = settings.platform_model_budgets[
        primary.model
    ].model_copy(update={"output": 1400})
    settings.platform_model_budgets[verifier.model] = settings.platform_model_budgets[
        verifier.model
    ].model_copy(
        update={
            "window": 200000,
            "output": 32000,
            "margin": 1000,
            "audit_output": 4000,
            "audit_response_bytes": 65536,
            "audit_target_input": 9500,
        }
    )

    class DistinctRulesGateway(Gateway):
        def __init__(self):
            super().__init__("EQUIVALENT")
            self.seen = {}

        def respond(self, *, model, **kwargs):
            result = super().respond(model=model, **kwargs)
            for entry in result.get("core_definitions", []):
                idx = self.seen.setdefault(entry["source_id"], len(self.seen))
                entry["rule"]["assertion"] = f"出票且非测试的有效订单口径{idx}：" + "业务说明" * 60
            return result

    gateway = DistinctRulesGateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "blocked"
    assert not any(name == "ReduceRelationResponse" for _, name, _ in gateway.calls)
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert [(row.status, row.reason) for row in rows] == [
            ("VERIFIED", semantic_reduce._LIMIT)
        ] * 6


@pytest.mark.parametrize("oversized_count", [129, 130])
def test_reduce_cardinality_limit_129_and_130_stop_subsequent_groups(kb, oversized_count):
    from semantica_agent.modules.distillation.evidence_identity import Rule

    engine, settings, run = setup(kb, dual=False)
    gateway = Gateway("EQUIVALENT")
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    journal = records.Journal(calls, None)

    def make_rule(scope, idx):
        return Rule(
            target="有效订单",
            business_domain="交易",
            object="订单",
            applicable_scope=scope,
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion=f"{scope}有效订单口径{idx}",
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )

    by_source = {f"big-{i}": [make_rule("国内", i)] for i in range(oversized_count)}
    by_source["small-0"] = [make_rule("国际", 0)]
    by_source["small-1"] = [make_rule("国际", 1)]
    by_source["conflict-0"] = [make_rule("联程", 0).model_copy(update={"assertion": "金额>=10"})]
    by_source["conflict-1"] = [make_rule("联程", 1).model_copy(update={"assertion": "金额<=9"})]
    by_source["unresolved-0"] = [
        Rule(
            target="有效订单",
            business_domain="交易",
            object="订单",
            applicable_scope="退改",
            effective_from=None,
            effective_to=None,
            statement_type="formula",
            assertion="按未定义指标汇总",
            formula="${未定义子指标} + 1",
            unit="元",
            precision="两位小数",
            grain="订单",
            conditions=[],
            exceptions=[],
        )
    ]
    with pytest.raises(semantic_reduce.ReduceBudgetError) as err:
        semantic_reduce.reduce_rules_v2(by_source, journal=journal)
    assert not gateway.calls
    expected = {f"big-{i}": semantic_reduce._LIMIT for i in range(oversized_count)}
    expected["conflict-0"] = semantic_reduce._CONFLICT
    expected["conflict-1"] = semantic_reduce._CONFLICT
    expected["unresolved-0"] = "UNRESOLVED_REFERENCE"
    assert err.value.blocked == expected


def test_reduce_oversized_groups_still_report_conflicts_and_unresolved_formulas(kb):
    from semantica_agent.modules.distillation.evidence_identity import Rule

    engine, settings, run = setup(kb, dual=False)
    gateway = Gateway("EQUIVALENT")
    calls = semantic_batches.Calls(engine, settings, run, gateway)
    journal = records.Journal(calls, None)

    def make_def(scope, idx, unit="元"):
        return Rule(
            target="有效订单",
            business_domain="交易",
            object="订单",
            applicable_scope=scope,
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion=f"{scope}有效订单口径{idx}",
            formula=None,
            unit=unit,
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )

    by_source = {f"g1-{i}": [make_def("国内", i, "元")] for i in range(129)}
    by_source["g1-0"] = [make_def("国内", 0).model_copy(update={"assertion": "金额>=10"})]
    by_source["g1-conflict"] = [make_def("国内", 129).model_copy(update={"assertion": "金额<=9"})]
    for i in range(129):
        by_source[f"g2-{i}"] = [make_def("国际", i, "元")]
    by_source["g2-0"] = [make_def("国际", 0).model_copy(update={"assertion": "金额>=10"})]
    by_source["g2-conflict"] = [make_def("国际", 129).model_copy(update={"assertion": "金额<=9"})]
    for i in range(128):
        by_source[f"g3-{i}"] = [make_def("中转", i, "元")]
    by_source["g3-lo"] = [make_def("中转", 128, "元").model_copy(update={"assertion": "金额>=10"})]
    by_source["g3-hi"] = [make_def("中转", 129, "元").model_copy(update={"assertion": "金额<=9"})]
    for i in range(20):
        by_source[f"f-{i}"] = [
            Rule(
                target="有效订单",
                business_domain="交易",
                object="订单",
                applicable_scope="联程",
                effective_from=None,
                effective_to=None,
                statement_type="formula",
                assertion=f"按未定义子指标计算{i}",
                formula=f"${{未定义子指标}} + {i + 1}",
                unit="元",
                precision="两位小数",
                grain="订单",
                conditions=[],
                exceptions=[],
            )
        ]
    with pytest.raises(semantic_reduce.ReduceBudgetError) as err:
        semantic_reduce.reduce_rules_v2(by_source, journal=journal)
    assert not gateway.calls
    for key in ("g1-0", "g1-conflict", "g2-0", "g2-conflict"):
        assert err.value.blocked[key] == semantic_reduce._CONFLICT
    assert err.value.blocked["g3-lo"] == semantic_reduce._CONFLICT
    assert err.value.blocked["g3-hi"] == semantic_reduce._CONFLICT
    assert all(err.value.blocked[f"f-{i}"] == "UNRESOLVED_REFERENCE" for i in range(20))


def test_post_response_deadline_expiry_classified_as_reduce_budget_not_uncertain(kb, monkeypatch):
    engine, settings, run = setup(kb, 2, dual=False)
    job = dispatch(kb[0], run, "start")
    orig_left = budget_ledger.Ledger.left
    expire_next_left = False

    def expiring_left(self):
        if expire_next_left:
            raise TimeoutError("Investigation deadline exceeded")
        return orig_left(self)

    class PostResponseDeadlineGateway(Gateway):
        def respond(self, *, model, **kwargs):
            nonlocal expire_next_left
            result = super().respond(model=model, **kwargs)
            if "relations" in result:
                expire_next_left = True
            return result

    monkeypatch.setattr(budget_ledger.Ledger, "left", expiring_left)
    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=PostResponseDeadlineGateway(), job=job
    )
    assert done.phase == "blocked"
    assert done.blocker == "窗口、输出或累计预算不足，请核对未完成的批次"
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert [(row.status, row.reason) for row in rows] == [
            ("VERIFIED", semantic_reduce._BUDGET)
        ] * 2
        reduce_row = db.scalars(select(records.BatchRecord).filter_by(stage="reduce")).one()
        assert reduce_row.state == "rejected" and reduce_row.attempts[-1]["budget_error"] is True
        assert not records.has_sent_batches(db, run.run_id)
        assert records.uncertain_summary(db, db.get(Run, run.run_id)) == (0, [])


def test_dispatch_admission_revalidates_authorization_before_reservation(kb, monkeypatch):
    from semantica_agent.modules.projects.models import Project

    engine, settings, run = setup(kb, dual=False)
    job = dispatch(kb[0], run, "start")
    gateway = Gateway()
    reserve = budget_ledger.Ledger.reserve

    def archive_before_reserve(self, key, **kwargs):
        with Session(engine) as db, db.begin():
            db.get(Project, run.project_id).status = "archived"
        return reserve(self, key, **kwargs)

    monkeypatch.setattr(budget_ledger.Ledger, "reserve", archive_before_reserve)
    with pytest.raises(AppError):
        semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    assert not gateway.calls
    with Session(engine) as db:
        assert not db.scalars(select(budget_ledger._Reservation)).all()


@pytest.mark.parametrize("takeover", [False, True])
def test_pause_after_budget_receipt_defers_to_worker_save(kb, monkeypatch, takeover):
    from test_synthesis_control import command, post

    engine, settings, run = setup(kb, dual=False)
    job = dispatch(kb[0], run, "start")
    save = semantic_pipeline._save

    def pause_before_save(*args, **kwargs):
        with Session(engine) as db:
            assert not records.has_sent_batches(db, run.run_id)
            row = db.scalars(select(records.BatchRecord).filter_by(state="rejected")).one()
            assert row.attempts[-1]["budget_error"] is True
            assert row.attempts[-1]["version"] == job.payload["version"]
        response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
        assert response.json()["data"]["phase"] == "pausing"
        with Session(engine) as db:
            active = db.get(BackgroundJob, job.job_id)
            assert active.state == "running" and active.lease_token == job.lease_token
        if takeover:
            raise Crash
        return save(*args, **kwargs)

    monkeypatch.setattr(semantic_pipeline, "_save", pause_before_save)
    primary = semantic_batches.platform(engine, settings)[0]
    gateway = ScriptedGateway(
        synthesis.Answer({}, {"completion_tokens": primary.window.output_reserve + 1})
    )
    if takeover:
        with pytest.raises(Crash):
            semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
        monkeypatch.setattr(semantic_pipeline, "_save", save)
        replacement = replace_expired_job(engine, job)
        done = semantic_pipeline.analyze(
            engine, settings, run.run_id, client=gateway, job=replacement
        )
    else:
        done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    assert len(gateway.timeouts) == 1
    assert done.phase == "blocked" and "预算" in done.blocker
    with Session(engine) as db:
        current = db.get(Run, run.run_id)
        assert current.phase == "blocked" and current.blocker == done.blocker
        assert db.get(BackgroundJob, job.job_id).state == "succeeded"


@pytest.mark.parametrize("pause", [False, True])
def test_reduce_budget_failure_preserves_earlier_conflicts(kb, pause):
    from test_synthesis_control import command, post

    engine, settings, run = setup(kb, 6, dual=False)
    job = dispatch(kb[0], run, "start")
    groups = []
    source_indices = {}

    class GroupGateway(Gateway):
        def respond(self, *, model, **kwargs):
            result = super().respond(model=model, **kwargs)
            for entry in result.get("core_definitions", []):
                i = source_indices.setdefault(entry["source_id"], len(source_indices))
                entry["rule"]["applicable_scope"] = ("国内", "国际", "联程")[i // 2]
                entry["rule"]["assertion"] = (
                    "出票且非测试的订单有效" if i % 2 == 0 else "有效订单指排除测试单后的出票订单"
                )
            if "relations" in result:
                sources = self.calls[-1][2]["source_ids"]
                groups.append({source for ids in sources.values() for source in ids})
                if len(groups) == 3:
                    if pause:
                        response = post(
                            kb[0], run, "pause", command(job.payload["version"], "pause")
                        )
                        assert response.json()["data"]["phase"] == "pausing"
                    return {
                        "text": "x" * settings.platform_model_budgets[model].response_byte_limit
                    }
            return result

    gateway = GroupGateway("CONTRADICTORY")
    stopped = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    first, audit, second = groups
    assert first == audit and first.isdisjoint(second)
    assert len(first) == len(second) == 2
    with Session(engine) as db:
        current = db.get(Run, run.run_id)
        assert current.phase == "blocked"
        assert current.blocker == "窗口、输出或累计预算不足，请核对未完成的批次"
        for key in first:
            item = db.get(Evidence, (run.run_id, key))
            assert (item.status, item.reason) == ("CONFLICTED", semantic_reduce._CONFLICT)
        for key in second:
            item = db.get(Evidence, (run.run_id, key))
            assert (item.status, item.reason) == ("VERIFIED", semantic_reduce._BUDGET)
            assert item.rules and all(link["status"] == "VERIFIED" for link in item.rules)
        assert coverage(db, run.run_id, before_routing=True)["blocked"]

    gateway.calls.clear()
    gateway.relation = "EQUIVALENT"
    resumed = dispatch(kb[0], stopped, "resume")
    semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=resumed)
    assert gateway.calls and {name for _, name, _ in gateway.calls} == {"ReduceRelationResponse"}
    assert second in groups[3:]
    with Session(engine) as db:
        for key in first:
            item = db.get(Evidence, (run.run_id, key))
            assert (item.status, item.reason) == ("CONFLICTED", semantic_reduce._CONFLICT)
        for key in second:
            assert db.get(Evidence, (run.run_id, key)).status == "MERGED"


def test_reduce_verifier_budget_error_precedes_pending_pause(kb):
    from test_synthesis_control import command, post

    engine, settings, run = setup(kb, 2, dual=False)
    job = dispatch(kb[0], run, "start")
    verifier = semantic_batches.platform(engine, settings)[1]

    class PausingGateway(Gateway):
        def respond(self, *, model, **kwargs):
            result = super().respond(model=model, **kwargs)
            if "relations" in result and model == verifier.model:
                response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
                assert response.json()["data"]["phase"] == "pausing"
                return {"text": "x" * verifier.window.response_byte_limit}
            return result

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=PausingGateway(), job=job)
    assert done.phase == "blocked" and "预算" in done.blocker
    with Session(engine) as db:
        current = db.get(Run, run.run_id)
        assert current.phase == "blocked" and current.blocker == done.blocker
        audit = db.scalars(select(records.BatchRecord).filter_by(stage="red_audit_1")).one()
        assert audit.state == "rejected" and audit.attempts[-1]["budget_error"] is True


@pytest.mark.parametrize("dual", [False, True], ids=["earlier_sent", "parallel"])
def test_pause_between_rejection_and_retry_preserves_checkpoint(kb, monkeypatch, dual):
    from test_synthesis_control import command, post

    engine, settings, run = setup(kb) if dual else setup_two_batches(kb, dual=False)
    job = dispatch(kb[0], run, "start")
    ready = Barrier(2 if dual else 1, timeout=10)
    retry_checked = Event()
    begin = records.Journal._begin
    attempts = 0

    def pause_before_retry(self, key, *args, **kwargs):
        nonlocal attempts
        if key[1] == "inv_1":
            attempts += 1
            if attempts == 2:
                with Session(engine) as db:
                    assert db.get(records.BatchRecord, key).state == "rejected"
                    if dual:
                        other = db.scalars(
                            select(records.BatchRecord).filter_by(stage="inv_2")
                        ).one()
                        assert other.state == "sent"
                response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
                assert response.json()["data"]["phase"] == "pausing"
                try:
                    return begin(self, key, *args, **kwargs)
                finally:
                    retry_checked.set()
        return begin(self, key, *args, **kwargs)

    monkeypatch.setattr(records.Journal, "_begin", pause_before_retry)

    class PausingGateway(Gateway):
        def respond(self, *, model, **kwargs):
            result = super().respond(model=model, **kwargs)
            if not dual and len(self.calls) == 1:
                raise TimeoutError
            if "inventories" in result:
                ready.wait()
                if model != "second":
                    return None
                assert retry_checked.wait(timeout=10)
            return result

    gateway = PausingGateway()
    if dual:
        with pytest.raises(synthesis_worker.Paused):
            semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    else:
        done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
        assert done.phase == "blocked"
    assert retry_checked.is_set()
    assert len(gateway.calls) == 3
    with Session(engine) as db:
        assert db.get(Run, run.run_id).phase == ("paused" if dual else "blocked")
        rows = {row.stage: row for row in db.scalars(select(records.BatchRecord))}
        assert rows["inv_1"].state == "rejected" and len(rows["inv_1"].attempts) == 1
        if dual:
            assert rows["inv_2"].state == "verified"


def setup_two_batches(kb, *, dual):
    engine, settings, run = setup(kb, 2, dual=dual)
    primary = semantic_batches.platform(engine, settings)[0].model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 1400, "synthesis_response_bytes": 2000}
    )
    return engine, settings, run


def test_cached_parallel_wave_cannot_pause_before_takeover_budget_blocker(kb, monkeypatch):
    from test_synthesis_control import command, post

    engine, settings, run = setup_two_batches(kb, dual=True)
    job = dispatch(kb[0], run, "start")
    version = job.payload["version"]

    class FailSecondBatch(Gateway):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "core_definitions" in result and len(self.calls) > 1:
                raise synthesis.ResponseBudgetError("wire limit")
            return result

    def pause_then_crash(*args, **kwargs):
        with Session(engine) as db:
            rows = db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)).all()
            assert sorted(
                row.stage for row in rows if row.state == "verified" and row.stage != "map_plan"
            ) == [
                "audit_1",
                "audit_2",
                "extract",
                "inv_1",
                "inv_2",
            ]
            (failed,) = [row for row in rows if row.state != "verified"]
            assert failed.stage == "extract" and failed.state == "rejected"
            assert failed.attempts[-1]["budget_error"] and failed.attempts[-1]["version"] == version
        response = post(kb[0], run, "pause", command(version, "pause"))
        assert response.json()["data"]["phase"] == "pausing"
        raise Crash

    with monkeypatch.context() as patch:
        patch.setattr(semantic_pipeline, "_save", pause_then_crash)
        with pytest.raises(Crash):
            semantic_pipeline.analyze(
                engine, settings, run.run_id, client=FailSecondBatch(), job=job
            )
    replacement = replace_expired_job(engine, job)
    gateway = Gateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=replacement)
    assert gateway.calls == []
    assert done.phase == "blocked" and "预算" in done.blocker
    with Session(engine) as db:
        current = db.get(Run, run.run_id)
        assert current.phase == "blocked" and current.blocker == done.blocker
        assert db.get(BackgroundJob, job.job_id).state == "succeeded"


@pytest.mark.parametrize("budget_second", [True, False], ids=["timeout_first", "budget_first"])
def test_parallel_budget_error_stops_before_next_batch(kb, budget_second):
    engine, settings, run = setup_two_batches(kb, dual=True)
    job = dispatch(kb[0], run, "start")
    ready = Barrier(2, timeout=10)

    class FailingGateway(Gateway):
        def respond(self, *, model, **kwargs):
            result = super().respond(model=model, **kwargs)
            if "inventories" in result:
                ready.wait()
                if (model == "second") == budget_second:
                    raise synthesis.ResponseBudgetError("usage overrun")
                raise TimeoutError
            return result

    gateway = FailingGateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    assert done.phase == "blocked" and "预算" in done.blocker
    assert [name for _, name, _ in gateway.calls] == [
        "Stage2ExtractWireV3",
        "InventoryWireV3",
        "InventoryWireV3",
    ]
    assert len(gateway.calls[0][2]["sources"]) == 1
    with Session(engine) as db:
        rows = {row.stage: row for row in db.scalars(select(records.BatchRecord))}
        assert rows["inv_2" if budget_second else "inv_1"].attempts[0]["budget_error"]
        assert rows["inv_1" if budget_second else "inv_2"].state == "sent"


def test_earlier_sent_batch_blocks_pause_after_successful_batch(kb):
    from test_synthesis_control import command, post

    engine, settings, run = setup_two_batches(kb, dual=False)
    job = dispatch(kb[0], run, "start")
    batches = []

    class PausingGateway(Gateway):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            _, name, payload = self.calls[-1]
            if name == "Stage2ExtractWireV3":
                (source,) = payload["sources"]
                batches.append(source["id"])
                if len(batches) == 1:
                    raise TimeoutError
            if name == "AuditWireV3":
                response = post(kb[0], run, "pause", command(job.payload["version"], "pause"))
                assert response.json()["data"]["phase"] == "pausing"
            return result

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=PausingGateway(), job=job)
    assert done.phase == "blocked"
    first, second = batches
    with Session(engine) as db:
        assert db.get(Run, run.run_id).phase == "blocked"
        rows = db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)).all()
        assert {row.inputs[0]: row.state for row in rows if row.stage == "extract"} == {
            first: "sent",
            second: "verified",
        }
        assert any(row.stage == "audit_1" and row.state == "verified" for row in rows)


def test_synthesis_claim_and_heartbeat_cover_model_timeout(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path / 'heartbeat.db'}")
    BackgroundJob.__table__.create(engine)
    settings = SimpleNamespace(zone_a_migration_timeout_seconds=300)
    submitted = jobs.submit_job(engine, jobs.SubmitJobInput(kind="synthesis", dedupe_key="lease"))
    now = jobs._utc_now()
    tick = Event()
    renewed = Event()
    intervals = []

    class HeartbeatTimer(Event):
        def wait(self, timeout=None):
            nonlocal now
            if not intervals:
                intervals.append(timeout)
                if not tick.wait(1):
                    return True
                now += timedelta(seconds=timeout)
                return False
            renewed.set()
            return super().wait(timeout)

    def lease_until():
        with Session(engine) as db:
            return _as_utc(db.get(BackgroundJob, submitted.job_id).lease_until)

    def handler(job):
        initial = lease_until()
        assert initial == now + timedelta(seconds=360)
        tick.set()
        assert renewed.wait(1)
        assert intervals and 0 < intervals[0] < 360
        assert lease_until() == initial + timedelta(seconds=intervals[0])
        return jobs.JobExecutionOutcome(status="succeeded")

    monkeypatch.setattr(jobs, "Event", HeartbeatTimer)
    monkeypatch.setattr(jobs, "_utc_now", lambda value=None: _as_utc(value) if value else now)
    try:
        assert (
            jobs.run_claimed_job(
                engine,
                submitted.job_id,
                handlers={"synthesis": handler},
                settings=settings,
                now_fn=lambda: now,
            )
            == "succeeded"
        )
    finally:
        engine.dispose()


def test_synthesis_guard_covers_slow_model_receipt(kb, monkeypatch):
    engine, settings, run = setup(kb, dual=False)
    settings.zone_a_migration_timeout_seconds = 300
    job = dispatch(kb[0], run, "start")
    now = synthesis_worker._utc_now()
    monkeypatch.setattr(synthesis_worker, "_utc_now", lambda: now)
    leases = []

    class SlowGateway(Gateway):
        def respond(self, **kwargs):
            nonlocal now
            with Session(engine) as db:
                (row,) = jobs_for(db, run)
                leases.append(_as_utc(row.lease_until) - now)
            now += timedelta(seconds=130)
            return super().respond(**kwargs)

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=SlowGateway(), job=job)
    assert done.phase == "merged"
    assert leases and all(lease >= timedelta(seconds=360) for lease in leases)
    with Session(engine) as db:
        assert set(db.scalars(select(records.BatchRecord.state))) == {"verified"}
        assert jobs_for(db, run)[0].state == "succeeded"


@pytest.mark.parametrize("dual", [False, True])
def test_verified_paraphrases_merge_all_origins(kb, dual):
    engine, settings, run = setup(kb, 2, dual)
    gateway = Gateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "merged", (done.blocker, gateway.calls)
    assert done.config["rules"] == "semantic-v14" and done.config["protocol"] == "verify-v3"
    assert len(done.config["models"]) == 2 + dual
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert len(rows) == 2 and all(r.status == "MERGED" for r in rows)
        assert len({r.rules[0]["fingerprint"] for r in rows}) == 1
        stages = set(db.scalars(select(records.BatchRecord.stage)))
        assert {"reduce", "red_audit_1", "audit_1", "inv_1", "extract"} <= stages
        assert ("red_audit_2" in stages) == dual


@pytest.mark.parametrize(
    "relation,status",
    [
        ("CONTRADICTORY", "CONFLICTED"),
        ("INSUFFICIENT_EVIDENCE", "PENDING"),
        ("COMPLEMENTARY", "MERGED"),
    ],
)
def test_only_proven_conflict_is_conflicted(kb, relation, status):
    engine, settings, run = setup(kb, 2, tails=["含税", "不含税"])
    semantic_pipeline.analyze(engine, settings, run.run_id, client=Gateway(relation))
    with Session(engine) as db:
        assert [r.status for r in db.scalars(select(Evidence))] == [status, status]


@pytest.mark.parametrize("mutation", ["skip", "exception", "negation", "comparison", "date"])
def test_false_pass_only_gets_one_repair(kb, mutation):
    tail = {"comparison": "金额 > 100", "date": "2026-01-01 至 2026-02-01"}.get(mutation, "")
    engine, settings, run = setup(kb, tails=[tail])
    gateway = Gateway(mutation=mutation)
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "blocked"
    with Session(engine) as db:
        row = db.scalar(select(Evidence))
        assert row.status == "PENDING" and "核验未通过" in row.reason
        counts = Counter(db.scalars(select(records.BatchRecord.stage)))
        assert counts == dict(
            map_plan=1, extract=1, inv_1=1, inv_2=1, audit_1=2, audit_2=2, repair=1
        )


def test_novel_layout_from_frozen_source_to_native_proposal(warehouse, sources):
    from semantica_agent.modules.distillation.evidence_identity import parse_statement
    from semantica_agent.modules.distillation.evidence_ledger import discover
    from semantica_agent.modules.distillation.native_plan import Claim
    from semantica_agent.modules.distillation.sql_variant_plan import extract_sql_variant_evidence
    from semantica_agent.modules.distillation.synthesis_draft import materialize

    client, _, factory, _ = warehouse
    engine = client.app.state.engine
    settings = client.app.state.settings
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kwargs):
        data = generate(**kwargs)
        lines = [r["text"] for r in kwargs["lines"] if 2 <= r["line_no"] <= 9]
        data["mentions"][0].update(end_line=9, summary_claim="\n".join(lines), unresolved_terms=[])
        return data

    fake.generate_structured_candidates = candidates
    doc = (
        f"每笔有效订单按业务范围汇总。来自 {TABLE}。\n"
        "|字段|主键|分类|\n|---|---|---|\n|名称|EventID|Category|\n"
        "固定 Category = 'A'，探索 Category = 'B'，示例 Category = 'C'。"
    )
    frozen, user, _ = setup_release(warehouse, document=doc, formula="SUM(Amount)")
    settings.stage2_verification_protocol = "semantic_v2"
    with factory.begin() as db:
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            config.default_verify_model
        ]
    run = discover(
        engine, settings, user_id=user, task_id="novel", frozen=frozen, target="有效订单"
    )

    class Novel(Gateway):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "inventories" in result:
                for inv in result["inventories"]:
                    inv["obligations"] = [
                        dict(
                            kind="FILTER",
                            polarity="REQUIRED",
                            evidence=pointer(
                                next(
                                    s
                                    for s in json.loads(
                                        json.loads(kwargs["request"])["messages"][1]["content"]
                                    )["sources"]
                                    if s["id"] == inv["source_id"]
                                ),
                                "Category = 'A'",
                            ),
                        )
                    ]
                return result
            if "core_definitions" in result:
                c = result["core_definitions"].pop()
                c["rule"].update(
                    statement_type="formula",
                    assertion="按有效订单金额汇总",
                    formula="SUM(Amount)",
                    exceptions=[],
                    unit="元",
                )
                result["formulas_and_grains"].append(c)
                result["physical_evidence"] = [physical_item()]
            return result

    gateway = Novel()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "merged", (done.blocker, gateway.calls)
    with factory.begin() as db:
        live = db.get(Run, done.run_id)
        row = db.scalar(select(Evidence).filter_by(run_id=live.run_id))
        statement = parse_statement(row.rules[0]["rule"])
        ev, _ = extract_sql_variant_evidence(Claim(statement, [row]), [])
        assert ev.required_filters == ["Category = 'A'"]
        materialize(db, live, settings=settings, user_id=user)
        assert live.proposal_id and live.phase == "merged", live.blocker
        assert row.rules[0]["destination"] == "metric"


def test_sycophantic_pass_cannot_drop_mandatory_exception(warehouse, sources):
    from semantica_agent.modules.distillation.evidence_ledger import discover

    client, _, factory, _ = warehouse
    engine = client.app.state.engine
    settings = client.app.state.settings
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kwargs):
        data = generate(**kwargs)
        lines = [r["text"] for r in kwargs["lines"] if 2 <= r["line_no"] <= 9]
        data["mentions"][0].update(end_line=9, summary_claim="\n".join(lines), unresolved_terms=[])
        return data

    fake.generate_structured_candidates = candidates
    doc = (
        f"每笔有效订单按业务范围汇总，测试单除外。来自 {TABLE}。\n"
        "|字段|主键|分类|\n|---|---|---|\n|名称|EventID|Category|\n"
        "固定 Category = 'A'，探索 Category = 'B'，示例 Category = 'C'。"
    )
    frozen, user, _ = setup_release(warehouse, document=doc, formula="SUM(Amount)")
    settings.stage2_verification_protocol = "semantic_v2"
    with factory.begin() as db:
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            config.default_verify_model
        ]
    run = discover(
        engine, settings, user_id=user, task_id="sycophant", frozen=frozen, target="有效订单"
    )

    class Sycophant(Gateway):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "inventories" in result:
                for inv in result["inventories"]:
                    inv["obligations"] = [
                        dict(
                            kind="EXCEPTION",
                            polarity="EXCLUDED",
                            evidence=pointer(
                                next(
                                    s
                                    for s in json.loads(
                                        json.loads(kwargs["request"])["messages"][1]["content"]
                                    )["sources"]
                                    if s["id"] == inv["source_id"]
                                ),
                                "测试单除外",
                            ),
                        )
                    ]
                return result
            if "core_definitions" in result:
                c = result["core_definitions"].pop()
                c["rule"].update(
                    statement_type="formula",
                    assertion="按有效订单金额汇总",
                    formula="SUM(Amount)",
                    exceptions=["历史单除外"],
                    unit="元",
                )
                result["formulas_and_grains"].append(c)
                result["physical_evidence"] = [physical_item()]
            return result

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=Sycophant())
    assert done.phase == "blocked"
    with factory.begin() as db:
        row = db.scalar(select(Evidence).filter_by(run_id=done.run_id))
        assert row.status == "PENDING" and "EXCEPTION_OMISSION" in row.reason


def test_proven_conflict_sends_conditional_branches_and_qualified_formulas_to_quorum():
    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.semantic_reduce import _proven_conflict

    base = dict(
        target="有效订单",
        business_domain="交易",
        object="订单",
        applicable_scope="全渠道",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        assertion="金额 > 100",
        formula=None,
        unit="元",
        precision="2位小数",
        grain="订单",
        conditions=["VIP渠道"],
        exceptions=[],
    )
    branch_a = Rule.model_validate(base)
    branch_b = Rule.model_validate({**base, "assertion": "金额 <= 50", "conditions": ["普通渠道"]})
    assert not _proven_conflict(branch_a, branch_b)

    f_base = {
        **base,
        "statement_type": "formula",
        "conditions": [],
        "assertion": "SUM(t.amount)",
        "formula": "SUM(t.amount)",
    }
    qualified = Rule.model_validate(f_base)
    unqualified = Rule.model_validate(
        {**f_base, "assertion": "SUM(amount)", "formula": "SUM(amount)"}
    )
    different = Rule.model_validate(
        {**f_base, "assertion": "AVG(amount)", "formula": "AVG(amount)"}
    )
    assert not _proven_conflict(qualified, unqualified)
    assert _proven_conflict(qualified, different)


@pytest.mark.parametrize("invalid_repair", [False, True])
def test_partitioned_audits_preserve_primary_batch_and_targeted_repair(kb, invalid_repair):
    engine, settings, run = setup(kb, 2)
    settings.platform_model_budgets["second"] = settings.platform_model_budgets[
        "second"
    ].model_copy(update={"audit_output": 230})

    class RepairOnce(Gateway):
        rejected = None

        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if invalid_repair and "repair_hints" in self.calls[-1][2]:
                return {}
            if "core_definitions" in result and len(result["core_definitions"]) == 2:
                self.repair_target = result["core_definitions"][1]["source_id"]
            if kwargs["model"] == "second" and "verdicts" in result:
                assert json.loads(kwargs["request"])["max_tokens"] == 230
                (vote,) = result["verdicts"]
                if self.rejected is None and vote["source_id"] == self.repair_target:
                    self.rejected = vote["source_id"]
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="EXCEPTION_OMISSION", obligation_id="o1")],
                        repair_hints=["保留例外"],
                    )
            return result

    gateway = RepairOnce()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    if invalid_repair:
        assert done.phase == "blocked"
        with Session(engine) as db:
            rows = list(db.scalars(select(Evidence)))
            assert {r.status for r in rows} == {"PENDING", "MERGED"}
            assert all("UNSUPPORTED_CLAIM" in r.reason for r in rows if r.status == "PENDING")
        return
    assert done.phase == "merged", done.blocker
    initial, repair = [data for _, name, data in gateway.calls if name == "Stage2ExtractWireV3"]
    assert len(initial["sources"]) == 2
    assert [s["id"] for s in repair["sources"]] == [gateway.rejected]
    assert repair["repair_hints"] == {gateway.rejected: ["保留例外"]}
    with Session(engine) as db:
        rows = list(db.scalars(select(records.BatchRecord)))
        assert Counter(r.stage for r in rows if r.repair_round == 1) == dict(
            audit_1=1, audit_2=1, repair=1
        )
        assert all(r.inputs == [gateway.rejected] for r in rows if r.repair_round == 1)
        assert Counter(r.stage for r in rows if not r.repair_round)["audit_2"] == 2
        assert all(r.state == "verified" and records.digest(r.result) == r.checksum for r in rows)


def test_reduce_disagreement_requires_review(kb):
    engine, settings, run = setup(kb, 2)

    class Disagree(Gateway):
        def respond(self, **kwargs):
            data = super().respond(**kwargs)
            if "relations" in data and kwargs["model"] == "second":
                data["relations"][0]["relation"] = "CONTRADICTORY"
            return data

    result = semantic_pipeline.analyze(engine, settings, run.run_id, client=Disagree())
    assert result.phase == "blocked"
    with Session(engine) as db:
        assert list(db.scalars(select(Evidence.status))) == ["PENDING", "PENDING"]


def test_reduce_compatible_non_conflicting_split_preserves_both_rules(kb):
    engine, settings, run = setup(kb, 2)

    class CompatibleSplit(Gateway):
        def respond(self, **kwargs):
            data = super().respond(**kwargs)
            if "relations" in data and kwargs["model"] == "second":
                data["relations"][0]["relation"] = "COMPLEMENTARY"
            return data

    result = semantic_pipeline.analyze(engine, settings, run.run_id, client=CompatibleSplit())
    assert result.phase == "merged", result.blocker
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert len(rows) == 2 and all(r.status == "MERGED" for r in rows)
        assert len({r.rules[0]["fingerprint"] for r in rows}) == 2


def test_second_verifier_crash_only_replays_its_audit(kb):
    engine, settings, run = setup(kb)
    gateway = Gateway(crash=True)
    with pytest.raises(Crash):
        semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    with Session(engine) as db, db.begin():
        records.reconcile(db, db.get(Run, run.run_id), ack=True)
    assert len(gateway.calls) == 5
    gateway.calls.clear()
    assert semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway).phase == "merged"
    assert [(m, n) for m, n, _ in gateway.calls] == [("second", "AuditWireV3")]


def test_auto_continue_counts_extractions_only(kb):
    engine, settings, run = setup(kb, 3, False)
    settings.synthesis_auto_continue = True
    settings.synthesis_map_batches_per_job = 2
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 1400, "synthesis_response_bytes": 2000}
    )
    gateway = Gateway()
    job = dispatch(kb[0], run, "start")
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    assert done.phase == "queued" and done.continuation_count == 1
    with Session(engine) as db:
        (next_id,) = [j.job_id for j in jobs_for(db, run) if j.job_id != job.job_id]
    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=gateway, job=claim_job(engine, next_id)
    )
    assert done.phase == "merged" and done.usage["batches"] == 3


@pytest.mark.parametrize(
    "source,literals,formulas,accepted",
    [
        ("甲/(乙+丙)", [None], ["(乙+丙)/甲"], False),
        ("甲/(乙+丙)", [None], ["甲*(乙+丙)"], False),
        ("SUM(a)-SUM(b)", [None], ["SUM(b)-SUM(a)"], False),
        ("SUM(a + b)", [None], ["SUM(a+b)"], True),
        ("F(a)+G(b)", ["F(a)"], ["F(a)"], False),
        ("F(x) and G(y)", ["F(x)", "G(y)"], ["F(x)", "G(y)"], True),
    ],
)
def test_stage2_formula_structure_survives_unanimous_votes(source, literals, formulas, accepted):
    from test_evidence_ledger import rule
    from test_phase5_holdout_and_mutations import POLICY, SPECS
    from test_semantic_wire_v3 import frozen_source

    from semantica_agent.modules.distillation import semantic_verify as verify

    sources = [frozen_source(source)]
    key = sources[0]["id"]
    index = verify.Stage2EvidenceIndex(sources)
    claims = [
        dict(
            source_id=key,
            lines=[7, 7],
            rule=rule(
                statement_type="formula", formula=f, assertion="计算结果", effective_from=None
            ),
        )
        for f in formulas
    ]
    batch = verify.materialize_stage2_extract_v3("有效订单", sources, dict(claims=claims))

    def parallel(specs):
        results = []
        for spec in specs:
            if spec["stage"].startswith("inv_"):
                answer = dict(
                    inventories=[
                        dict(
                            source_id=key,
                            obligations=[
                                dict(
                                    kind="FORMULA",
                                    polarity="REQUIRED",
                                    value_or_operator=lit,
                                    evidence=dict(lines=[7, 7]),
                                )
                                for lit in literals
                            ],
                        )
                    ]
                )
            else:
                answer = dict(
                    verdicts=[
                        dict(
                            source_id=key,
                            verdict="PASS",
                            dispositions=[
                                dict(
                                    obligation_id=f"o{i}",
                                    claim_ids=[f"r{i}"],
                                    disposition="COVERED",
                                )
                                for i in range(1, len(literals) + 1)
                            ],
                        )
                    ]
                )
            results.append((spec["validate"](answer), False))
        return results

    journal = SimpleNamespace(
        calls=SimpleNamespace(models=SPECS, policy=POLICY, run=SimpleNamespace(target="有效订单")),
        run_calls_parallel=parallel,
    )
    inventories = verify._parallel(journal, sources, index=index)
    decision = verify._audit(journal, sources, batch, inventories, 0, index)
    assert (key in decision.accepted_source_ids) == accepted
    if not accepted:
        assert {d.code for d in decision.defects_by_source[key]} == {"FORMULA_OR_UNIT_DRIFT"}


def test_binding_handles_paraphrased_ops_and_public_rewrites():
    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.semantic_verify import ClaimV2
    from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
    from semantica_agent.semantic_audit.wire import ResolvedEvidence

    def bound(o, claims):
        return not validate_semantic_binding(
            o,
            [SemanticClaimView.from_rule(c.rule) for c in claims],
            ResolvedEvidence("s1", "s", 1, 1, None, None, o.source_span),
        )

    from semantica_agent.semantic_audit.contracts import ObligationItem

    def make_claim(statement_type, assertion, **extra):
        data = dict(
            target="服务费",
            business_domain="交易",
            object="服务费",
            applicable_scope="全量",
            effective_from=None,
            effective_to=None,
            statement_type=statement_type,
            assertion=assertion,
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )
        data.update(extra)
        return ClaimV2(
            id="c1",
            source_id="s1",
            quote="原文",
            mention_ids=["m1"],
            rule=Rule.model_validate(data),
        )

    glossed = ObligationItem(
        id="o1",
        kind="NEGATION",
        polarity="EXCLUDED",
        source_span="不因名称相近而合并或重复计入",
        value_or_operator="禁止合并或重复计入",
    )
    ok_exc = make_claim("exception", "不因名称相近而合并或重复计入")
    dropped_exc = make_claim("exception", "仅限历史单据")
    assert bound(glossed, [ok_exc])
    assert not bound(glossed, [dropped_exc])

    literal_num = ObligationItem(
        id="o2",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="费率 0.5%",
        value_or_operator="0.5%",
    )
    assert bound(literal_num, [make_claim("filter", "费率 0.5%")])
    assert not bound(literal_num, [make_claim("filter", "费率 0.8%")])

    sql_filter = ObligationItem(
        id="o3",
        kind="FILTER",
        polarity="REQUIRED",
        source_span="product_type = 'SEAT'",
        value_or_operator="product_type = 'SEAT'",
    )
    public_filter = make_claim("filter", "仅统计座位类产品", conditions=["仅统计座位类产品"])
    bare_def = make_claim("definition", "座位类定义")
    assert bound(sql_filter, [public_filter])
    assert not bound(sql_filter, [bare_def])

    neg_sql = ObligationItem(
        id="o3b",
        kind="EXCEPTION",
        polarity="EXCLUDED",
        source_span="product_type != 'SEAT'",
        value_or_operator="product_type != 'SEAT'",
    )
    assert not bound(neg_sql, [public_filter])
    assert bound(
        neg_sql,
        [make_claim("exception", "排除座位类产品", exceptions=["排除座位类产品"])],
    )

    cmp_sql = ObligationItem(
        id="o3c",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="金额 >= 100",
        value_or_operator=">= 100",
    )
    assert not bound(cmp_sql, [make_claim("filter", "金额小于100元", conditions=["金额小于100元"])])
    assert not bound(
        cmp_sql, [make_claim("filter", "金额大于1000元", conditions=["金额大于1000元"])]
    )
    assert bound(cmp_sql, [make_claim("filter", "金额不低于100元", conditions=["金额不低于100元"])])
    assert bound(cmp_sql, [make_claim("filter", "金额不小于100元", conditions=["金额不小于100元"])])
    lte_sql = ObligationItem(
        id="o3c1",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="金额 <= 100",
        value_or_operator="<= 100",
    )
    assert bound(lte_sql, [make_claim("filter", "金额不大于100元", conditions=["金额不大于100元"])])
    assert not bound(
        lte_sql, [make_claim("filter", "金额不小于100元", conditions=["金额不小于100元"])]
    )

    cjk_cmp = ObligationItem(
        id="o3c2",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="金额 >= 100",
        value_or_operator=None,
    )
    assert not bound(
        cjk_cmp, [make_claim("filter", "金额小于1000元", conditions=["金额小于1000元"])]
    )
    assert bound(cjk_cmp, [make_claim("filter", "金额不低于100元", conditions=["金额不低于100元"])])

    non_span_op = ObligationItem(
        id="o3d",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="金额达到门槛",
        value_or_operator=">= 100",
    )
    assert not bound(
        non_span_op, [make_claim("filter", "金额达到门槛且小于100", conditions=["金额小于100"])]
    )

    ref_formula = ObligationItem(
        id="o4",
        kind="FORMULA",
        polarity="REQUIRED",
        source_span="使用结构文档中的占比规则",
        value_or_operator="遵循占比规则",
    )
    assert bound(ref_formula, [make_claim("definition", "使用结构文档中的占比规则")])

    real_formula = ObligationItem(
        id="o5",
        kind="FORMULA",
        polarity="REQUIRED",
        source_span="金额 * 0.5%",
        value_or_operator="0.5%",
    )
    assert not bound(real_formula, [make_claim("definition", "按0.5%计算")])
    assert bound(real_formula, [make_claim("formula", "金额 * 0.5%", formula="金额 * 0.5%")])

    fn_formula = ObligationItem(
        id="o6",
        kind="FORMULA",
        polarity="REQUIRED",
        source_span="ABS(amount)",
        value_or_operator=None,
    )
    assert not bound(fn_formula, [make_claim("definition", "金额绝对值")])
    assert not bound(fn_formula, [make_claim("formula", "SUM(amount)", formula="SUM(amount)")])
    assert not bound(fn_formula, [make_claim("formula", "MYABS(amount)", formula="MYABS(amount)")])
    assert bound(fn_formula, [make_claim("formula", "ABS(amount)", formula="ABS(amount)")])

    op_boundary = ObligationItem(
        id="o6b",
        kind="FORMULA",
        polarity="REQUIRED",
        source_span="ABS(amount)",
        value_or_operator="ABS",
    )
    assert not bound(op_boundary, [make_claim("formula", "MYABS(amount)", formula="MYABS(amount)")])

    non_date_period = ObligationItem(
        id="o7",
        kind="PERIOD",
        polarity="REQUIRED",
        source_span="该业务已下线，保留用于历史利润回溯",
        value_or_operator=None,
    )
    assert bound(non_date_period, [make_claim("definition", "该业务已下线，保留用于历史利润回溯")])
    assert not bound(non_date_period, [make_claim("definition", "当前在线业务正常计费")])

    iso_period = ObligationItem(
        id="o7b",
        kind="PERIOD",
        polarity="REQUIRED",
        source_span="2026-01-01 至 2026-02-01",
        value_or_operator=None,
    )
    assert not bound(iso_period, [make_claim("definition", "2026-01-01 至 2026-02-01 生效")])
    assert bound(
        iso_period,
        [
            make_claim(
                "definition",
                "区间内生效",
                effective_from="2026-01-01",
                effective_to="2026-02-01",
            )
        ],
    )

    excl_period = ObligationItem(
        id="o7c",
        kind="PERIOD",
        polarity="EXCLUDED",
        source_span="2024年之前不计入利润",
        value_or_operator=None,
    )
    assert not bound(excl_period, [make_claim("definition", "2024年之后计入利润")])
    assert not bound(excl_period, [make_claim("definition", "2024年之前计入利润")])
    assert bound(
        excl_period,
        [make_claim("exception", "2024年之前不计入利润", exceptions=["2024年之前不计入利润"])],
    )

    bare_col_period = ObligationItem(
        id="o8",
        kind="PERIOD",
        polarity="REQUIRED",
        source_span="`finished_time`",
        value_or_operator=None,
    )
    assert bound(bare_col_period, [make_claim("definition", "以订单完成时间作为业务时间口径")])
    bare_col_filter = ObligationItem(
        id="o8b",
        kind="FILTER",
        polarity="REQUIRED",
        source_span="`buyer_group_code`",
        value_or_operator="`buyer_group_code`",
    )
    assert bound(
        bare_col_filter,
        [make_claim("filter", "按默认采购分组筛选", conditions=["按默认采购分组筛选"])],
    )
    assert not bound(bare_col_filter, [make_claim("definition", "仅描述采购分组名称")])
    enum_filter = ObligationItem(
        id="o8c",
        kind="FILTER",
        polarity="REQUIRED",
        source_span="VIP_ONLY",
        value_or_operator="VIP_ONLY",
    )
    assert not bound(
        enum_filter,
        [make_claim("filter", "按普通渠道筛选", conditions=["按普通渠道筛选"])],
    )


def test_generated_quotes_rejected_for_advisory_and_substantive_defects():
    from semantica_agent.semantic_audit.wire import AuditWireV3

    for code in ("REDUNDANT_STATEMENT", "EXCEPTION_OMISSION"):
        with pytest.raises(ValueError, match="extra_forbidden"):
            AuditWireV3(
                verdicts=[
                    dict(
                        source_id="s",
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code=code, quote="伪造引文")],
                    )
                ]
            )


def test_v2_plan_and_verifier_partition_caps_and_cross_batch_isolation(kb):
    from semantica_agent.modules.distillation import semantic_batches, semantic_verify
    from semantica_agent.modules.distillation.evidence_identity import Rule

    engine, settings, run = setup(kb, 14)
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={
            "window": 131072,
            "target_input": 64000,
            "output": 24000,
            "synthesis_output": 24000,
            "synthesis_response_bytes": 65536,
        }
    )
    models = semantic_batches.platform(engine, settings)
    with Session(engine) as db:
        user_id = records.authorize(db, db.get(Run, run.run_id), settings, None)
    sources = list(semantic_pipeline._inputs(engine, settings, run, user_id))
    batches = list(semantic_verify.plan(run.target, sources, models))
    assert [len(b.sources) for b in batches] == [12, 2]
    ver_groups = list(
        semantic_verify._partition(
            sources[:10],
            lambda grp: (
                len(grp),
                semantic_verify._verifier_request(models[1], run.target, grp, None, []),
            ),
        )
    )
    assert [size for size, _ in ver_groups] == [8, 2]
    audit_groups = list(
        semantic_verify._partition(
            sources[:10],
            lambda grp: (
                len(grp),
                semantic_verify._verifier_request(models[1], run.target, grp, {}, []),
            ),
        )
    )
    assert [size for size, _ in audit_groups] == [6, 4]

    leaked_rule = Rule.model_validate(
        dict(
            target="有效订单",
            business_domain="交易",
            object="订单",
            applicable_scope="全量",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion="按 Amount 统计订单",
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )
    )
    leaks = semantic_verify.check_run_public_isolation(
        {"s1": [leaked_rule]},
        {"s2": {"fp2": {"mention_ids": ["m2"], "physical_evidence": [physical_item()]}}},
    )
    assert leaks == {"s1": "核验未通过 · PHYSICAL_LEAK"}


def test_cross_batch_isolation_demotes_leaked_source_even_on_batch_limit(kb):
    tail = f"来自 {TABLE}，SUM(Amount)"
    engine, settings, run = setup(kb, 3, False, tails=[tail, tail, tail])
    settings.synthesis_map_batches_per_job = 2
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 1800, "synthesis_response_bytes": 2000}
    )

    class CrossBatchLeak(Gateway):
        extract_calls = 0

        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "core_definitions" in result:
                self.extract_calls += 1
                c = result["core_definitions"][0]
                if self.extract_calls == 2:
                    c["rule"].update(
                        statement_type="formula",
                        assertion="按有效订单金额汇总",
                        formula="SUM(Amount)",
                        exceptions=["非测试单"],
                    )
                    result["formulas_and_grains"].append(result["core_definitions"].pop(0))
                    result["physical_evidence"] = [
                        dict(
                            candidate_id=c["id"],
                            formula="SUM(Amount)",
                            formula_span="SUM(Amount)",
                            source_tables=[TABLE],
                            grain_columns=[],
                            dimensions=[],
                            filters=[],
                        )
                    ]
                else:
                    c["rule"]["assertion"] = "有效订单按 Amount 统计且非测试"
            return result

    job = dispatch(kb[0], run, "start")
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=CrossBatchLeak(), job=job)
    assert done.phase == "blocked" and "批额度" in (done.blocker or "")
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert any(r.status == "VERIFIED" for r in rows)
        assert any(r.status == "PENDING" and "PHYSICAL_LEAK" in (r.reason or "") for r in rows)


@pytest.mark.parametrize("failure_mode", ["post_response_deadline", "pre_dispatch_budget"])
def test_cross_batch_isolation_demotes_leaked_source_on_budget_exit(kb, monkeypatch, failure_mode):
    from semantica_agent.modules.distillation import synthesis_router

    tail = f"来自 {TABLE}，SUM(Amount)"
    engine, settings, run = setup(kb, 3, False, tails=[tail, tail, tail])
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 1800, "synthesis_response_bytes": 2000}
    )
    orig_left = budget_ledger.Ledger.left
    orig_reserve = budget_ledger.Ledger.reserve
    expire_now = False

    def failing_left(self):
        if failure_mode == "post_response_deadline" and expire_now:
            raise TimeoutError("Investigation deadline exceeded")
        return orig_left(self)

    def failing_reserve(self, *args, **kwargs):
        if failure_mode == "pre_dispatch_budget" and expire_now:
            raise synthesis.BudgetError("Budget exhausted")
        return orig_reserve(self, *args, **kwargs)

    class CrossBatchLeakBudgetExit(Gateway):
        extract_calls = 0

        def respond(self, **kwargs):
            nonlocal expire_now
            result = super().respond(**kwargs)
            if "core_definitions" in result:
                self.extract_calls += 1
                c = result["core_definitions"][0]
                if self.extract_calls == 2:
                    c["rule"].update(
                        statement_type="formula",
                        assertion="按有效订单金额汇总",
                        formula="SUM(Amount)",
                        exceptions=["非测试单"],
                    )
                    result["formulas_and_grains"].append(result["core_definitions"].pop(0))
                    result["physical_evidence"] = [
                        dict(
                            candidate_id=c["id"],
                            formula="SUM(Amount)",
                            formula_span="SUM(Amount)",
                            source_tables=[TABLE],
                            grain_columns=[],
                            dimensions=[],
                            filters=[],
                        )
                    ]
                elif self.extract_calls == 1:
                    c["rule"]["assertion"] = "有效订单按 Amount 统计且非测试"
                else:
                    expire_now = True
            elif (
                "verdicts" in result
                and self.extract_calls == 2
                and failure_mode == "pre_dispatch_budget"
            ):
                expire_now = True
            return result

    monkeypatch.setattr(budget_ledger.Ledger, "left", failing_left)
    monkeypatch.setattr(budget_ledger.Ledger, "reserve", failing_reserve)
    job = dispatch(kb[0], run, "start")
    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=CrossBatchLeakBudgetExit(), job=job
    )
    assert done.phase == "blocked" and "预算" in (done.blocker or "")
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert any(r.status == "VERIFIED" for r in rows)
        leaked = [r for r in rows if r.status == "PENDING" and "PHYSICAL_LEAK" in (r.reason or "")]
        assert len(leaked) == 1 and leaked[0].rules == []
        for r in rows:
            item = synthesis_router._item(r, run.project_id)
            for link in item.rules:
                assert "Amount" not in (link.scope or "")


def test_cross_batch_isolation_demotes_previously_conflicted_leak_on_resume(kb):
    from semantica_agent.modules.distillation import synthesis_router

    tail = f"来自 {TABLE}，SUM(Amount)"
    engine, settings, run = setup(kb, 3, False, tails=[tail, tail, tail])
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 1800, "synthesis_response_bytes": 2000}
    )

    class ResumeConflictedLeak(Gateway):
        def __init__(self, phase):
            super().__init__("CONTRADICTORY")
            self.phase = phase
            self.extract_calls = 0

        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "core_definitions" in result:
                self.extract_calls += 1
                c = result["core_definitions"][0]
                if self.phase == 1:
                    if self.extract_calls == 1:
                        c["rule"]["assertion"] = "出票且非测试的订单有效"
                    elif self.extract_calls == 2:
                        c["rule"]["assertion"] = "有效订单按 Amount 统计且非测试"
                    else:
                        raise TimeoutError
                else:
                    c["rule"].update(
                        statement_type="formula",
                        assertion="按有效订单金额汇总",
                        formula="SUM(Amount)",
                        exceptions=["非测试单"],
                    )
                    result["formulas_and_grains"].append(result["core_definitions"].pop(0))
                    result["physical_evidence"] = [
                        dict(
                            candidate_id=c["id"],
                            formula="SUM(Amount)",
                            formula_span="SUM(Amount)",
                            source_tables=[TABLE],
                            grain_columns=[],
                            dimensions=[],
                            filters=[],
                        )
                    ]
            return result

    job1 = dispatch(kb[0], run, "run1")
    blocked = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=ResumeConflictedLeak(1), job=job1
    )
    assert blocked.phase == "blocked"
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert sorted(r.status for r in rows) == ["CONFLICTED", "CONFLICTED", "PENDING"]

    from test_synthesis_control import command, post

    retry = post(kb[0], blocked, body=dict(command(blocked.version, "run2"), retry_uncertain=True))
    assert retry.status_code == 200, retry.text
    job2 = claim_job(engine, retry.json()["data"]["job_id"])
    resumed = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=ResumeConflictedLeak(2), job=job2
    )
    assert resumed.phase == "blocked"
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        leaked = [r for r in rows if r.status == "PENDING" and "PHYSICAL_LEAK" in (r.reason or "")]
        assert len(leaked) == 1 and leaked[0].rules == []
        for r in rows:
            item = synthesis_router._item(r, run.project_id)
            for link in item.rules:
                assert "Amount" not in (link.scope or "")
                assert "Amount" not in (link.conflict_quote or "")


def test_formula_conflict_quote_redacts_physical_identifiers(kb):
    from semantica_agent.modules.distillation import synthesis_router

    tail = f"来自 {TABLE}，SUM(Amount) 与 AVG(Amount)"
    engine, settings, run = setup(kb, 2, False, tails=[tail, tail])
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 1800, "synthesis_response_bytes": 2000}
    )

    class ConflictingFormulas(Gateway):
        extract_calls = 0

        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "core_definitions" in result:
                self.extract_calls += 1
                c = result["core_definitions"][0]
                expr = "SUM(Amount)" if self.extract_calls == 1 else "AVG(Amount)"
                c["rule"].update(
                    statement_type="formula",
                    assertion=expr,
                    formula=expr,
                    exceptions=["非测试单"],
                )
                result["formulas_and_grains"].append(result["core_definitions"].pop(0))
                result["physical_evidence"] = [
                    dict(
                        candidate_id=c["id"],
                        formula=expr,
                        formula_span=expr,
                        source_tables=[TABLE],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                ]
            return result

    job = dispatch(kb[0], run, "formula-conflict")
    blocked = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=ConflictingFormulas(), job=job
    )
    assert blocked.phase == "blocked"
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert [r.status for r in rows] == ["CONFLICTED", "CONFLICTED"]
        for r in rows:
            item = synthesis_router._item(r, run.project_id)
            for link in item.rules:
                assert link.conflict_quote
                for forbidden in ("Amount", "SUM(", "AVG(", TABLE):
                    assert forbidden not in link.conflict_quote

    from test_synthesis_router import ROOT

    with Session(engine) as db, db.begin():
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        rows[0].rules = [
            dict(
                rows[0].rules[0],
                physical_evidence=[],
                rule=dict(
                    rows[0].rules[0]["rule"],
                    assertion="按 NetAmount 汇总",
                    formula="SUM(NetAmount)",
                ),
            )
        ]
        rows[1].rules = [
            dict(
                rows[1].rules[0],
                physical_evidence=[
                    dict(
                        candidate_id="c2",
                        formula="AVG(NetAmount)",
                        formula_span="AVG(NetAmount)",
                        source_tables=["`sales`.`factOrders`"],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                ],
                rule=dict(
                    rows[1].rules[0]["rule"],
                    assertion="按 factOrders 汇总",
                    formula="AVG(NetAmount)",
                ),
            )
        ]
    resp = kb[0].get(f"{ROOT}{run.run_id}/evidence?page=1&page_size=1")
    assert resp.status_code == 200, resp.text
    for item in resp.json()["data"]["items"]:
        for link in item["rules"]:
            assert link["conflict_quote"]
            for forbidden in ("NetAmount", "factOrders"):
                assert forbidden not in link["conflict_quote"]


def test_conflict_only_resume_demotes_leaked_conflicted_evidence(kb):
    from semantica_agent.modules.distillation import synthesis_router

    tail = f"来自 {TABLE}，SUM(Amount)"
    engine, settings, run = setup(kb, 2, False, tails=[tail, tail])
    with Session(engine) as db, db.begin():
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        rows[0].status = "CONFLICTED"
        rows[0].reason = semantic_reduce._CONFLICT
        rows[0].rules = [
            dict(
                fingerprint="fp-leak",
                status="CONFLICTED",
                reason=semantic_reduce._CONFLICT,
                mention_ids=[rows[0].mentions[0]["mention_id"]],
                rule=dict(
                    target=run.target,
                    business_domain="交易",
                    object="订单",
                    applicable_scope="全量",
                    effective_from=None,
                    effective_to=None,
                    statement_type="definition",
                    assertion="有效订单按 Amount 统计且非测试",
                    formula=None,
                    unit="不适用",
                    precision="不适用",
                    grain="不适用",
                    conditions=[],
                    exceptions=["非测试单"],
                ),
            )
        ]
        rows[1].status = "CONFLICTED"
        rows[1].reason = semantic_reduce._CONFLICT
        rows[1].rules = [
            dict(
                fingerprint="fp-phys",
                status="CONFLICTED",
                reason=semantic_reduce._CONFLICT,
                mention_ids=[rows[1].mentions[0]["mention_id"]],
                physical_evidence=[
                    dict(
                        candidate_id="c1",
                        formula="SUM(Amount)",
                        formula_span="SUM(Amount)",
                        source_tables=[TABLE],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                ],
                rule=dict(
                    target=run.target,
                    business_domain="交易",
                    object="订单",
                    applicable_scope="全量",
                    effective_from=None,
                    effective_to=None,
                    statement_type="formula",
                    assertion="按有效订单金额汇总",
                    formula="SUM(Amount)",
                    unit="元",
                    precision="两位小数",
                    grain="订单",
                    conditions=[],
                    exceptions=["非测试单"],
                ),
            )
        ]
        live = db.get(Run, run.run_id)
        live.phase = "blocked"
        live.blocker = "业务分歧 · 两阶段已核实双方原文，请核对范围、有效期和口径"

    with Session(engine) as db:
        live = db.get(Run, run.run_id)
    job = dispatch(kb[0], live, "conflict-only-resume")
    resumed = semantic_pipeline.analyze(engine, settings, run.run_id, client=Gateway(), job=job)
    assert resumed.phase == "blocked"
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        leaked = [r for r in rows if r.status == "PENDING" and "PHYSICAL_LEAK" in (r.reason or "")]
        assert len(leaked) == 1 and leaked[0].rules == []
        for r in rows:
            item = synthesis_router._item(r, run.project_id)
            for link in item.rules:
                assert "Amount" not in (link.scope or "")
                assert "Amount" not in (link.conflict_quote or "")


def test_empty_source_tables_physical_evidence_and_reference_neutral_classification(kb):
    from semantica_agent.modules.distillation.semantic_verify import validate_primary_v2

    engine, settings, run = setup(kb, 1, False, tails=["公式 SUM(Amount)，过滤 Category = 'A'"])
    with Session(engine) as db:
        user_id = records.authorize(db, db.get(Run, run.run_id), settings, None)
    sources = list(semantic_pipeline._inputs(engine, settings, run, user_id))
    payload = dict(target=run.target, sources=sources)
    answer = reply(payload)
    claim = answer["core_definitions"].pop()
    claim["rule"].update(
        statement_type="formula",
        assertion="按有效订单金额汇总",
        formula="SUM(Amount)",
        conditions=["仅统计A类订单"],
        exceptions=[],
    )
    answer["formulas_and_grains"].append(claim)
    answer["physical_evidence"] = [
        dict(
            candidate_id=claim["id"],
            formula="SUM(Amount)",
            formula_span="SUM(Amount)",
            source_tables=[],
            grain_columns=[],
            dimensions=[],
            filters=[
                dict(
                    kind="REQUIRED",
                    expression="Category = 'A'",
                    source_span="Category = 'A'",
                )
            ],
        )
    ]
    validated = validate_primary_v2(run.target, sources, answer)
    assert validated.physical_evidence[0].source_tables == []

    class RefNeutral(Gateway):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "inventories" in result:
                for inv in result["inventories"]:
                    inv["obligations"] = [
                        dict(
                            kind="CLASSIFICATION",
                            polarity="NEUTRAL",
                            evidence=pointer(
                                next(
                                    s
                                    for s in json.loads(
                                        json.loads(kwargs["request"])["messages"][1]["content"]
                                    )["sources"]
                                    if s["id"] == inv["source_id"]
                                ),
                                "非测试单",
                            ),
                        )
                    ]
                return result
            if "verdicts" in result:
                for v in result["verdicts"]:
                    v["dispositions"] = [
                        dict(
                            obligation_id="o1",
                            disposition="COVERED",
                            claim_ids=v["dispositions"][0]["claim_ids"],
                        )
                    ]
                return result
            if "core_definitions" in result:
                c = result["core_definitions"][0]
                r = c["rule"]
                c["rule"] = dict(
                    target=r["target"],
                    statement_type="reference",
                    assertion="有效订单为订单主类下的细项，参见结构文档。",
                    business_domain=r["business_domain"],
                    applicable_scope=r["applicable_scope"],
                )
            return result

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=RefNeutral())
    assert done.phase == "merged", done.blocker

    engine2, settings2, run2 = setup(kb, 1, False)

    class RefHidesRequired(RefNeutral):
        def respond(self, **kwargs):
            result = super().respond(**kwargs)
            if "inventories" in result:
                result["inventories"][0]["obligations"][0]["polarity"] = "REQUIRED"
            return result

    blocked = semantic_pipeline.analyze(engine2, settings2, run2.run_id, client=RefHidesRequired())
    assert blocked.phase == "blocked"
    with Session(engine2) as db:
        row = db.scalar(select(Evidence).filter_by(run_id=run2.run_id))
        assert row.status == "PENDING" and "MISSING_OBLIGATION" in (row.reason or "")


def test_stage2_prompt_keeps_target_and_separates_private_evidence():
    from semantica_agent.modules.distillation.semantic_verify import _EXTRACT, _INVENTORY

    assert "Keep the supplied target unchanged." in _EXTRACT
    assert "Keep private evidence separate from public semantic descriptions." in _EXTRACT
    assert "every supplied source" in _INVENTORY


def test_parallel_verifier_waves_use_concept_concurrency_and_respect_frozen_scopes(kb):
    from threading import Barrier, Lock

    engine, settings, run = setup(kb, 10)
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )
    inv_barrier = Barrier(4, timeout=5)
    audit_barrier = Barrier(4, timeout=5)
    peak_lock = Lock()
    active = 0
    peak = 0
    inv_seen = 0
    audit_seen = 0

    class FourWayGateway(Gateway):
        def respond(self, **kwargs):
            nonlocal active, peak, inv_seen, audit_seen
            body = json.loads(kwargs["request"])
            system = body["messages"][0]["content"]
            is_inv = '"InventoryWireV3"' in system
            is_audit = '"AuditWireV3"' in system
            if is_inv or is_audit:
                wait_barrier = None
                with peak_lock:
                    active += 1
                    peak = max(peak, active)
                    if is_inv and inv_seen < 4:
                        inv_seen += 1
                        wait_barrier = inv_barrier
                    elif is_audit and audit_seen < 4:
                        audit_seen += 1
                        wait_barrier = audit_barrier
                try:
                    if wait_barrier is not None:
                        wait_barrier.wait()
                    return super().respond(**kwargs)
                finally:
                    with peak_lock:
                        active -= 1
            return super().respond(**kwargs)

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=FourWayGateway())
    assert done.phase == "merged", done.blocker
    assert peak == 4


@pytest.mark.parametrize(
    "task_conc,concept_conc,expected_parallel",
    [(16, 2, 2), (4, 2, 2), (4, 4, 2), (1, 4, 1)],
    ids=["concept_limit_2", "legacy_concept_2", "legacy_task_4", "single_slot_task"],
)
def test_frozen_concurrency_scopes_bound_gateway_waves(
    kb, task_conc, concept_conc, expected_parallel
):
    from threading import Barrier, Lock

    engine, settings, run = setup(kb, 6)
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )
    budget_ledger.Ledger(
        engine,
        run.project_id,
        run.task_id,
        run.run_id,
        "seed",
        task=budget_ledger.Limits(86400, 64_000_000, 8_000_000, 10000, task_conc),
        concept=budget_ledger.Limits(3600, 2_000_000, 256_000, 512, concept_conc),
    )
    calls = semantic_batches.Calls(engine, settings, run, Gateway(), None)
    journal = records.Journal(calls, None)
    assert journal.max_parallel == expected_parallel

    scoped_lock = Lock()
    scoped_active = 0
    scoped_peak = 0
    inv_seen = 0
    inv_barrier = Barrier(expected_parallel, timeout=5) if expected_parallel > 1 else None

    class ScopedPeakGateway(Gateway):
        def respond(self, **kwargs):
            nonlocal scoped_active, scoped_peak, inv_seen
            body = json.loads(kwargs["request"])
            is_inv = '"InventoryWireV3"' in body["messages"][0]["content"]
            wait_here = None
            with scoped_lock:
                scoped_active += 1
                scoped_peak = max(scoped_peak, scoped_active)
                if is_inv and inv_barrier is not None and inv_seen < expected_parallel:
                    inv_seen += 1
                    wait_here = inv_barrier
            try:
                if wait_here is not None:
                    wait_here.wait()
                return super().respond(**kwargs)
            finally:
                with scoped_lock:
                    scoped_active -= 1

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=ScopedPeakGateway())
    assert done.phase == "merged", done.blocker
    assert scoped_peak == expected_parallel
    with Session(engine) as sdb:
        task_scope = sdb.get(budget_ledger._Scope, (run.project_id, run.task_id, "", ""))
        concept_scope = sdb.get(budget_ledger._Scope, (run.project_id, run.task_id, run.run_id, ""))
        assert task_scope.usage["in_flight"] == 0
        assert concept_scope.usage["in_flight"] == 0
        assert concept_scope.usage.get("failed_version") is None


@pytest.mark.parametrize(
    "bad_caps",
    [
        {"extract": True, "inventory": 8, "audit": 6},
        {"extract": 12.0, "inventory": 8, "audit": 6},
        {"extract": 0, "inventory": 8, "audit": 6},
        {"extract": None, "inventory": 8, "audit": 6},
        {"extract": 12, "inventory": 8},
        "invalid",
    ],
    ids=["bool", "float", "zero", "null", "missing_key", "not_dict"],
)
def test_corrupt_partition_caps_rejected_before_execution(kb, bad_caps):
    from semantica_agent.request_budget import BudgetError

    engine, settings, run = setup(kb, 2)
    calls = semantic_batches.Calls(engine, settings, run, Gateway(), None)
    corrupt_cfg = records.configuration(calls.models, policy=calls.policy)
    corrupt_cfg["partition_caps"] = bad_caps
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        live.config = corrupt_cfg
    with pytest.raises(BudgetError, match="执行配置已过期"):
        records.Journal(calls, None)


def test_legacy_run_crash_while_evidence_pending_recovers_without_replay(kb, monkeypatch):
    from semantica_agent.modules.distillation import semantic_verify

    engine, settings, run = setup(kb, 10)
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )
    calls = semantic_batches.Calls(engine, settings, run, Gateway(), None)
    legacy_cfg = records.configuration(calls.models, policy=calls.policy, partition_caps=None)
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        live.config = legacy_cfg

    orig_extract = semantic_verify.extract
    batch_calls = 0

    def crash_before_second_batch(journal, packed, metadata, **kwargs):
        nonlocal batch_calls
        batch_calls += 1
        if batch_calls == 2:
            raise RuntimeError("simulated worker crash before save")
        return orig_extract(journal, packed, metadata, **kwargs)

    monkeypatch.setattr(semantic_verify, "extract", crash_before_second_batch)
    first_gw = Gateway()
    with pytest.raises(RuntimeError, match="simulated worker crash"):
        semantic_pipeline.analyze(engine, settings, run.run_id, client=first_gw)
    monkeypatch.setattr(semantic_verify, "extract", orig_extract)
    with Session(engine) as db:
        evs = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert len(evs) == 10 and all(ev.status == "PENDING" for ev in evs)
        rows = list(db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)))
        assert rows and all(row.state == "verified" for row in rows)
    first_by_stage = {
        stage: {
            s["id"]
            for _, name, payload in first_gw.calls
            if name == stage
            for s in payload["sources"]
        }
        for stage in ("Stage2ExtractWireV3", "InventoryWireV3", "AuditWireV3")
    }
    assert len(first_by_stage["Stage2ExtractWireV3"]) == 6

    second_gw = Gateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=second_gw)
    assert done.phase == "merged", done.blocker
    for stage in ("Stage2ExtractWireV3", "InventoryWireV3", "AuditWireV3"):
        second_ids = {
            s["id"]
            for _, name, payload in second_gw.calls
            if name == stage
            for s in payload["sources"]
        }
        assert len(second_ids) == 4
        assert not (first_by_stage[stage] & second_ids), stage


def test_legacy_run_recovery_preserves_632_partition_caps_without_replaying_paid_calls(kb):
    engine, settings, run = setup(kb, 10)
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )
    calls = semantic_batches.Calls(engine, settings, run, Gateway(), None)
    legacy_cfg = records.configuration(calls.models, policy=calls.policy, partition_caps=None)
    assert "partition_caps" not in legacy_cfg
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        live.config = legacy_cfg
    settings.synthesis_map_batches_per_job = 1
    first_gw = Gateway()
    job1 = dispatch(kb[0], run, "start")
    paused_or_blocked = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=first_gw, job=job1
    )
    assert paused_or_blocked.phase == "blocked", paused_or_blocked.blocker
    first_extract_sizes = [
        len(payload["sources"])
        for _, name, payload in first_gw.calls
        if name == "Stage2ExtractWireV3"
    ]
    assert first_extract_sizes == [6], (paused_or_blocked.blocker, len(first_gw.calls))
    first_inv_sizes = [
        len(payload["sources"]) for _, name, payload in first_gw.calls if name == "InventoryWireV3"
    ]
    first_audit_sizes = [
        len(payload["sources"]) for _, name, payload in first_gw.calls if name == "AuditWireV3"
    ]
    assert first_inv_sizes and max(first_inv_sizes) <= 3
    assert first_audit_sizes and max(first_audit_sizes) <= 2
    first_by_stage = {
        stage: {
            s["id"]
            for _, name, payload in first_gw.calls
            if name == stage
            for s in payload["sources"]
        }
        for stage in ("Stage2ExtractWireV3", "InventoryWireV3", "AuditWireV3")
    }
    with Session(engine) as db:
        live = db.get(Run, run.run_id)
        assert "partition_caps" not in live.config
        ver = live.version
        records_count_before = len(
            list(db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)))
        )
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    res = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="resume",
        body=SynthesisCommand(expected_version=ver, idempotency_key="resume-legacy-632"),
    )
    settings.synthesis_map_batches_per_job = 6
    second_gw = Gateway()
    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=second_gw, job=claim_job(engine, res.job_id)
    )
    assert done.phase == "merged", done.blocker
    second_extract_sizes = [
        len(payload["sources"])
        for _, name, payload in second_gw.calls
        if name == "Stage2ExtractWireV3"
    ]
    assert second_extract_sizes == [4]
    second_inv_sizes = [
        len(payload["sources"]) for _, name, payload in second_gw.calls if name == "InventoryWireV3"
    ]
    second_audit_sizes = [
        len(payload["sources"]) for _, name, payload in second_gw.calls if name == "AuditWireV3"
    ]
    assert second_inv_sizes and max(second_inv_sizes) <= 3
    assert second_audit_sizes and max(second_audit_sizes) <= 2
    for stage in ("Stage2ExtractWireV3", "InventoryWireV3", "AuditWireV3"):
        second_ids = {
            s["id"]
            for _, name, payload in second_gw.calls
            if name == stage
            for s in payload["sources"]
        }
        assert not (first_by_stage[stage] & second_ids), (stage, first_by_stage[stage], second_ids)
    with Session(engine) as db:
        assert (
            len(list(db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id))))
            > records_count_before
        )


def test_occupied_legacy_task_concurrency_waits_without_poisoning_version(kb, monkeypatch):
    from threading import Event, Thread

    engine, settings, run = setup(kb, 10)
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )
    legacy_task = budget_ledger.Limits(86400, 64_000_000, 8_000_000, 10000, 4)
    sibling = budget_ledger.Ledger(
        engine, run.project_id, run.task_id, "other-concept", "sib", task=legacy_task
    )
    for idx in range(1, 5):
        sibling.reserve(f"sib-{idx}", calls=1, timeout=15)

    busy_observed = Event()
    orig_budget_error = budget_ledger._budget_error

    def observe_busy(scopes, amounts):
        err = orig_budget_error(scopes, amounts)
        if isinstance(err, budget_ledger.ConcurrencyBusyError):
            busy_observed.set()
        return err

    monkeypatch.setattr(budget_ledger, "_budget_error", observe_busy)

    def release_after_busy():
        assert busy_observed.wait(timeout=10)
        for idx in range(1, 5):
            sibling.settle(f"sib-{idx}", input_tokens=0, output_tokens=0)

    releaser = Thread(target=release_after_busy)
    releaser.start()
    try:
        done = semantic_pipeline.analyze(engine, settings, run.run_id, client=Gateway())
    finally:
        releaser.join(timeout=10)
    assert busy_observed.is_set()
    assert done.phase == "merged", done.blocker
    with Session(engine) as db:
        assert (
            budget_ledger.concept_failed_version(db, run.project_id, run.task_id, run.run_id)
            is None
        )


def test_stale_platform_config_during_concurrency_wait_aborts_unsent(kb, monkeypatch):
    from threading import Event, Thread

    engine, settings, run = setup(kb, 2, dual=False)
    single_slot = budget_ledger.Limits(86400, 64_000_000, 8_000_000, 10000, 1)
    sibling = budget_ledger.Ledger(
        engine, run.project_id, run.task_id, "other-concept", "sib", task=single_slot
    )
    sibling.reserve("sib-only", calls=1, timeout=15)
    job = dispatch(kb[0], run, "start")

    busy_observed = Event()
    orig_budget_error = budget_ledger._budget_error

    def observe_busy(scopes, amounts):
        err = orig_budget_error(scopes, amounts)
        if isinstance(err, budget_ledger.ConcurrencyBusyError):
            busy_observed.set()
        return err

    monkeypatch.setattr(budget_ledger, "_budget_error", observe_busy)

    def mutate_then_release():
        assert busy_observed.wait(timeout=10)
        with Session(engine) as db, db.begin():
            cfg = db.get(PlatformModelConfig, "default")
            cfg.version += 1
        sibling.settle("sib-only", input_tokens=0, output_tokens=0)

    worker_helper = Thread(target=mutate_then_release)
    worker_helper.start()
    gw = Gateway()
    try:
        done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw, job=job)
    finally:
        worker_helper.join(timeout=10)
    assert busy_observed.is_set()
    assert done.phase == "blocked"
    assert gw.calls == []
    with Session(engine) as db:
        rows = list(db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)))
        assert all(row.state != "sent" for row in rows)
        assert (
            budget_ledger.concept_failed_version(db, run.project_id, run.task_id, run.run_id)
            is None
        )


@pytest.mark.parametrize("timing", ["during_wait", "after_policy_check"])
def test_platform_credential_unbind_aborts_unsent_without_dispatch(kb, monkeypatch, timing):
    from threading import Event, Thread

    from semantica_agent.modules.credentials.models import Credential
    from semantica_agent.modules.credentials.usecases import PURPOSE_PLATFORM_LLM_SK

    engine, settings, run = setup(kb, 2, dual=False)
    single_slot = budget_ledger.Limits(86400, 64_000_000, 8_000_000, 10000, 1)
    sibling = budget_ledger.Ledger(
        engine, run.project_id, run.task_id, "other-concept", "sib", task=single_slot
    )
    sibling.reserve("sib-only", calls=1, timeout=15)
    job = dispatch(kb[0], run, "start")

    def delete_platform_sk():
        with Session(engine) as db, db.begin():
            row = db.scalar(
                select(Credential).where(
                    Credential.owner_type == "platform",
                    Credential.owner_id == "platform",
                    Credential.purpose == PURPOSE_PLATFORM_LLM_SK,
                )
            )
            if row is not None:
                db.delete(row)

    busy_observed = Event()
    orig_budget_error = budget_ledger._budget_error

    def observe_busy(scopes, amounts):
        err = orig_budget_error(scopes, amounts)
        if isinstance(err, budget_ledger.ConcurrencyBusyError):
            busy_observed.set()
        return err

    monkeypatch.setattr(budget_ledger, "_budget_error", observe_busy)
    if timing == "after_policy_check":
        orig_check_policy = semantic_batches.Calls.check_policy

        def unbind_right_after_policy(self):
            orig_check_policy(self)
            if busy_observed.is_set():
                delete_platform_sk()

        monkeypatch.setattr(semantic_batches.Calls, "check_policy", unbind_right_after_policy)

    def release_slot():
        assert busy_observed.wait(timeout=10)
        if timing == "during_wait":
            delete_platform_sk()
        sibling.settle("sib-only", input_tokens=0, output_tokens=0)

    helper = Thread(target=release_slot)
    helper.start()
    gw = Gateway()
    try:
        if timing == "during_wait":
            with pytest.raises(AppError) as err:
                semantic_pipeline.analyze(engine, settings, run.run_id, client=gw, job=job)
            assert err.value.code == "CREDENTIAL_MISSING_PLATFORM_LLM_SK"
        else:
            done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw, job=job)
            assert done.phase == "blocked"
    finally:
        helper.join(timeout=10)
    assert busy_observed.is_set()
    assert gw.calls == []
    with Session(engine) as db:
        rows = list(db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)))
        assert all(row.state != "sent" for row in rows)
        concept_scope = db.get(budget_ledger._Scope, (run.project_id, run.task_id, run.run_id, ""))
        assert concept_scope is None or concept_scope.usage["requests"] == 0


def test_large_batch_repair_partitions_to_fit_primary_input_window(kb):
    engine, settings, run = setup(kb, 10, dual=False)
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 27000 if name == primary else 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )

    class FailFirstAuditGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.failed_sources = set()
            self.repair_calls = []

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" in payload:
                self.repair_calls.append(len(payload["sources"]))
                return super().respond(request=request, model=model, **kwargs)
            reply_data = super().respond(request=request, model=model, **kwargs)
            if "AuditWireV3" in system["content"]:
                for v in reply_data["verdicts"]:
                    sid = v["source_id"]
                    if sid not in self.failed_sources:
                        self.failed_sources.add(sid)
                        v["verdict"] = "FAIL_REPAIRABLE"
                        v["defects"] = [
                            dict(
                                code="CONDITION_OMISSION",
                                obligation_id="o1",
                                detail="补齐条件说明" * 20,
                            )
                        ]
                        v["repair_hints"] = ["请补充完整条件说明" * 20]
            return reply_data

    gw = FailFirstAuditGateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw)
    assert done.phase == "merged", done.blocker
    assert len(gw.repair_calls) >= 2 and sum(gw.repair_calls) == 10


def test_repair_partition_backward_identifier_leak_and_unique_claim_ids(kb):
    from semantica_agent.modules.distillation import semantic_verify
    from semantica_agent.modules.distillation.semantic_verify import BatchSemanticExtractV2

    engine, settings, run = setup(
        kb,
        10,
        dual=False,
        tails=["公式 SUM(SecretMetricCol) 非测试单"] * 10,
    )
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 27000 if name == primary else 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )

    class BackwardLeakGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.failed_once = set()
            self.repair_idx = 0
            self.part1_ids = set()
            self.part2_ids = set()
            self.part2_reaudited = set()

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" in payload:
                self.repair_idx += 1
                data = super().respond(request=request, model=model, **kwargs)
                sids = [s["id"] for s in payload["sources"]]
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
                if self.repair_idx == 1:
                    self.part1_ids.update(sids)
                    for claim in data["core_definitions"]:
                        claim["rule"]["assertion"] = "剔除测试单后统计 SecretMetricCol 口径"
                elif self.repair_idx == 2:
                    self.part2_ids.update(sids)
                    first_src = payload["sources"][0]
                    cid = "f_phys_0"
                    data["formulas_and_grains"].append(
                        dict(
                            id=cid,
                            source_id=first_src["id"],
                            quote=source_text(first_src),
                            mention_ids=[m["mention_id"] for m in first_src["mentions"]],
                            rule=dict(
                                target=payload["target"],
                                business_domain="交易",
                                object="订单",
                                applicable_scope="全量",
                                effective_from=None,
                                effective_to=None,
                                statement_type="formula",
                                assertion="按净额汇总计算",
                                formula="SUM(SecretMetricCol)",
                                unit="元",
                                precision="两位小数",
                                grain="订单",
                                conditions=[],
                                exceptions=["非测试单"],
                            ),
                        )
                    )
                    for row in data["source_coverage"]:
                        if row["source_id"] == first_src["id"]:
                            row["rule_ids"].append(cid)
                    data.setdefault("physical_evidence", []).append(
                        dict(
                            candidate_id=cid,
                            formula="SUM(SecretMetricCol)",
                            formula_span=source_text(first_src),
                            source_tables=[],
                            grain_columns=[],
                            dimensions=[],
                            filters=[],
                        )
                    )
                return data
            if "Stage2ExtractWireV3" in system["content"]:
                data = super().respond(request=request, model=model, **kwargs)
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
                return data
            reply_data = super().respond(request=request, model=model, **kwargs)
            if "AuditWireV3" in system["content"]:
                for v in reply_data["verdicts"]:
                    sid = v["source_id"]
                    if sid not in self.failed_once:
                        self.failed_once.add(sid)
                        v["verdict"] = "FAIL_REPAIRABLE"
                        v["defects"] = [
                            dict(
                                code="CONDITION_OMISSION",
                                obligation_id="o1",
                                detail="补齐条件说明" * 20,
                            )
                        ]
                        v["repair_hints"] = ["请补充完整条件说明" * 20]
                    elif sid in self.part2_ids:
                        self.part2_reaudited.add(sid)
                        v["verdict"] = "FAIL_BLOCKING"
                        v["defects"] = [
                            dict(
                                code="FORMULA_OR_UNIT_DRIFT",
                                obligation_id="o1",
                                detail="公式存在口径偏差",
                            )
                        ]
            return reply_data

    gw = BackwardLeakGateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw)
    assert done.phase == "blocked"
    assert gw.part1_ids and gw.part2_ids and gw.part2_reaudited
    with Session(engine) as db:
        by_fp = {
            ev.fingerprint: ev for ev in db.scalars(select(Evidence).filter_by(run_id=run.run_id))
        }
        for sid in gw.part1_ids:
            assert by_fp[sid].status == "PENDING"
        for sid in gw.part2_ids:
            assert by_fp[sid].status == "PENDING"

    long_prefix = "c" * 126
    part_a = BatchSemanticExtractV2.model_validate(
        dict(
            core_definitions=[
                dict(
                    id=long_prefix + "1",
                    source_id="s1",
                    quote="q1",
                    mention_ids=["m1"],
                    rule=dict(
                        target="净额",
                        business_domain="交易",
                        applicable_scope="全量",
                        statement_type="process",
                        assertion="流程说明一",
                    ),
                ),
                dict(
                    id=long_prefix + "2",
                    source_id="s1",
                    quote="q1",
                    mention_ids=["m1"],
                    rule=dict(
                        target="净额",
                        business_domain="交易",
                        applicable_scope="全量",
                        statement_type="process",
                        assertion="流程说明二",
                    ),
                ),
                dict(
                    id="r_1",
                    source_id="s1",
                    quote="q1",
                    mention_ids=["m1"],
                    rule=dict(
                        target="净额",
                        business_domain="交易",
                        applicable_scope="全量",
                        statement_type="process",
                        assertion="流程说明三",
                    ),
                ),
            ],
            formulas_and_grains=[],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[
                dict(source_id="s1", rule_ids=[long_prefix + "1", long_prefix + "2", "r_1"])
            ],
            physical_evidence=[],
        )
    )
    part_b = BatchSemanticExtractV2.model_validate(
        dict(
            core_definitions=[
                dict(
                    id="r_2",
                    source_id="s2",
                    quote="q2",
                    mention_ids=["m2"],
                    rule=dict(
                        target="净额",
                        business_domain="交易",
                        applicable_scope="全量",
                        statement_type="process",
                        assertion="流程说明四",
                    ),
                )
            ],
            formulas_and_grains=[],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[dict(source_id="s2", rule_ids=["r_2"])],
            physical_evidence=[],
        )
    )
    merged = semantic_verify._merge_extract_batches([part_a, part_b])
    all_ids = [c.id for c in merged.core_definitions]
    assert len(all_ids) == len(set(all_ids)) == 4


def test_turn0_accepted_assertion_scrubbed_when_rejected_repair_introduces_identifier(kb):
    engine, settings, run = setup(
        kb,
        4,
        dual=False,
        tails=["公式 SUM(SecretMetricCol) 非测试单"] * 4,
    )
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )

    class Turn0AcceptThenRepairIntroducesIdentifierGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.turn0_accepted = None
            self.repaired_target = None
            self.reaudited = False

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" in payload:
                data = super().respond(request=request, model=model, **kwargs)
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
                first_src = payload["sources"][0]
                self.repaired_target = first_src["id"]
                cid = "f_repair_0"
                data["formulas_and_grains"].append(
                    dict(
                        id=cid,
                        source_id=first_src["id"],
                        quote=source_text(first_src),
                        mention_ids=[m["mention_id"] for m in first_src["mentions"]],
                        rule=dict(
                            target=payload["target"],
                            business_domain="交易",
                            object="订单",
                            applicable_scope="全量",
                            effective_from=None,
                            effective_to=None,
                            statement_type="formula",
                            assertion="按净额汇总计算",
                            formula="SUM(SecretMetricCol)",
                            unit="元",
                            precision="两位小数",
                            grain="订单",
                            conditions=[],
                            exceptions=["非测试单"],
                        ),
                    )
                )
                for row in data["source_coverage"]:
                    if row["source_id"] == first_src["id"]:
                        row["rule_ids"].append(cid)
                data.setdefault("physical_evidence", []).append(
                    dict(
                        candidate_id=cid,
                        formula="SUM(SecretMetricCol)",
                        formula_span=source_text(first_src),
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                )
                return data
            if "Stage2ExtractWireV3" in system["content"]:
                data = super().respond(request=request, model=model, **kwargs)
                self.turn0_accepted = data["core_definitions"][0]["source_id"]
                for idx, claim in enumerate(data["core_definitions"]):
                    claim["rule"]["assertion"] = (
                        "剔除测试单后统计 SecretMetricCol 口径"
                        if idx == 0
                        else "出票且剔除测试单的有效订单"
                    )
                return data
            reply_data = super().respond(request=request, model=model, **kwargs)
            if "AuditWireV3" in system["content"]:
                for v in reply_data["verdicts"]:
                    sid = v["source_id"]
                    if sid == self.repaired_target:
                        self.reaudited = True
                        v["verdict"] = "FAIL_BLOCKING"
                        v["defects"] = [
                            dict(
                                code="FORMULA_OR_UNIT_DRIFT",
                                obligation_id="o1",
                                detail="公式存在口径偏差",
                            )
                        ]
                    elif sid != self.turn0_accepted and self.repaired_target is None:
                        v["verdict"] = "FAIL_REPAIRABLE"
                        v["defects"] = [
                            dict(
                                code="CONDITION_OMISSION",
                                obligation_id="o1",
                                detail="需补充公式定义",
                            )
                        ]
                        v["repair_hints"] = ["请补充公式定义"]
            return reply_data

    gw = Turn0AcceptThenRepairIntroducesIdentifierGateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw)
    assert done.phase == "blocked"
    assert gw.turn0_accepted and gw.repaired_target and gw.reaudited
    with Session(engine) as db:
        by_fp = {
            ev.fingerprint: ev for ev in db.scalars(select(Evidence).filter_by(run_id=run.run_id))
        }
        assert by_fp[gw.turn0_accepted].status == "PENDING"
        assert "PHYSICAL_LEAK" in (by_fp[gw.turn0_accepted].reason or "")
        assert by_fp[gw.repaired_target].status == "PENDING"


def test_restricted_identifiers_survive_resume_after_rejected_repair(kb):
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    engine, settings, run = setup(
        kb,
        4,
        dual=False,
        tails=["公式 SUM(SecretMetricCol) 非测试单"] * 4,
    )
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )

    class InitialRejectedRepairGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.turn0_accepted = None
            self.repaired_target = None

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" in payload:
                data = super().respond(request=request, model=model, **kwargs)
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
                first_src = payload["sources"][0]
                self.repaired_target = first_src["id"]
                cid = "f_repair_0"
                data["formulas_and_grains"].append(
                    dict(
                        id=cid,
                        source_id=first_src["id"],
                        quote=source_text(first_src),
                        mention_ids=[m["mention_id"] for m in first_src["mentions"]],
                        rule=dict(
                            target=payload["target"],
                            business_domain="交易",
                            object="订单",
                            applicable_scope="全量",
                            effective_from=None,
                            effective_to=None,
                            statement_type="formula",
                            assertion="按净额汇总计算",
                            formula="SUM(SecretMetricCol)",
                            unit="元",
                            precision="两位小数",
                            grain="订单",
                            conditions=[],
                            exceptions=["非测试单"],
                        ),
                    )
                )
                for row in data["source_coverage"]:
                    if row["source_id"] == first_src["id"]:
                        row["rule_ids"].append(cid)
                data.setdefault("physical_evidence", []).append(
                    dict(
                        candidate_id=cid,
                        formula="SUM(SecretMetricCol)",
                        formula_span=source_text(first_src),
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                )
                return data
            if "Stage2ExtractWireV3" in system["content"]:
                data = super().respond(request=request, model=model, **kwargs)
                self.turn0_accepted = data["core_definitions"][0]["source_id"]
                for idx, claim in enumerate(data["core_definitions"]):
                    claim["rule"]["assertion"] = (
                        "剔除测试单后统计 SecretMetricCol 口径"
                        if idx == 0
                        else "出票且剔除测试单的有效订单"
                    )
                return data
            reply_data = super().respond(request=request, model=model, **kwargs)
            if "AuditWireV3" in system["content"]:
                for v in reply_data["verdicts"]:
                    sid = v["source_id"]
                    if sid == self.repaired_target:
                        v["verdict"] = "FAIL_BLOCKING"
                        v["defects"] = [
                            dict(
                                code="FORMULA_OR_UNIT_DRIFT",
                                obligation_id="o1",
                                detail="公式存在口径偏差",
                            )
                        ]
                    elif sid != self.turn0_accepted and self.repaired_target is None:
                        v["verdict"] = "FAIL_REPAIRABLE"
                        v["defects"] = [
                            dict(
                                code="CONDITION_OMISSION",
                                obligation_id="o1",
                                detail="需补充公式定义",
                            )
                        ]
                        v["repair_hints"] = ["请补充公式定义"]
            return reply_data

    job1 = dispatch(kb[0], run, "start")
    gw1 = InitialRejectedRepairGateway()
    blocked = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw1, job=job1)
    assert blocked.phase == "blocked"
    with Session(engine) as db:
        ver = db.get(Run, run.run_id).version
        ev_leaked = db.get(Evidence, (run.run_id, gw1.turn0_accepted))
        assert ev_leaked.status == "PENDING" and "PHYSICAL_LEAK" in (ev_leaked.reason or "")

    res = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="resume",
        body=SynthesisCommand(expected_version=ver, idempotency_key="resume-after-rejected-repair"),
    )

    class RepeatingLeakOnResumeGateway(Gateway):
        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in body["messages"][0]["content"]:
                for claim in data["core_definitions"]:
                    if claim["source_id"] == gw1.turn0_accepted:
                        claim["rule"]["assertion"] = "剔除测试单后统计 SecretMetricCol 口径"
                    else:
                        claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
            return data

    resumed_done = semantic_pipeline.analyze(
        engine,
        settings,
        run.run_id,
        client=RepeatingLeakOnResumeGateway(),
        job=claim_job(engine, res.job_id),
    )
    assert resumed_done.phase == "blocked"
    with Session(engine) as db:
        ev_leaked = db.get(Evidence, (run.run_id, gw1.turn0_accepted))
        assert ev_leaked.status == "PENDING"


@pytest.mark.parametrize("failure_kind", ["timeout", "response_budget"])
def test_cross_batch_restricted_identifiers_scrub_earlier_batch_on_reaudit_failure(
    kb, failure_kind
):
    engine, settings, run = setup(
        kb,
        4,
        dual=False,
        tails=["公式 SUM(SecretMetricCol) 非测试单"] * 4,
    )
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 2400, "synthesis_output": 2400, "synthesis_response_bytes": 4096}
    )

    class CrossBatchReauditFailureGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.extract_batches = 0
            self.batch1_ids = set()
            self.batch2_repair_ids = set()
            self.repair_done = False

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" in payload:
                self.repair_done = True
                data = super().respond(request=request, model=model, **kwargs)
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
                first_src = payload["sources"][0]
                cid = "f_b2_0"
                data["formulas_and_grains"].append(
                    dict(
                        id=cid,
                        source_id=first_src["id"],
                        quote=source_text(first_src),
                        mention_ids=[m["mention_id"] for m in first_src["mentions"]],
                        rule=dict(
                            target=payload["target"],
                            business_domain="交易",
                            object="订单",
                            applicable_scope="全量",
                            effective_from=None,
                            effective_to=None,
                            statement_type="formula",
                            assertion="按净额汇总计算",
                            formula="SUM(SecretMetricCol)",
                            unit="元",
                            precision="两位小数",
                            grain="订单",
                            conditions=[],
                            exceptions=["非测试单"],
                        ),
                    )
                )
                for row in data["source_coverage"]:
                    if row["source_id"] == first_src["id"]:
                        row["rule_ids"].append(cid)
                data.setdefault("physical_evidence", []).append(
                    dict(
                        candidate_id=cid,
                        formula="SUM(SecretMetricCol)",
                        formula_span=source_text(first_src),
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                )
                return data
            if "Stage2ExtractWireV3" in system["content"]:
                self.extract_batches += 1
                data = super().respond(request=request, model=model, **kwargs)
                sids = [s["id"] for s in payload["sources"]]
                if self.extract_batches == 1:
                    self.batch1_ids.update(sids)
                    for claim in data["core_definitions"]:
                        claim["rule"]["assertion"] = "剔除测试单后统计 SecretMetricCol 口径"
                else:
                    self.batch2_repair_ids.update(sids)
                    for claim in data["core_definitions"]:
                        claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
                return data
            reply_data = super().respond(request=request, model=model, **kwargs)
            if "AuditWireV3" in system["content"]:
                sids = {s["id"] for s in payload["sources"]}
                if sids & self.batch2_repair_ids:
                    if not self.repair_done:
                        for v in reply_data["verdicts"]:
                            v["verdict"] = "FAIL_REPAIRABLE"
                            v["defects"] = [
                                dict(
                                    code="CONDITION_OMISSION",
                                    obligation_id="o1",
                                    detail="需补充公式定义",
                                )
                            ]
                            v["repair_hints"] = ["请补充公式定义"]
                    elif failure_kind == "timeout":
                        raise TimeoutError("simulated re-audit timeout")
                    else:
                        return {
                            "text": "x"
                            * settings.platform_model_budgets[model].audit_response_byte_limit
                        }
            return reply_data

    gw = CrossBatchReauditFailureGateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw)
    assert done.phase == "blocked"
    assert gw.batch1_ids and gw.repair_done
    with Session(engine) as db:
        for sid in gw.batch1_ids:
            ev = db.get(Evidence, (run.run_id, sid))
            assert ev.status == "PENDING", (sid, ev.status, ev.reason)
            assert "PHYSICAL_LEAK" in (ev.reason or "")


def test_primary_validation_rejection_preserves_grounded_identifiers(kb):
    engine, settings, run = setup(
        kb,
        4,
        dual=False,
        tails=["公式 SUM(SecretMetricCol) 非测试单"] * 4,
    )
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )

    class RejectedRepairWithGroundedFormulaGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.turn0_accepted = None
            self.repair_calls = 0

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" in payload:
                self.repair_calls += 1
                data = super().respond(request=request, model=model, **kwargs)
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "剔除测试单后统计 SecretMetricCol 口径"
                first_src = payload["sources"][0]
                cid = "f_bad_repair_0"
                data["formulas_and_grains"].append(
                    dict(
                        id=cid,
                        source_id=first_src["id"],
                        quote=source_text(first_src),
                        mention_ids=[m["mention_id"] for m in first_src["mentions"]],
                        rule=dict(
                            target=payload["target"],
                            business_domain="交易",
                            object="订单",
                            applicable_scope="全量",
                            effective_from=None,
                            effective_to=None,
                            statement_type="formula",
                            assertion="按净额汇总计算",
                            formula="SUM(SecretMetricCol)",
                            unit="元",
                            precision="两位小数",
                            grain="订单",
                            conditions=[],
                            exceptions=["非测试单"],
                        ),
                    )
                )
                for row in data["source_coverage"]:
                    if row["source_id"] == first_src["id"]:
                        row["rule_ids"].append(cid)
                data.setdefault("physical_evidence", []).append(
                    dict(
                        candidate_id=cid,
                        formula="SUM(SecretMetricCol)",
                        formula_span=source_text(first_src),
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                )
                return data
            if "Stage2ExtractWireV3" in system["content"]:
                data = super().respond(request=request, model=model, **kwargs)
                self.turn0_accepted = data["core_definitions"][0]["source_id"]
                for idx, claim in enumerate(data["core_definitions"]):
                    claim["rule"]["assertion"] = (
                        "剔除测试单后统计 SecretMetricCol 口径"
                        if idx == 0
                        else "出票且剔除测试单的有效订单"
                    )
                return data
            reply_data = super().respond(request=request, model=model, **kwargs)
            if "AuditWireV3" in system["content"]:
                for v in reply_data["verdicts"]:
                    if v["source_id"] != self.turn0_accepted:
                        v["verdict"] = "FAIL_REPAIRABLE"
                        v["defects"] = [
                            dict(
                                code="CONDITION_OMISSION",
                                obligation_id="o1",
                                detail="需补充公式定义",
                            )
                        ]
                        v["repair_hints"] = ["请补充公式定义"]
            return reply_data

    gw = RejectedRepairWithGroundedFormulaGateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw)
    assert done.phase == "blocked"
    assert gw.turn0_accepted and gw.repair_calls == 1
    with Session(engine) as db:
        ev = db.get(Evidence, (run.run_id, gw.turn0_accepted))
        assert ev.status == "PENDING"
        assert "PHYSICAL_LEAK" in (ev.reason or "")


@pytest.mark.parametrize(
    "variant",
    ["valid_then_unknown", "unknown_then_valid", "valid_then_null_span", "non_ascii_then_invalid"],
)
def test_mixed_validity_physical_evidence_preserves_grounded_identifiers_across_resume(kb, variant):
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    secret_ident = "秘密金额" if variant == "non_ascii_then_invalid" else "SecretMetricCol"
    engine, settings, run = setup(
        kb,
        4,
        dual=False,
        tails=[f"公式 SUM({secret_ident}) 非测试单"] * 4,
    )
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )

    class MixedValidityPhysicalGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.turn0_accepted = None
            self.repair_calls = 0

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" in payload:
                self.repair_calls += 1
                data = super().respond(request=request, model=model, **kwargs)
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
                first_src = payload["sources"][0]
                cid = "f_mixed_0"
                data["formulas_and_grains"].append(
                    dict(
                        id=cid,
                        source_id=first_src["id"],
                        quote=source_text(first_src),
                        mention_ids=[m["mention_id"] for m in first_src["mentions"]],
                        rule=dict(
                            target=payload["target"],
                            business_domain="交易",
                            object="订单",
                            applicable_scope="全量",
                            effective_from=None,
                            effective_to=None,
                            statement_type="formula",
                            assertion="按净额汇总计算",
                            formula=f"SUM({secret_ident})",
                            unit="元",
                            precision="两位小数",
                            grain="订单",
                            conditions=[],
                            exceptions=["非测试单"],
                        ),
                    )
                )
                for row in data["source_coverage"]:
                    if row["source_id"] == first_src["id"]:
                        row["rule_ids"].append(cid)
                valid_item = dict(
                    candidate_id=cid,
                    formula=f"SUM({secret_ident})",
                    formula_span=source_text(first_src),
                    source_tables=[],
                    grain_columns=[],
                    dimensions=[],
                    filters=[],
                )
                bad_item = (
                    dict(
                        candidate_id=cid,
                        formula="SUM(OtherCol)",
                        formula_span=None,
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                    if variant == "valid_then_null_span"
                    else dict(
                        candidate_id="unknown_candidate_id",
                        formula="SUM(OtherCol)",
                        formula_span=source_text(first_src),
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                )
                items = (
                    [bad_item, valid_item]
                    if variant == "unknown_then_valid"
                    else [valid_item, bad_item]
                )
                data.setdefault("physical_evidence", []).extend(items)
                return data
            if "Stage2ExtractWireV3" in system["content"]:
                data = super().respond(request=request, model=model, **kwargs)
                self.turn0_accepted = data["core_definitions"][0]["source_id"]
                for idx, claim in enumerate(data["core_definitions"]):
                    claim["rule"]["assertion"] = (
                        f"剔除测试单后统计 {secret_ident} 口径"
                        if idx == 0
                        else "出票且剔除测试单的有效订单"
                    )
                return data
            reply_data = super().respond(request=request, model=model, **kwargs)
            if "AuditWireV3" in system["content"]:
                for v in reply_data["verdicts"]:
                    if v["source_id"] != self.turn0_accepted:
                        v["verdict"] = "FAIL_REPAIRABLE"
                        v["defects"] = [
                            dict(
                                code="CONDITION_OMISSION",
                                obligation_id="o1",
                                detail="需补充公式定义",
                            )
                        ]
                        v["repair_hints"] = ["请补充公式定义"]
            return reply_data

    job1 = dispatch(kb[0], run, "start")
    gw1 = MixedValidityPhysicalGateway()
    blocked = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw1, job=job1)
    assert blocked.phase == "blocked"
    assert gw1.turn0_accepted and gw1.repair_calls == 10
    with Session(engine) as db:
        ev = db.get(Evidence, (run.run_id, gw1.turn0_accepted))
        assert ev.status == "PENDING" and "PHYSICAL_LEAK" in (ev.reason or "")
        ver = db.get(Run, run.run_id).version

    res = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="resume",
        body=SynthesisCommand(expected_version=ver, idempotency_key=f"resume-mixed-{variant}"),
    )

    class RepeatLeakGateway(Gateway):
        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in body["messages"][0]["content"]:
                for claim in data["core_definitions"]:
                    if claim["source_id"] == gw1.turn0_accepted:
                        claim["rule"]["assertion"] = f"剔除测试单后统计 {secret_ident} 口径"
                    else:
                        claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
            return data

    resumed = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=RepeatLeakGateway(), job=claim_job(engine, res.job_id)
    )
    assert resumed.phase == "blocked"
    with Session(engine) as db:
        ev = db.get(Evidence, (run.run_id, gw1.turn0_accepted))
        assert ev.status == "PENDING"


@pytest.mark.parametrize(
    "corruption",
    [
        "bad_checksum",
        "bad_schema",
        "bad_attempt_ids",
        "null_attempts",
        "null_restricted_ids",
        "unparseable_physical_formula",
    ],
)
def test_corrupt_persisted_restriction_checkpoints_fail_closed(kb, corruption):
    engine, settings, run = setup(kb, 2, dual=False)
    with Session(engine) as db, db.begin():
        if corruption == "bad_checksum":
            db.add(
                records.BatchRecord(
                    run_id=run.run_id,
                    stage="repair",
                    digest="corrupt-checksum",
                    ordinal=1,
                    inputs=[],
                    state="verified",
                    result={"core_definitions": []},
                    checksum="0" * 64,
                    attempts=[],
                )
            )
        elif corruption == "bad_schema":
            bad_res = {"invalid_key": True}
            db.add(
                records.BatchRecord(
                    run_id=run.run_id,
                    stage="repair",
                    digest="corrupt-schema",
                    ordinal=1,
                    inputs=[],
                    state="verified",
                    result=bad_res,
                    checksum=records.digest(bad_res),
                    attempts=[],
                )
            )
        elif corruption == "unparseable_physical_formula":
            bad_phys = dict(
                core_definitions=[],
                formulas_and_grains=[],
                filters_and_exclusions=[],
                exceptions_and_boundaries=[],
                intra_batch_conflicts=[],
                unresolved_subterms=[],
                source_coverage=[],
                physical_evidence=[
                    dict(
                        candidate_id="c1",
                        formula="SUM(((",
                        formula_span="SUM(((",
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                ],
            )
            db.add(
                records.BatchRecord(
                    run_id=run.run_id,
                    stage="repair",
                    digest="corrupt-phys",
                    ordinal=1,
                    inputs=[],
                    state="verified",
                    result=bad_phys,
                    checksum=records.digest(bad_phys),
                    attempts=[],
                )
            )
        elif corruption == "null_attempts":
            db.add(
                records.BatchRecord(
                    run_id=run.run_id,
                    stage="repair",
                    digest="corrupt-null-attempts",
                    ordinal=1,
                    inputs=[],
                    state="rejected",
                    result={},
                    checksum=records.digest({}),
                    attempts=None,
                )
            )
        elif corruption == "null_restricted_ids":
            db.add(
                records.BatchRecord(
                    run_id=run.run_id,
                    stage="repair",
                    digest="corrupt-null-rids",
                    ordinal=1,
                    inputs=[],
                    state="rejected",
                    result={},
                    checksum=records.digest({}),
                    attempts=[{"request": "t1", "restricted_identifiers": None}],
                )
            )
        else:
            db.add(
                records.BatchRecord(
                    run_id=run.run_id,
                    stage="repair",
                    digest="corrupt-attempt",
                    ordinal=1,
                    inputs=[],
                    state="rejected",
                    result={},
                    checksum=records.digest({}),
                    attempts=[{"request": "t1", "restricted_identifiers": [123]}],
                )
            )
    with pytest.raises(AppError) as err:
        semantic_pipeline.analyze(engine, settings, run.run_id, client=Gateway())
    assert err.value.code == "SYNTHESIS_UNRESOLVED"


def test_post_dispatch_app_error_preserves_uncertain_receipt_and_ungrounded_formula_ignored(kb):
    engine, settings, run = setup(kb, 2, dual=False)
    job = dispatch(kb[0], run, "start")

    class PostDispatchErrorGateway(Gateway):
        def respond(self, **kwargs):
            raise AppError(
                status_code=412,
                code="CREDENTIAL_NOT_BOUND",
                message="injected post-dispatch credential error",
            )

    with pytest.raises(AppError) as err:
        semantic_pipeline.analyze(
            engine, settings, run.run_id, client=PostDispatchErrorGateway(), job=job
        )
    assert err.value.code == "CREDENTIAL_NOT_BOUND"
    with Session(engine) as db:
        rows = list(db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)))
        assert any(row.state == "sent" for row in rows)
        concept_scope = db.get(budget_ledger._Scope, (run.project_id, run.task_id, run.run_id, ""))
        assert concept_scope is not None and concept_scope.usage["requests"] == 1
    with pytest.raises(AppError) as err2:
        semantic_pipeline.analyze(engine, settings, run.run_id, client=Gateway(), job=job)
    assert err2.value.code == "SYNTHESIS_USAGE_UNCERTAIN"

    from semantica_agent.modules.distillation.evidence_identity import _SOURCE
    from semantica_agent.modules.distillation.semantic_verify import (
        evidence_fingerprint,
        validate_primary_v2,
    )

    anchor = {k: "x" for k in _SOURCE} | {"start_line": 2, "end_line": 2}
    text = "有效订单需已出票且非测试单"
    sid = evidence_fingerprint(anchor, text)
    src = {"id": sid, "anchor": anchor, "text": text, "mentions": [{"mention_id": "m1"}]}
    invented_payload = dict(
        core_definitions=[],
        formulas_and_grains=[
            dict(
                id="f_inv",
                source_id=sid,
                quote=text,
                mention_ids=["m1"],
                rule=dict(
                    target="有效订单",
                    business_domain="交易",
                    object="订单",
                    applicable_scope="全量",
                    effective_from=None,
                    effective_to=None,
                    statement_type="formula",
                    assertion="按业务口径汇总",
                    formula="SUM(InventedTerm)",
                    unit="元",
                    precision="两位小数",
                    grain="订单",
                    conditions=[],
                    exceptions=["非测试单"],
                ),
            )
        ],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
        source_coverage=[dict(source_id=sid, rule_ids=["f_inv"])],
        physical_evidence=[],
    )
    discovered = set()
    validated_invented = validate_primary_v2(
        "有效订单", [src], invented_payload, discovered=discovered
    )
    assert "InventedTerm" not in discovered
    from semantica_agent.modules.distillation.semantic_verify import _batch_restricted

    assert "InventedTerm" not in _batch_restricted(validated_invented, source_texts={sid: text})
    assert "InventedTerm" not in _batch_restricted(validated_invented)
    from semantica_agent.modules.distillation.semantic_verify import check_run_public_isolation

    leaks = check_run_public_isolation(
        {
            sid: [validated_invented.formulas_and_grains[0].rule],
            "other": [
                validated_invented.formulas_and_grains[0].rule.model_copy(
                    update=dict(
                        statement_type="definition",
                        formula=None,
                        assertion="业务术语 InventedTerm 说明",
                    )
                )
            ],
        },
        {},
        source_texts={sid: text, "other": "业务术语 InventedTerm 说明"},
    )
    assert leaks == {}


@pytest.mark.parametrize(
    "case",
    [
        "dup_id_last",
        "dup_id_after_valid",
        "rule_null_table",
        "rule_null_formula_with_span",
        "rule_null_non_ascii_formula",
        "required_filter_null_span",
        "example_filter_null_span",
        "exploratory_filter_null_span",
        "statement_type_null_formula",
        "qualified_non_ascii_formula",
        "long_unicode_aggregate",
        "null_span_non_ascii",
        "null_span_table",
        "null_span_grain",
        "null_span_dim",
        "null_span_filter",
    ],
)
def test_raw_physical_harvest_handles_duplicate_ids_and_null_formula_span(kb, case):
    from semantica_agent.modules.distillation.evidence_identity import _SOURCE
    from semantica_agent.modules.distillation.semantic_verify import (
        evidence_fingerprint,
        validate_primary_v2,
    )

    anchor = {k: "x" for k in _SOURCE} | {"start_line": 2, "end_line": 2}
    long_expr = "SUM(" + " + ".join(f"秘密列_{i}" for i in range(450)) + ")"
    text = (
        "来源表 db.sec_tbl 粒度 sec_grain 维度 sec_dim 过滤 sec_flag = 1 SecretFlag "
        "公式 SUM(SecretMetricCol) SUM(秘密金额) SUM(秘密表.秘密金额) "
        + (long_expr if case == "long_unicode_aggregate" else "")
    )
    sid = evidence_fingerprint(anchor, text)
    src = {"id": sid, "anchor": anchor, "text": text, "mentions": [{"mention_id": "m1"}]}
    valid_claim = dict(
        id="c1",
        source_id=sid,
        quote=text,
        mention_ids=["m1"],
        rule=dict(
            target="有效订单",
            business_domain="交易",
            object="订单",
            applicable_scope="全量",
            effective_from=None,
            effective_to=None,
            statement_type="formula",
            assertion="按口径汇总",
            formula="SUM(秘密金额)" if case == "null_span_non_ascii" else "SUM(SecretMetricCol)",
            unit="元",
            precision="两位小数",
            grain="订单",
            conditions=[],
            exceptions=[],
        ),
    )
    if case in ("dup_id_last", "dup_id_after_valid"):
        dup_invalid = dict(
            id="c1",
            source_id=sid,
            quote=text,
            mention_ids=["m1"],
            rule=dict(
                target="有效订单",
                business_domain="交易",
                object="订单",
                applicable_scope="全量",
                effective_from=None,
                effective_to=None,
                statement_type="definition",
                assertion="重复 ID 覆盖",
                formula=None,
                unit="不适用",
                precision="不适用",
                grain="不适用",
                conditions=[],
                exceptions=[],
            ),
        )
        raw_payload = dict(
            core_definitions=[dup_invalid] if case == "dup_id_last" else [],
            formulas_and_grains=[valid_claim, dup_invalid]
            if case == "dup_id_after_valid"
            else [valid_claim],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[dict(source_id=sid, rule_ids=["c1"])],
            physical_evidence=[
                dict(
                    candidate_id="c1",
                    formula="SUM(SecretMetricCol)",
                    formula_span=text,
                    source_tables=[],
                    grain_columns=[],
                    dimensions=[],
                    filters=[],
                )
            ],
        )
        expected_id = "SecretMetricCol"
    elif case in ("rule_null_table", "rule_null_formula_with_span", "rule_null_non_ascii_formula"):
        phys = (
            dict(
                candidate_id="c1",
                formula=None,
                formula_span=None,
                source_tables=["db.sec_tbl"],
                grain_columns=[],
                dimensions=[],
                filters=[],
            )
            if case == "rule_null_table"
            else dict(
                candidate_id="c1",
                formula="SUM(秘密金额)"
                if case == "rule_null_non_ascii_formula"
                else "SUM(SecretMetricCol)",
                formula_span="SUM(秘密金额)"
                if case == "rule_null_non_ascii_formula"
                else "公式 SUM(SecretMetricCol)",
                source_tables=[],
                grain_columns=[],
                dimensions=[],
                filters=[],
            )
        )
        raw_payload = dict(
            core_definitions=[
                dict(id="c1", source_id=sid, quote=text, mention_ids=["m1"], rule=None)
            ],
            formulas_and_grains=[],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[dict(source_id=sid, rule_ids=["c1"])],
            physical_evidence=[phys],
        )
        expected_id = {
            "rule_null_table": "sec_tbl",
            "rule_null_formula_with_span": "SecretMetricCol",
            "rule_null_non_ascii_formula": "秘密金额",
        }[case]
    elif case in (
        "required_filter_null_span",
        "example_filter_null_span",
        "exploratory_filter_null_span",
    ):
        f_kind = {
            "required_filter_null_span": "REQUIRED",
            "example_filter_null_span": "EXAMPLE",
            "exploratory_filter_null_span": "EXPLORATORY",
        }[case]
        f_expr = "sec_flag = 1" if case == "required_filter_null_span" else "SecretFlag"
        raw_payload = dict(
            core_definitions=[],
            formulas_and_grains=[valid_claim],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[dict(source_id=sid, rule_ids=["c1"])],
            physical_evidence=[
                dict(
                    candidate_id="c1",
                    formula="SUM(SecretMetricCol)",
                    formula_span="公式 SUM(SecretMetricCol)",
                    source_tables=[],
                    grain_columns=[],
                    dimensions=[],
                    filters=[dict(kind=f_kind, expression=f_expr, source_span=None)],
                )
            ],
        )
        expected_id = "sec_flag" if case == "required_filter_null_span" else "SecretFlag"
    elif case in (
        "statement_type_null_formula",
        "qualified_non_ascii_formula",
        "long_unicode_aggregate",
    ):
        bad_claim = json.loads(json.dumps(valid_claim))
        bad_claim["rule"]["statement_type"] = None
        bad_claim["rule"]["formula"] = (
            "SUM(秘密表.秘密金额)"
            if case == "qualified_non_ascii_formula"
            else long_expr
            if case == "long_unicode_aggregate"
            else "SUM(秘密金额)"
        )
        raw_payload = dict(
            core_definitions=[],
            formulas_and_grains=[bad_claim],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[dict(source_id=sid, rule_ids=["c1"])],
            physical_evidence=[],
        )
        expected_id = (
            "秘密表"
            if case == "qualified_non_ascii_formula"
            else "秘密列_449"
            if case == "long_unicode_aggregate"
            else "秘密金额"
        )
    else:
        phys = dict(
            candidate_id="c1",
            formula="SUM(秘密金额)" if case == "null_span_non_ascii" else "SUM(SecretMetricCol)",
            formula_span=None,
            source_tables=["db.sec_tbl"] if case == "null_span_table" else [],
            grain_columns=["sec_grain"] if case == "null_span_grain" else [],
            dimensions=["sec_dim"] if case == "null_span_dim" else [],
            filters=[
                dict(kind="REQUIRED", expression="sec_flag = 1", source_span="过滤 sec_flag = 1")
            ]
            if case == "null_span_filter"
            else [],
        )
        raw_payload = dict(
            core_definitions=[],
            formulas_and_grains=[valid_claim],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[dict(source_id=sid, rule_ids=["c1"])],
            physical_evidence=[phys],
        )
        expected_id = {
            "null_span_non_ascii": "秘密金额",
            "null_span_table": "sec_tbl",
            "null_span_grain": "sec_grain",
            "null_span_dim": "sec_dim",
            "null_span_filter": "sec_flag",
        }[case]
    discovered = set()
    with pytest.raises(ValueError):
        validate_primary_v2("有效订单", [src], raw_payload, discovered=discovered)
    assert expected_id in discovered


def test_reanalysis_inherits_parent_rejected_restrictions_and_rejects_malformed_parent(kb):
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    engine, settings, run = setup(
        kb,
        4,
        dual=False,
        tails=["公式 SUM(SecretMetricCol) 非测试单"] * 4,
    )
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )

    class ParentRejectedThenRetryCleanGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.extract_calls = 0
            self.first_sid = None

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" not in payload:
                self.extract_calls += 1
                data = super().respond(request=request, model=model, **kwargs)
                self.first_sid = data["core_definitions"][0]["source_id"]
                if self.extract_calls == 1:
                    first_src = payload["sources"][0]
                    cid = "f_parent_0"
                    for claim in data["core_definitions"]:
                        claim["rule"]["assertion"] = "剔除测试单后统计 SecretMetricCol 口径"
                    data["formulas_and_grains"].append(
                        dict(
                            id=cid,
                            source_id=first_src["id"],
                            quote=source_text(first_src),
                            mention_ids=[m["mention_id"] for m in first_src["mentions"]],
                            rule=dict(
                                target=payload["target"],
                                business_domain="交易",
                                object="订单",
                                applicable_scope="全量",
                                effective_from=None,
                                effective_to=None,
                                statement_type="formula",
                                assertion="按口径汇总",
                                formula="SUM(SecretMetricCol)",
                                unit="元",
                                precision="两位小数",
                                grain="订单",
                                conditions=[],
                                exceptions=["非测试单"],
                            ),
                        )
                    )
                    for row in data["source_coverage"]:
                        if row["source_id"] == first_src["id"]:
                            row["rule_ids"].append(cid)
                    data.setdefault("physical_evidence", []).append(
                        dict(
                            candidate_id=cid,
                            formula="SUM(SecretMetricCol)",
                            formula_span=source_text(first_src),
                            source_tables=[],
                            grain_columns=[],
                            dimensions=[],
                            filters=[],
                        )
                    )
                    return data
                for idx, claim in enumerate(data["core_definitions"]):
                    claim["rule"]["assertion"] = (
                        "剔除测试单后统计 SecretMetricCol 口径"
                        if idx == 0
                        else "出票且剔除测试单的有效订单"
                    )
                return data
            return super().respond(request=request, model=model, **kwargs)

    job1 = dispatch(kb[0], run, "start")
    gw1 = ParentRejectedThenRetryCleanGateway()
    parent_done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw1, job=job1)
    assert parent_done.phase == "blocked"
    assert gw1.extract_calls == 1
    with Session(engine) as db:
        parent_ver = db.get(Run, run.run_id).version

    res = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="reanalyze",
        body=SynthesisCommand(expected_version=parent_ver, idempotency_key="reanalyze-inherit"),
    )
    child_id = res.synthesis_run_id

    class ChildRepeatLeakGateway(Gateway):
        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in body["messages"][0]["content"]:
                for claim in data["core_definitions"]:
                    if claim["source_id"] == gw1.first_sid:
                        claim["rule"]["assertion"] = "剔除测试单后统计 SecretMetricCol 口径"
                    else:
                        claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
            return data

    child_done = semantic_pipeline.analyze(
        engine,
        settings,
        child_id,
        client=ChildRepeatLeakGateway(),
        job=claim_job(engine, res.job_id),
    )
    assert child_done.phase == "blocked"
    with Session(engine) as db:
        assert db.get(Evidence, (child_id, gw1.first_sid)).status == "PENDING"
        child_ver = db.get(Run, child_id).version
        bad_phys = dict(
            core_definitions=[],
            formulas_and_grains=[],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[],
            physical_evidence=[
                dict(
                    candidate_id="c1",
                    formula="SUM(((",
                    formula_span="SUM(((",
                    source_tables=[],
                    grain_columns=[],
                    dimensions=[],
                    filters=[],
                )
            ],
        )
        db.add(
            records.BatchRecord(
                run_id=child_id,
                stage="repair",
                digest="bad-parent-phys",
                ordinal=99,
                inputs=[],
                state="verified",
                result=bad_phys,
                checksum=records.digest(bad_phys),
                attempts=[],
            )
        )
        db.commit()

    res2 = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=child_id,
        user_id=run.user_id,
        action="reanalyze",
        body=SynthesisCommand(expected_version=child_ver, idempotency_key="reanalyze-bad-parent"),
    )
    with pytest.raises(AppError) as err:
        semantic_pipeline.analyze(
            engine,
            settings,
            res2.synthesis_run_id,
            client=Gateway(),
            job=claim_job(engine, res2.job_id),
        )
    assert err.value.code == "SYNTHESIS_UNRESOLVED"


def test_inherited_restriction_child_resumes_cleanly_and_rejects_fabricated_quote(kb):
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    engine, settings, run = setup(
        kb,
        4,
        dual=False,
        tails=["公式 SUM(SecretMetricCol) 非测试单"] * 4,
    )
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )

    class CleanParentGateway(Gateway):
        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in body["messages"][0]["content"]:
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
            return data

    job1 = dispatch(kb[0], run, "start")
    parent_done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=CleanParentGateway(), job=job1
    )
    assert parent_done.phase == "merged"
    with Session(engine) as db, db.begin():
        rec = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id, stage="extract"))
        rec.attempts = [{**rec.attempts[-1], "restricted_identifiers": ["SecretMetricCol"]}]
        parent_ver = db.get(Run, run.run_id).version

    res = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="reanalyze",
        body=SynthesisCommand(
            expected_version=parent_ver, idempotency_key="reanalyze-clean-inherit"
        ),
    )
    child_id = res.synthesis_run_id
    child_done = semantic_pipeline.analyze(
        engine, settings, child_id, client=CleanParentGateway(), job=claim_job(engine, res.job_id)
    )
    assert child_done.phase == "merged"
    with Session(engine) as db, db.begin():
        child_rec = db.scalar(
            select(records.BatchRecord).filter_by(run_id=child_id, stage="extract")
        )
        assert child_rec is not None and child_rec.attempts
        assert child_rec.attempts[0].get("job") is None
        assert child_rec.attempts[0].get("restricted_identifiers") == ["SecretMetricCol"]
        live_child = db.get(Run, child_id)
        live_child.phase = "blocked"
        child_ver = live_child.version

    res_resume = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=child_id,
        user_id=run.user_id,
        action="resume",
        body=SynthesisCommand(expected_version=child_ver, idempotency_key="resume-inherited-child"),
    )
    resumed = semantic_pipeline.analyze(
        engine,
        settings,
        child_id,
        client=CleanParentGateway(),
        job=claim_job(engine, res_resume.job_id),
    )
    assert resumed.phase == "merged"

    with Session(engine) as db, db.begin():
        child_rec = db.scalar(
            select(records.BatchRecord).filter_by(run_id=child_id, stage="extract")
        )
        tampered = json.loads(json.dumps(child_rec.result))
        tampered["core_definitions"][0]["quote"] = "完全捏造不存在的原文引用"
        child_rec.result = tampered
        child_rec.checksum = records.digest(tampered)
        live_child = db.get(Run, child_id)
        child_ver2 = live_child.version

    res_grand = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=child_id,
        user_id=run.user_id,
        action="reanalyze",
        body=SynthesisCommand(expected_version=child_ver2, idempotency_key="reanalyze-fab-quote"),
    )
    with pytest.raises(AppError) as err:
        semantic_pipeline.analyze(
            engine,
            settings,
            res_grand.synthesis_run_id,
            client=CleanParentGateway(),
            job=claim_job(engine, res_grand.job_id),
        )
    assert err.value.code == "SYNTHESIS_UNRESOLVED"


def test_four_way_worker_pause_and_resume_cleanly_settles_reservations(kb):
    from threading import Barrier, Lock

    from test_synthesis_control import command, post

    engine, settings, run = setup(kb, 10)
    for name, budget in list(settings.platform_model_budgets.items()):
        settings.platform_model_budgets[name] = budget.model_copy(
            update={
                "window": 131072,
                "target_input": 64000,
                "output": 24000,
                "synthesis_output": 24000,
                "synthesis_response_bytes": 65536,
                "audit_output": 12000,
                "audit_response_bytes": 98304,
            }
        )
    job = dispatch(kb[0], run, "start")
    lock = Lock()
    paused_sent = False
    inv_barrier = Barrier(4, timeout=5)
    inv_seen = 0
    active = 0
    peak = 0

    class PauseInFourWayWaveGateway(Gateway):
        def respond(self, **kwargs):
            nonlocal paused_sent, inv_seen, active, peak
            body = json.loads(kwargs["request"])
            is_inv = '"InventoryWireV3"' in body["messages"][0]["content"]
            wait_here = None
            with lock:
                if is_inv:
                    active += 1
                    peak = max(peak, active)
                    if inv_seen < 4:
                        inv_seen += 1
                        wait_here = inv_barrier
            try:
                if wait_here is not None:
                    wait_here.wait()
                result = super().respond(**kwargs)
            finally:
                if is_inv:
                    with lock:
                        active -= 1
            if is_inv:
                should_pause = False
                with lock:
                    if not paused_sent:
                        paused_sent = True
                        should_pause = True
                if should_pause:
                    resp = post(kb[0], run, "pause", command(job.payload["version"], "pause-4way"))
                    assert resp.json()["data"]["phase"] == "pausing"
            return result

    with pytest.raises(synthesis_worker.Paused):
        semantic_pipeline.analyze(
            engine, settings, run.run_id, client=PauseInFourWayWaveGateway(), job=job
        )
    assert peak == 4
    with Session(engine) as db:
        paused_run = db.get(Run, run.run_id)
        assert paused_run.phase == "paused"
        rows = db.scalars(select(records.BatchRecord).filter_by(run_id=run.run_id)).all()
        assert all(row.state != "sent" for row in rows)
        concept_scope = db.get(budget_ledger._Scope, (run.project_id, run.task_id, run.run_id, ""))
        assert concept_scope.usage["in_flight"] == 0
        assert concept_scope.usage.get("failed_version") is None
        ver = paused_run.version

    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    resumed = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="resume",
        body=SynthesisCommand(expected_version=ver, idempotency_key="resume-4way"),
    )
    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=Gateway(), job=claim_job(engine, resumed.job_id)
    )
    assert done.phase == "merged", done.blocker


def test_business_arithmetic_formula_does_not_trigger_false_physical_leak(kb):
    engine, settings, run = setup(
        kb,
        1,
        dual=False,
        tails=["有效订单=实付-退款，扣除退款且非测试单"],
    )

    class BusinessArithmeticGateway(Gateway):
        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in system["content"]:
                src = payload["sources"][0]
                cid = "f_biz_0"
                data["core_definitions"] = []
                data["formulas_and_grains"] = [
                    dict(
                        id=cid,
                        source_id=src["id"],
                        quote=source_text(src),
                        mention_ids=[m["mention_id"] for m in src["mentions"]],
                        rule=dict(
                            target=payload["target"],
                            business_domain="交易",
                            object="订单",
                            applicable_scope="全量",
                            effective_from=None,
                            effective_to=None,
                            statement_type="formula",
                            assertion="有效订单=实付-退款",
                            formula="有效订单=实付-退款",
                            unit="元",
                            precision="两位小数",
                            grain="订单",
                            conditions=["扣除退款"],
                            exceptions=["非测试单"],
                        ),
                    )
                ]
                data["source_coverage"] = [dict(source_id=src["id"], rule_ids=[cid])]
                data["physical_evidence"] = []
            return data

    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=BusinessArithmeticGateway()
    )
    assert done.phase == "merged", done.blocker


@pytest.mark.parametrize("exclude_source", [False, True])
@pytest.mark.parametrize(
    "case_key,formula_expr,leaked_token",
    [
        ("plain", "SUM(秘密金额)", "秘密金额"),
        ("qualified", "SUM(秘密表.秘密金额)", "秘密表"),
        ("case_when", "CASE WHEN 秘密标志=1 THEN SUM(秘密金额) ELSE 0 END", "秘密金额"),
        ("markdown_sql", "`SUM(秘密表.秘密金额)`", "秘密表"),
        ("quoted_paren_col", "`秘密金额(1)`", "秘密金额(1)"),
    ],
)
def test_legacy_non_ascii_formula_only_checkpoint_recovery_blocks_leak(
    kb, exclude_source, case_key, formula_expr, leaked_token
):
    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    engine, settings, run = setup(
        kb,
        2,
        dual=False,
        tails=[
            f"汇总口径 {formula_expr} 非测试单",
            "业务说明按全量非测试单统计",
        ],
    )
    with Session(engine) as db:
        ev_rows = db.scalars(select(Evidence).filter_by(run_id=run.run_id)).all()
        texts = semantic_pipeline._load_frozen_texts(
            engine,
            settings,
            run,
            run.user_id,
            [dict(id=e.fingerprint, anchor=e.anchor, mentions=e.mentions) for e in ev_rows],
        )
        src0_fp = next(e.fingerprint for e in ev_rows if formula_expr in texts[e.fingerprint])
        src1_fp = next(e.fingerprint for e in ev_rows if e.fingerprint != src0_fp)
    with Session(engine) as db, db.begin():
        src0 = db.get(Evidence, (run.run_id, src0_fp))
        src1 = db.get(Evidence, (run.run_id, src1_fp))
        legacy_batch = dict(
            core_definitions=[],
            formulas_and_grains=[
                dict(
                    id="f_legacy_0",
                    source_id=src0.fingerprint,
                    quote="非测试单",
                    mention_ids=[m["mention_id"] for m in src0.mentions],
                    rule=dict(
                        target=run.target,
                        business_domain="交易",
                        object="订单",
                        applicable_scope="全量",
                        effective_from=None,
                        effective_to=None,
                        statement_type="formula",
                        assertion="按口径汇总",
                        formula=formula_expr,
                        unit="元",
                        precision="两位小数",
                        grain="订单",
                        conditions=[],
                        exceptions=["非测试单"],
                    ),
                )
            ],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
            source_coverage=[dict(source_id=src0.fingerprint, rule_ids=["f_legacy_0"])],
            physical_evidence=[],
        )
        db.add(
            records.BatchRecord(
                run_id=run.run_id,
                stage="repair",
                digest="legacy-non-ascii-formula",
                ordinal=1,
                inputs=[src0.fingerprint],
                state="verified",
                result=legacy_batch,
                checksum=records.digest(legacy_batch),
                attempts=[],
            )
        )
        if exclude_source:
            src0.status = "EXCLUDED"
            src0.required = False
            src0.reason = "人工排除"
            src0.rules = []
        live_run = db.get(Run, run.run_id)
        calls = semantic_batches.Calls(engine, settings, live_run, None)
        live_run.config = records.configuration(calls.models, policy=calls.policy)
        live_run.phase = "blocked"
        ver = live_run.version
        leaked_fp = src1.fingerprint

    class LeakNonAsciiGateway(Gateway):
        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in body["messages"][0]["content"]:
                for claim in data["core_definitions"]:
                    if claim["source_id"] == leaked_fp:
                        claim["rule"]["assertion"] = f"剔除测试单后统计 {leaked_token} 口径"
                    else:
                        claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
            return data

    res = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="resume",
        body=SynthesisCommand(
            expected_version=ver,
            idempotency_key=f"resume-legacy-{exclude_source}-{case_key}",
        ),
    )
    done = semantic_pipeline.analyze(
        engine,
        settings,
        run.run_id,
        client=LeakNonAsciiGateway(),
        job=claim_job(engine, res.job_id),
    )
    assert done.phase == "blocked"
    with Session(engine) as db:
        ev = db.get(Evidence, (run.run_id, leaked_fp))
        assert ev.status == "PENDING" and "PHYSICAL_LEAK" in (ev.reason or "")
        extract_rec = db.scalar(
            select(records.BatchRecord)
            .filter_by(run_id=run.run_id, stage="extract")
            .order_by(records.BatchRecord.ordinal)
        )
        assert extract_rec is not None and extract_rec.state == "verified"
        if not exclude_source:
            clean_ev = db.get(Evidence, (run.run_id, src0_fp))
            assert clean_ev.status == "MERGED"
        proposals = db.scalars(
            select(DistillationProposal).filter_by(project_id=run.project_id)
        ).all()
        assert not proposals


@pytest.mark.parametrize(
    "case",
    [
        "EXAMPLE",
        "EXPLORATORY",
        "null_statement_type",
        "bare_unicode_col_null_span",
        "missing_claim_source_id",
        "unparseable_exploratory_filter",
        "compound_placeholder_filter",
    ],
)
def test_rejected_repair_non_explanatory_filters_and_null_statement_type_block_leak(kb, case):
    from semantica_agent.modules.distillation.models import DistillationProposal
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    engine, settings, run = setup(
        kb,
        2,
        dual=False,
        tails=[
            (
                "过滤 SecretFlag 秘密标志 = <time> 金额 < 100 AND 秘密标志 > 0 "
                "AND 日期 = <time> 公式 SUM(秘密金额) 字段 秘密金额 非测试单"
            ),
            "业务说明按全量非测试单统计",
        ],
    )
    with Session(engine) as db:
        ev_rows = db.scalars(select(Evidence).filter_by(run_id=run.run_id)).all()
        texts = semantic_pipeline._load_frozen_texts(
            engine,
            settings,
            run,
            run.user_id,
            [dict(id=e.fingerprint, anchor=e.anchor, mentions=e.mentions) for e in ev_rows],
        )
        src0_fp = next(e.fingerprint for e in ev_rows if "SecretFlag" in texts[e.fingerprint])

    leaked_token = {
        "EXAMPLE": "SecretFlag",
        "EXPLORATORY": "SecretFlag",
        "null_statement_type": "秘密金额",
        "bare_unicode_col_null_span": "秘密金额",
        "missing_claim_source_id": "秘密金额",
        "unparseable_exploratory_filter": "秘密标志",
        "compound_placeholder_filter": "秘密标志",
    }[case]

    class RejectMalformedRepairGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.repaired = False

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in system["content"] and "repair_hints" in payload:
                self.repaired = True
                src = payload["sources"][0]
                cid = "f_bad_0"
                bad_rule = dict(
                    target=payload["target"],
                    business_domain="交易",
                    object="订单",
                    applicable_scope="全量",
                    effective_from=None,
                    effective_to=None,
                    statement_type=None if case == "null_statement_type" else "formula",
                    assertion="按口径汇总",
                    formula="SUM(秘密金额)",
                    unit="元",
                    precision="两位小数",
                    grain="订单",
                    conditions=[],
                    exceptions=["非测试单"],
                )
                data["core_definitions"] = []
                data["formulas_and_grains"] = [
                    dict(
                        id=cid,
                        source_id=None if case == "missing_claim_source_id" else src["id"],
                        quote=source_text(src),
                        mention_ids=[m["mention_id"] for m in src["mentions"]],
                        rule=None if case == "bare_unicode_col_null_span" else bad_rule,
                    )
                ]
                data["source_coverage"] = [dict(source_id=src["id"], rule_ids=[cid])]
                if case in ("null_statement_type", "missing_claim_source_id"):
                    data["physical_evidence"] = []
                elif case == "bare_unicode_col_null_span":
                    data["physical_evidence"] = [
                        dict(
                            candidate_id=cid,
                            formula="秘密金额",
                            formula_span=None,
                            source_tables=[],
                            grain_columns=[],
                            dimensions=[],
                            filters=[],
                        )
                    ]
                elif case in ("unparseable_exploratory_filter", "compound_placeholder_filter"):
                    f_expr = (
                        "金额 < 100 AND 秘密标志 > 0 AND 日期 = <time>"
                        if case == "compound_placeholder_filter"
                        else "秘密标志 = <time>"
                    )
                    data["physical_evidence"] = [
                        dict(
                            candidate_id=cid,
                            formula="1",
                            formula_span=None,
                            source_tables=[],
                            grain_columns=[],
                            dimensions=[],
                            filters=[
                                dict(
                                    kind="EXPLORATORY",
                                    expression=f_expr,
                                    source_span=None,
                                )
                            ],
                        )
                    ]
                else:
                    data["physical_evidence"] = [
                        dict(
                            candidate_id=cid,
                            formula="SUM(秘密金额)",
                            formula_span="SUM(秘密金额)",
                            source_tables=[],
                            grain_columns=[],
                            dimensions=[],
                            filters=[dict(kind=case, expression="SecretFlag", source_span=None)],
                        )
                    ]
                return data
            if "Stage2ExtractWireV3" in system["content"]:
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = "出票且剔除测试单的有效订单"
                return data
            if "AuditWireV3" in system["content"] and not self.repaired:
                for v in data["verdicts"]:
                    if v["source_id"] == src0_fp:
                        v["verdict"] = "FAIL_REPAIRABLE"
                        v["defects"] = [
                            dict(
                                code="CONDITION_OMISSION",
                                obligation_id="o1",
                                detail="需补充公式定义",
                            )
                        ]
                        v["repair_hints"] = ["请补充公式定义"]
            return data

    job1 = dispatch(kb[0], run, "start")
    blocked = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=RejectMalformedRepairGateway(), job=job1
    )
    assert blocked.phase == "blocked"
    with Session(engine) as db:
        ver = db.get(Run, run.run_id).version

    class RepeatLeakOnResumeGateway(Gateway):
        echoed = False

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            data = super().respond(request=request, model=model, **kwargs)
            if "AuditWireV3" in body["messages"][0]["content"] and not self.echoed:
                (vote,) = data["verdicts"]
                assert vote["source_id"] == src0_fp
                vote.update(
                    verdict="FAIL_REPAIRABLE",
                    defects=[dict(code="CONDITION_OMISSION", obligation_id="o1")],
                    repair_hints=["核对适用条件"],
                )
            if "Stage2ExtractWireV3" in body["messages"][0]["content"]:
                assert "repair_hints" in json.loads(body["messages"][1]["content"])
                self.echoed = True
                for claim in data["core_definitions"]:
                    claim["rule"]["assertion"] = f"剔除测试单后统计 {leaked_token} 口径"
            return data

    res = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="resume",
        body=SynthesisCommand(expected_version=ver, idempotency_key=f"resume-malformed-{case}"),
    )
    gateway = RepeatLeakOnResumeGateway()
    resumed = semantic_pipeline.analyze(
        engine,
        settings,
        run.run_id,
        client=gateway,
        job=claim_job(engine, res.job_id),
    )
    assert gateway.echoed and resumed.phase == "blocked"
    with Session(engine) as db:
        assert db.get(Evidence, (run.run_id, src0_fp)).status == "PENDING"
        proposals = db.scalars(
            select(DistillationProposal).filter_by(project_id=run.project_id)
        ).all()
        assert not proposals


def test_malformed_business_arithmetic_physical_evidence_retry_succeeds(kb):
    engine, settings, run = setup(
        kb,
        1,
        dual=False,
        tails=["有效订单=实付-退款，扣除退款且非测试单"],
    )

    class MalformedFirstThenCleanBusinessGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.extract_calls = 0

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in system["content"]:
                self.extract_calls += 1
                src = payload["sources"][0]
                cid = "f_biz_0"
                data["core_definitions"] = []
                data["formulas_and_grains"] = [
                    dict(
                        id=cid,
                        source_id=src["id"],
                        quote=source_text(src),
                        mention_ids=[m["mention_id"] for m in src["mentions"]],
                        rule=dict(
                            target=payload["target"],
                            business_domain="交易",
                            object="订单",
                            applicable_scope="全量",
                            effective_from=None,
                            effective_to=None,
                            statement_type="formula",
                            assertion="有效订单=实付-退款",
                            formula="有效订单=实付-退款",
                            unit="元",
                            precision="两位小数",
                            grain="订单",
                            conditions=["扣除退款"],
                            exceptions=["非测试单"],
                        ),
                    )
                ]
                data["source_coverage"] = [dict(source_id=src["id"], rule_ids=[cid])]
                data["physical_evidence"] = (
                    [
                        dict(
                            candidate_id=cid,
                            formula="实付-退款",
                            formula_span=None,
                            source_tables=[],
                            grain_columns=[],
                            dimensions=[],
                            filters=[],
                        )
                    ]
                    if self.extract_calls == 1
                    else []
                )
            return data

    gw = MalformedFirstThenCleanBusinessGateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gw)
    assert gw.extract_calls == 2
    assert done.phase == "merged", done.blocker


def test_same_run_cached_extract_fabricated_quote_fails_closed(kb):
    from test_synthesis_control import command, post

    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    engine, settings, run = setup(kb, 2, dual=False)
    job = dispatch(kb[0], run, "start")

    class PauseAfterExtractGateway(Gateway):
        def __init__(self):
            super().__init__()
            self.paused = False

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            result = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in body["messages"][0]["content"] and not self.paused:
                self.paused = True
                resp = post(kb[0], run, "pause", command(job.payload["version"], "pause-extract"))
                assert resp.json()["data"]["phase"] == "pausing"
            return result

    with pytest.raises(synthesis_worker.Paused):
        semantic_pipeline.analyze(
            engine, settings, run.run_id, client=PauseAfterExtractGateway(), job=job
        )

    with Session(engine) as db, db.begin():
        rec = db.scalar(select(records.BatchRecord).filter_by(run_id=run.run_id, stage="extract"))
        assert rec is not None and rec.state == "verified"
        tampered = json.loads(json.dumps(rec.result))
        tampered["core_definitions"][0]["quote"] = "完全捏造不存在的原文引用"
        rec.result = tampered
        rec.checksum = records.digest(tampered)
        ver = db.get(Run, run.run_id).version

    res = control(
        engine,
        settings,
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="resume",
        body=SynthesisCommand(expected_version=ver, idempotency_key="resume-same-run-fab"),
    )
    gw = Gateway()
    with pytest.raises(AppError) as err:
        semantic_pipeline.analyze(
            engine, settings, run.run_id, client=gw, job=claim_job(engine, res.job_id)
        )
    assert err.value.code == "SYNTHESIS_UNRESOLVED"
    assert not gw.calls


def test_business_target_assignment_to_physical_aggregate_succeeds_without_false_leak(kb):
    engine, settings, run = setup(
        kb,
        1,
        dual=False,
        tails=["有效订单=SUM(secretAmt)，非测试单"],
    )

    class TargetAssignmentGateway(Gateway):
        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in system["content"]:
                src = payload["sources"][0]
                cid = "f_assign_0"
                data["core_definitions"] = []
                data["formulas_and_grains"] = [
                    dict(
                        id=cid,
                        source_id=src["id"],
                        quote=source_text(src),
                        mention_ids=[m["mention_id"] for m in src["mentions"]],
                        rule=dict(
                            target=payload["target"],
                            business_domain="交易",
                            object="订单",
                            applicable_scope="全量",
                            effective_from=None,
                            effective_to=None,
                            statement_type="formula",
                            assertion="有效订单=SUM(secretAmt)",
                            formula="有效订单=SUM(secretAmt)",
                            unit="元",
                            precision="两位小数",
                            grain="订单",
                            conditions=[],
                            exceptions=["非测试单"],
                        ),
                    )
                ]
                data["source_coverage"] = [dict(source_id=src["id"], rule_ids=[cid])]
                data["physical_evidence"] = [
                    dict(
                        candidate_id=cid,
                        formula="SUM(secretAmt)",
                        formula_span="SUM(secretAmt)",
                        source_tables=[],
                        grain_columns=[],
                        dimensions=[],
                        filters=[],
                    )
                ]
            return data

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=TargetAssignmentGateway())
    assert done.phase == "merged", done.blocker


@pytest.mark.parametrize("shape", ["formula", "qualified_dim", "backtick_dim"])
def test_partial_formula_blocks_retry_and_redacts_inherited_http_conflict(kb, shape):
    from test_synthesis_control import command, post
    from test_synthesis_router import ROOT

    engine, settings, run = setup(kb, 2, False, tails=["SUM(秘密表.秘密金额)"] * 2)

    class Mixed(Gateway):
        attempts = 0

        def respond(self, **kwargs):
            answer = super().respond(**kwargs)
            if "core_definitions" in answer:
                self.attempts += 1
                first = answer["core_definitions"][0]
                if self.attempts == 1:
                    if shape == "formula":
                        entry = dict(
                            candidate_id=first["id"],
                            formula="SUM(秘密表.秘密金额) + SUM(fake_col)",
                            formula_span=None,
                        )
                    else:
                        entry = dict(
                            candidate_id=first["id"],
                            formula=None,
                            formula_span=None,
                            dimensions=[
                                "伪表.秘密金额" if shape == "qualified_dim" else "`秘密金额`"
                            ],
                        )
                    answer["physical_evidence"] = [entry]
                else:
                    first["rule"]["assertion"] = "按秘密金额核算"
            return answer

    parent = semantic_pipeline.analyze(engine, settings, run.run_id, client=Mixed())
    assert parent.phase == "blocked"
    with Session(engine) as db:
        root = db.scalars(select(records.BatchRecord).filter_by(stage="extract", ordinal=1)).one()
        attempts = root.attempts
        expected_ids = {"秘密表", "秘密金额"} if shape == "formula" else {"秘密金额"}
        assert expected_ids <= set(attempts[0]["restricted_identifiers"])
        assert root.state == "verified"
        leaking = db.get(Evidence, (run.run_id, root.inputs[0]))
        assert leaking.status == "PENDING" and "PHYSICAL_LEAK" in leaking.reason
        assert db.get(Evidence, (run.run_id, root.inputs[1])).status == "MERGED"
    response = post(kb[0], parent, "reanalyze", command(parent.version, "inherited-conflict"))
    assert response.status_code == 200, response.text
    child = response.json()["data"]

    class Conflict(Gateway):
        def respond(self, **kwargs):
            answer = super().respond(**kwargs)
            if "core_definitions" in answer:
                for c in answer["core_definitions"]:
                    c["rule"].update(
                        statement_type="formula",
                        formula="实付" if c["source_id"] == root.inputs[1] else "实付 - 退款",
                        assertion="按秘密金额核算",
                    )
                answer["formulas_and_grains"] = answer.pop("core_definitions")
                answer["core_definitions"] = []
            return answer

    gateway = Conflict("CONTRADICTORY")
    done = semantic_pipeline.analyze(
        engine,
        settings,
        child["synthesis_run_id"],
        client=gateway,
        job=claim_job(engine, child["job_id"]),
    )
    assert any(name == "Stage2ExtractWireV3" for _, name, _ in gateway.calls)
    assert done.phase == "blocked"
    result = kb[0].get(f"{ROOT}{done.run_id}/evidence")
    assert result.status_code == 200
    quotes = [
        link["conflict_quote"] for item in result.json()["data"]["items"] for link in item["rules"]
    ]
    assert len(quotes) == 2 and all(q and "秘密金额" not in q for q in quotes)


def test_conflict_quote_http_endpoint_redacts_rejected_attempt_restrictions(kb):
    from test_synthesis_router import ROOT

    tail = "按口径汇总，过滤 秘密标志，非测试单"
    engine, settings, run = setup(kb, 2, dual=False, tails=[tail, tail])

    class RejectedThenConflictGateway(Gateway):
        def __init__(self):
            super().__init__(relation="CONTRADICTORY")
            self.extract_calls = 0

        def respond(self, *, request, model, **kwargs):
            body = json.loads(request)
            system, user = body["messages"]
            payload = json.loads(user["content"])
            data = super().respond(request=request, model=model, **kwargs)
            if "Stage2ExtractWireV3" in system["content"]:
                self.extract_calls += 1
                if self.extract_calls == 1:
                    src = payload["sources"][0]
                    cid = "f_bad_0"
                    data["core_definitions"] = []
                    data["formulas_and_grains"] = [
                        dict(
                            id=cid,
                            source_id=src["id"],
                            quote=source_text(src),
                            mention_ids=[m["mention_id"] for m in src["mentions"]],
                            rule=None,
                        )
                    ]
                    data["source_coverage"] = [dict(source_id=src["id"], rule_ids=[cid])]
                    data["physical_evidence"] = [
                        dict(
                            candidate_id=cid,
                            formula="1",
                            formula_span=None,
                            source_tables=[],
                            grain_columns=[],
                            dimensions=[],
                            filters=[
                                dict(kind="REQUIRED", expression="秘密标志", source_span=None)
                            ],
                        )
                    ]
                    return data
                data["core_definitions"] = []
                data["formulas_and_grains"] = []
                data["source_coverage"] = []
                data["physical_evidence"] = []
                for idx, src in enumerate(payload["sources"]):
                    cid = f"f_c_{idx}"
                    assertion = "按 秘密标志 汇总口径一" if idx == 0 else "按 秘密标志 汇总口径二"
                    formula_val = "实付" if idx == 0 else "实付 - 退款"
                    data["formulas_and_grains"].append(
                        dict(
                            id=cid,
                            source_id=src["id"],
                            quote=source_text(src),
                            mention_ids=[m["mention_id"] for m in src["mentions"]],
                            rule=dict(
                                target=payload["target"],
                                business_domain="交易",
                                object="订单",
                                applicable_scope="全量",
                                effective_from=None,
                                effective_to=None,
                                statement_type="formula",
                                assertion=assertion,
                                formula=formula_val,
                                unit="元",
                                precision="两位小数",
                                grain="订单",
                                conditions=[],
                                exceptions=["非测试单"],
                            ),
                        )
                    )
                    data["source_coverage"].append(dict(source_id=src["id"], rule_ids=[cid]))
            return data

    job = dispatch(kb[0], run, "conflict-rejected-restriction")
    blocked = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=RejectedThenConflictGateway(), job=job
    )
    assert blocked.phase == "blocked"
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert [r.status for r in rows] == ["CONFLICTED", "CONFLICTED"]

    resp = kb[0].get(f"{ROOT}{run.run_id}/evidence")
    assert resp.status_code == 200
    items = resp.json()["data"]["items"]
    assert len(items) == 2
    for item in items:
        assert item["rules"]
        for link in item["rules"]:
            assert link["conflict_quote"]
            assert "秘密标志" not in link["conflict_quote"]
