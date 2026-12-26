"""Run recovery and fencing through the S01 dispatch paths and a private database."""

from dataclasses import replace
from datetime import timedelta

import pytest
from test_document_snapshots import kb as kb
from test_postgres_projects import pg as pg
from test_postgres_projects import pytestmark as needs_pg
from test_semantic_pipeline import Local, prepare

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.builds import dispatch
from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import semantic_pipeline
from semantica_agent.modules.distillation import synthesis_worker as worker
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.jobs import usecases as jobs
from semantica_agent.modules.jobs.models import BackgroundJob


@pytest.fixture
def queue(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        yield engine, settings, create_session_factory(engine)
    finally:
        engine.dispose()


def enqueue(queue, *, max_attempts=3, task_id="task", **changes):
    _, _, factory = queue
    with factory.begin() as db:
        run = ledger.create(
            db,
            user_id="founder",
            task_id=task_id,
            target="有效订单",
            source="migration",
            frozen={"project_id": "p"},
        )
        run.phase = "queued"
        args = (
            dict(
                project_id="p",
                kind="synthesis",
                dedupe_key=f"{run.run_id}:1",
                input_version="1",
                max_attempts=max_attempts,
                payload=dict(run_id=run.run_id, version=1),
            )
            | changes
        )
        job = jobs.submit_job_in_session(db, jobs.SubmitJobInput(**args), user_id="operator")
        return run.run_id, job.job_id


def test_dispatch_only_bound_work_and_complete_once_with_current_operator(queue, monkeypatch):
    engine, settings, factory = queue
    rid, jid = enqueue(queue)
    for mismatch in (
        dict(project_id="other"),
        dict(input_version="2"),
        dict(dedupe_key="unrelated"),
        dict(payload=dict(run_id=rid, version=True)),
    ):
        enqueue(queue, **mismatch)
    sent = []
    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", lambda _, key: sent.append(key))
    dispatch.dispatch(engine, settings)
    assert sent == [jid]

    def analyze(engine, settings, run_id, *, job):
        assert run_id == rid and job.attempt == 1 and job.user_id == "operator"
        with factory.begin() as db:
            run = db.get(ledger.Run, rid)
            worker.guard(db, job, run)
            assert run.phase == "queued" and run.user_id == "founder"
            run.phase = "merged"
            run.version += 1
            worker.finish(db, job, run)
        return run

    monkeypatch.setattr(semantic_pipeline, "analyze", analyze)
    assert jobs.run_claimed_job(engine, jid, settings=settings) == "succeeded"
    assert jobs.run_claimed_job(engine, jid, settings=settings) == "not_claimed"
    with factory() as db:
        assert db.get(ledger.Run, rid).phase == "merged"
        job = db.get(BackgroundJob, jid)
        assert job.state == "succeeded" and job.attempt == 1
        assert "有效订单" not in job.result_json


def test_lost_lease_cancel_and_old_generation_cannot_publish(queue, monkeypatch):
    engine, settings, factory = queue
    rid, jid = enqueue(queue)
    old = jobs.claim_job(engine, jid, now=_utc_now() - timedelta(minutes=5))
    with factory.begin() as db:
        run = db.get(ledger.Run, rid)
        with pytest.raises(AppError, match="租约"):
            worker.guard(db, old, run)
    current = jobs.claim_job(engine, jid)
    assert current.attempt == 2
    with factory.begin() as db:
        run = db.get(ledger.Run, rid)
        for forged in (
            old,
            replace(current, user_id="founder"),
            replace(current, project_id="other"),
            replace(current, payload=dict(run_id=rid, version=2)),
            replace(current, lease_token="other"),
        ):
            with pytest.raises(AppError):
                worker.guard(db, forged, run)
        worker.guard(db, current, run)
    with factory.begin() as db:
        worker.cancel(db, db.get(ledger.Run, rid))
        db.get(ledger.Run, rid).phase = "cancelled"
        db.get(ledger.Run, rid).version += 1
    monkeypatch.setattr(semantic_pipeline, "analyze", lambda *a, **kw: pytest.fail("cancelled"))
    assert worker.execute(engine, settings, current).error_code == worker.LEASE_LOST
    with factory.begin() as db:
        with pytest.raises(AppError):
            worker.guard(db, current, run)
        row = db.get(BackgroundJob, jid)
        assert row.state == "failed" and row.error_code == "SYNTHESIS_CANCELLED"
        assert row.lease_token is row.lease_until is None
        assert db.get(ledger.Run, rid).phase == "cancelled"


@pytest.mark.parametrize(
    "error",
    [
        TimeoutError("private-model"),
        AppError(status_code=403, code="private-error", message="private-note"),
        RuntimeError("private-note"),
    ],
)
def test_live_errors_are_atomic_safe_and_resumable(queue, monkeypatch, error):
    engine, settings, factory = queue
    rid, jid = enqueue(queue)

    def fail(*a, **kw):
        raise error

    monkeypatch.setattr(semantic_pipeline, "analyze", fail)
    assert jobs.run_claimed_job(engine, jid, settings=settings) == "failed"
    assert jobs.run_claimed_job(engine, jid, settings=settings) == "not_claimed"
    with factory() as db:
        run = db.get(ledger.Run, rid)
        row = db.get(BackgroundJob, jid)
        assert run.phase == "blocked" and run.version == 2 and run.blocker
        assert row.state == "failed" and row.lease_token is row.lease_until is None
        assert row.error_code and "private" not in (
            row.error_code + row.error_message + run.blocker
        )


@pytest.mark.parametrize(
    "status,code,expected",
    [
        *(
            (422, code, code)
            for code in (
                "SEMANTIC_SCHEMA_VIOLATION",
                "SEMANTIC_INVALID_YAML",
                "SEMANTIC_INVALID_MARKDOWN",
                "SEMANTIC_INVALID_PATH",
                "SEMANTIC_INVALID_OPERATION",
                "SEMANTIC_DUPLICATE_KEY",
                "SEMANTIC_MULTI_DOC_NOT_ALLOWED",
                "TOPIC_REBIND_REQUIRED",
                "SYNTHESIS_UNRESOLVED",
            )
        ),
        (401, "private", "SYNTHESIS_UNAVAILABLE"),
        (403, "private", "SYNTHESIS_UNAVAILABLE"),
        (409, "A_EVIDENCE_STALE", "SYNTHESIS_UNAVAILABLE"),
        (409, "FROZEN_SOURCE_UNAVAILABLE", "SYNTHESIS_UNAVAILABLE"),
        (422, "SEMANTIC_private", "SYNTHESIS_VALIDATION_FAILED"),
        (500, "private", "SYNTHESIS_FAILED"),
    ],
)
def test_worker_validation_failure_is_safe_and_atomic(queue, monkeypatch, status, code, expected):
    engine, settings, factory = queue
    rid, jid = enqueue(queue)

    def fail(*args, job):
        with factory.begin() as db:
            run = db.get(ledger.Run, rid)
            worker.guard(db, job, run)
            run.proposal_id = "private-partial"
            db.flush()
            raise AppError(
                status_code=status,
                code=code,
                message="private-source",
                data={"issues": ["private-key"]},
            )

    monkeypatch.setattr(semantic_pipeline, "analyze", fail)
    assert jobs.run_claimed_job(engine, jid, settings=settings) == "failed"
    with factory() as db:
        run = db.get(ledger.Run, rid)
        row = db.get(BackgroundJob, jid)
        assert row.error_code == expected
        assert row.error_message == run.blocker and run.blocker
        assert row.state == "failed" and row.lease_token is row.lease_until is None
        assert run.phase == "blocked" and run.version == 2 and not run.proposal_id
        assert "private" not in repr((vars(row), vars(run)))


def test_lease_exhaustion_unblocks_run_and_preserves_checkpoint(queue):
    engine, settings, factory = queue
    rid, jid = enqueue(queue, max_attempts=1)
    jobs.claim_job(engine, jid, now=_utc_now() - timedelta(minutes=5))
    with factory.begin() as db:
        db.get(ledger.Run, rid).usage = {"calls": 4}
    report = jobs.scan_and_recover_jobs(engine, lambda _: pytest.fail("expired"), settings=settings)
    assert report.marked_failed == 1
    with factory() as db:
        run = db.get(ledger.Run, rid)
        assert run.phase == "blocked" and run.version == 2 and run.blocker
        assert run.usage == {"calls": 4}
        assert db.get(BackgroundJob, jid).error_code == "MAX_ATTEMPTS_EXCEEDED"


@pytest.mark.parametrize("mode", ["normal", "cancel", "uncertain"])
def test_worker_checks_live_run_between_gateway_calls(kb, monkeypatch, mode):
    from semantica_agent.modules.distillation import investigation
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control

    engine, settings, run = prepare(kb)
    factory = create_session_factory(engine)

    def command(action, version):
        return control(
            engine,
            settings,
            project_id=run.project_id,
            run_id=run.run_id,
            user_id=run.user_id,
            action=action,
            body=SynthesisCommand(expected_version=version, idempotency_key=action),
        )

    queued = command("resume", run.version)

    class Crash(BaseException):
        pass

    class Gateway(Local):
        def complete(self, **kw):
            result = super().complete(**kw)
            if len(self.requests) == 1:
                if mode == "cancel":
                    command("cancel", queued.version)
                elif mode == "uncertain":
                    raise Crash
            return result

    client = Gateway()
    monkeypatch.setattr(investigation, "HttpInvestigator", lambda _, *, wire_limit: client)

    def deliver():
        return jobs.run_claimed_job(engine, queued.job_id, settings=settings)

    if mode == "uncertain":
        with pytest.raises(Crash):
            deliver()
        with factory.begin() as db:
            db.get(BackgroundJob, queued.job_id).lease_until = _utc_now() - timedelta(seconds=1)
    outcome = deliver()
    assert deliver() == "not_claimed"
    with factory() as db:
        live = db.get(ledger.Run, run.run_id)
        row = db.get(BackgroundJob, queued.job_id)
        if mode == "normal":
            assert outcome == "succeeded" and live.phase == "merged"
            assert len(client.requests) == 2
        elif mode == "cancel":
            assert outcome == "stale_lease_rejected" and live.phase == "cancelled"
            assert row.error_code == "SYNTHESIS_CANCELLED"
            assert len(client.requests) == 1
        else:
            assert live.phase == "blocked" and row.attempt == 2
            assert row.error_code == "SYNTHESIS_USAGE_UNCERTAIN"
            assert "计费" in live.blocker and len(client.requests) == 1


@needs_pg
def test_postgres_progress_checks_exact_job_and_split_despite_json_escapes(pg):
    from semantica_agent.modules.distillation.synthesis_records import (
        BatchRecord,
        has_durable_job_progress,
    )

    with create_session_factory(pg[1])() as db:
        run = ledger.create(
            db,
            user_id="u",
            task_id="t",
            target="订单",
            source="migration",
            frozen={"project_id": "p"},
        )
        cases = [
            ("verified", [dict(job="done")]),
            ("verified", [dict(job="汉字", restricted_identifiers=["a\x00b"])]),
            ("verified", [dict(job="long-id", note="prefix")]),
            ("rejected", [dict(job="split", outcome="split"), dict(job="unrelated")]),
            ("retry", [dict(job="retry", outcome="retry_validation")]),
            ("sent", []),
        ]
        for i, (state, attempts) in enumerate(cases):
            db.add(
                BatchRecord(
                    run_id=run.run_id,
                    stage="extract",
                    digest=str(i),
                    ordinal=i,
                    state=state,
                    inputs=[],
                    attempts=attempts,
                )
            )
        db.flush()
        for job in (
            "done",
            "汉字",
            "long-id",
            "id",
            "prefix",
            "split",
            "unrelated",
            "retry",
            "absent",
        ):
            expected = any(
                attempt["job"] == job and (state == "verified" or attempt.get("outcome") == "split")
                for state, attempts in cases
                for attempt in attempts
            )
            assert has_durable_job_progress(db, run.run_id, job) == expected


@needs_pg
def test_postgres_expired_transaction_rolls_back_and_scanner_recovers(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    factory = create_session_factory(engine)
    settings = pg[0].app.state.settings
    try:
        rid, jid = enqueue((engine, settings, factory))
        now = _utc_now()
        first = jobs.claim_job(engine, jid, lease_seconds=1, now=now)
        clock = now
        monkeypatch.setattr(worker, "_utc_now", lambda: clock)
        for offset in (timedelta(), timedelta(microseconds=1), timedelta(minutes=1)):
            clock = now
            with pytest.raises(AppError) as caught, factory.begin() as db:
                run = db.get(ledger.Run, rid, with_for_update=True)
                worker.guard(db, first, run)
                deadline = db.get(BackgroundJob, jid).lease_until
                run.phase = "merged"
                run.version += 1
                clock = deadline + offset
                worker.finish(db, first, run)
            assert clock > now and caught.value.code == worker.LEASE_LOST
            with factory() as db:
                run = db.get(ledger.Run, rid)
                assert (run.phase, run.version) == ("queued", 1)
                assert db.get(BackgroundJob, jid).state == "running"
        clock = now + timedelta(minutes=3)
        sent = []
        summary = jobs.scan_and_recover_jobs(engine, sent.append, settings=settings, now=clock)
        assert summary.requeued_expired == 1 and sent == [jid]
        next_job = jobs.claim_job(engine, jid, now=clock)
        with factory.begin() as db:
            run = db.get(ledger.Run, rid)
            assert (run.phase, run.version) == ("queued", 1)
            with pytest.raises(AppError):
                worker.guard(db, first, run)
            worker.guard(db, next_job, run)
            clock = db.get(BackgroundJob, jid).lease_until - timedelta(microseconds=1)
            run.phase = "blocked"
            run.version += 1
            worker.finish(db, next_job, run)
        with factory() as db:
            assert db.get(BackgroundJob, jid).state == "succeeded"
            assert db.get(ledger.Run, rid).phase == "blocked"
    finally:
        engine.dispose()


@pytest.mark.parametrize("pause_after", (1, 2))
def test_waiting_for_pause_saves_verified_batch_then_resumes_without_rebilling(
    kb, monkeypatch, pause_after
):
    # #83 d2f78dc. Pause during either generation or verification, before any proposal.
    from sqlalchemy import select

    from semantica_agent.modules.distillation import investigation
    from semantica_agent.modules.distillation.synthesis_control import SynthesisCommand, control
    from semantica_agent.modules.distillation.synthesis_records import BatchRecord

    engine, settings, run = prepare(kb, 2)
    limits = settings.platform_model_budgets
    limits["qwen-max"] = limits["qwen-max"].model_copy(update={"output": 1350})
    factory = create_session_factory(engine)

    def command(action, version, key):
        return control(
            engine,
            settings,
            project_id=run.project_id,
            run_id=run.run_id,
            user_id=run.user_id,
            action=action,
            body=SynthesisCommand(expected_version=version, idempotency_key=key),
        )

    queued = command("resume", run.version, "start")
    receipts = []
    details = []

    class Gateway(Local):
        def complete(self, **kw):
            result = super().complete(**kw)
            if len(self.requests) == pause_after:
                receipts.append(command("pause", queued.version, "pause"))
                receipts.append(command("pause", queued.version, "pause"))
                from test_synthesis_router import ROOT

                detail = kb[0].get(ROOT + run.run_id).json()["data"]
                details.append((detail["phase"], detail["available_actions"]))
                with pytest.raises(AppError):
                    command("pause", queued.version, "new-key")
            return result

    client = Gateway()
    monkeypatch.setattr(investigation, "HttpInvestigator", lambda _, *, wire_limit: client)
    outcome = jobs.run_claimed_job(engine, queued.job_id, settings=settings)
    assert details == [("pausing", ["cancel"])]
    assert receipts[0] == receipts[1] and receipts[0].phase == "pausing"
    assert outcome == "succeeded" and len(client.requests) == 2
    with factory() as db:
        paused = db.get(ledger.Run, run.run_id)
        assert paused.phase == "paused" and paused.version == queued.version + 1
        assert paused.proposal_id is None
        assert db.get(BackgroundJob, queued.job_id).state == "succeeded"
        assert (
            db.scalars(select(BatchRecord).filter_by(run_id=run.run_id)).one().state == "verified"
        )
    resumed = command("resume", paused.version, "again")
    assert jobs.run_claimed_job(engine, resumed.job_id, settings=settings) == "succeeded"
    assert len(client.requests) == 4 and client.requests[0][1] != client.requests[2][1]
    with factory() as db:
        assert db.get(ledger.Run, run.run_id).phase == "merged"


@pytest.mark.parametrize("verified", range(4))
def test_resume_preflights_only_first_pending_source(kb, monkeypatch, verified):
    # #83 d2f78dc. A newly discovered run can resume without an existing proposal.
    from sqlalchemy import select

    from semantica_agent.modules.distillation import evidence_sources
    from semantica_agent.modules.distillation import synthesis_control as control

    engine, settings, run = prepare(kb, 3)
    assert run.proposal_id is None
    factory = create_session_factory(engine)
    with factory.begin() as db:
        evidence = list(
            db.scalars(
                select(ledger.Evidence)
                .filter_by(run_id=run.run_id)
                .order_by(ledger.Evidence.fingerprint)
            )
        )
        for row in evidence[:verified]:
            row.status = "VERIFIED"
        expected = [row.mentions[0]["mention_id"] for row in evidence[verified : verified + 1]]
    seen = []
    read = evidence_sources.iter_sources

    def trace(*a, **kw):
        for mention, anchor, text in read(*a, **kw):
            seen.append(mention["mention_id"])
            yield (mention, anchor, text)

    monkeypatch.setattr(evidence_sources, "iter_sources", trace)
    command = dict(
        project_id=run.project_id,
        run_id=run.run_id,
        user_id=run.user_id,
        action="resume",
        body=control.SynthesisCommand(expected_version=run.version, idempotency_key="key"),
    )
    result = control.control(engine, settings, **command)
    assert seen == expected
    assert control.control(engine, settings, **command) == result
    assert seen == expected
