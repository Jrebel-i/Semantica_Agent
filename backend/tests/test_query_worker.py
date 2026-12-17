"""Worker recovery and lease guards are tested without a real DTB endpoint."""

import secrets

import pytest
from sqlalchemy import create_engine, select
from test_chat_sessions import data
from test_query_execution import _confirm
from test_query_execution import card as card
from test_query_sample import KEY
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job, run_claimed_job
from semantica_agent.modules.query import worker
from semantica_agent.modules.query.execution import Execution
from semantica_agent.modules.warehouse.gateway import (
    DtbGatewayError,
    PollQueryResult,
    SubmitQueryResult,
)


@pytest.fixture
def restart(tmp_path):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.iam.models import AuthAuditLog
    from semantica_agent.modules.iam.usecases import _utc_now

    engine = create_engine(f"sqlite:///{tmp_path}/restart.db")
    for model in (BackgroundJob, Execution, AuthAuditLog):
        model.__table__.create(engine)
    with Session(engine) as db, db.begin():
        db.add(
            BackgroundJob(
                job_id="job",
                project_id="project",
                user_id="owner",
                kind="query.execute",
                dedupe_key="version",
                input_version="version",
                payload_json='{"query_exec_id":"id"}',
                state="queued",
                created_at=_utc_now(),
                updated_at=_utc_now(),
            )
        )
        db.add(
            Execution(
                query_exec_id="id",
                slot="slot",
                job_id="job",
                version="version",
                user_id="owner",
                project_id="project",
                status="submitting",
                validation={},
                credential_digest="digest",
                created_at=_utc_now(),
                updated_at=_utc_now(),
            )
        )
    return engine


def test_expired_lease_cannot_touch_authorization_or_query(restart):
    from sqlalchemy.orm import Session

    job = claim_job(restart, "job", lease_seconds=-1)
    outcome = worker.execute(restart, None, job)
    assert outcome.error_code == "QUERY_LEASE_LOST"
    with Session(restart) as db:
        assert db.get(Execution, "id").status == "submitting"


def test_crash_after_committing_submit_intent_cannot_submit_again(restart):
    from sqlalchemy.orm import Session

    from semantica_agent.modules.iam.models import AuthAuditLog

    engine = restart
    outcome = worker.execute(engine, None, claim_job(engine, "job"))
    assert outcome.status == "unknown_external" and not outcome.retryable
    with Session(engine) as db:
        assert db.get(Execution, "id").status == "unknown"
        assert db.query(AuthAuditLog).one().outcome == "unknown"


@pytest.fixture
def confirmed(card, monkeypatch):
    client, _, _, factory = card
    state = client.app.state
    gateway = state.dtb_gateway_client
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    _confirm(card)
    with factory() as db:
        job_id = db.scalars(select(Execution)).one().job_id

    def run():
        return run_claimed_job(state.engine, job_id, settings=state.settings)

    return client, gateway, factory, run


@pytest.mark.parametrize("change", ["disable", "permission", "release"])
def test_revocation_between_durable_intent_and_dispatch(confirmed, monkeypatch, change):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from semantica_agent.modules.builds.models import CurrentRelease
    from semantica_agent.modules.iam.models import IamUser

    _, gateway, factory, run = confirmed
    prepared, resume = Event(), Event()
    calls = []
    gateway.submit_personal_query = lambda **kw: calls.append("submit")

    def prepare_client(client, seconds):
        prepared.set()
        assert resume.wait(15)
        return client

    monkeypatch.setattr(worker, "_bounded", prepare_client)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(run)
        try:
            assert prepared.wait(15)
            with factory.begin() as db:
                row = db.scalars(select(Execution)).one()
                assert row.status == "submitting"
                if change == "permission":
                    db.get(IamUser, row.user_id).status = "disabled"
                elif change == "release":
                    db.delete(db.get(CurrentRelease, row.project_id))
                else:
                    disable_metric(db, row)
        finally:
            resume.set()
        assert future.result(timeout=15) == "failed"
    assert calls == []
    with factory() as db:
        assert db.scalars(select(Execution)).one().status == "failed"


def disable_metric(db, row):
    from semantica_agent.modules.builds.models import Build, RuntimeDisable

    job = db.scalar(select(Build.job_id).where(Build.release_id == row.release_id))
    db.add(
        RuntimeDisable(
            project_id=row.project_id,
            ref=row.validation["target_refs"][0],
            reasons='["退款规则冲突"]',
            source_job_id=job,
        )
    )


@pytest.mark.parametrize("stage", ["submit", "poll"])
def test_inflight_disable_blocks_result(confirmed, stage, monkeypatch):
    import sqlite3

    from semantica_agent.modules.warehouse.gateway import HttpDtbGatewayClient

    client, _, factory, run = confirmed
    gateway = HttpDtbGatewayClient(client.app.state.settings)
    monkeypatch.setattr(worker, "HttpDtbGatewayClient", lambda settings: gateway)
    dispatch = gateway.submit_personal_query

    def entered(**kwargs):
        # A second writer cannot commit between the last check and gateway entry.
        with sqlite3.connect(client.app.state.engine.url.database, timeout=0) as writer:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                writer.execute("BEGIN IMMEDIATE")
        return dispatch(**kwargs)

    calls = []

    def withdraw():
        with factory.begin() as db:
            disable_metric(db, db.scalars(select(Execution)).one())

    def submit(*args):
        # The actual transport has released the lock before reaching network I/O.
        calls.append("submit")
        if stage == "submit":
            withdraw()
        return SubmitQueryResult(query_key="saved")

    def poll(**kwargs):
        calls.append("poll")
        if stage == "poll":
            withdraw()
        return PollQueryResult(completed=True, progress=1, total_count=0, columns=["amount"])

    gateway.submit_personal_query = entered
    monkeypatch.setattr(gateway, "_submit", submit)
    gateway.poll_query_result = poll
    assert run() == "failed"
    assert calls == (["submit"] if stage == "submit" else ["submit", "poll"])
    with factory() as db:
        row = db.scalars(select(Execution)).one()
        assert row.status == "failed" and not row.result_manifest


def test_lease_budget_is_checked_before_marking_submitting(confirmed, monkeypatch):
    from datetime import timedelta

    _, gateway, factory, run = confirmed
    calls = []
    gateway.submit_personal_query = lambda **kwargs: calls.append("submit")
    audit = worker.audit

    def record(db, row, stage, outcome):
        if stage == "submit":
            calls.append("intent")
        audit(db, row, stage, outcome)

    recheck = worker.plans.recheck

    def delayed(state, plan):
        result = recheck(state, plan)
        with factory() as db:
            row = db.scalars(select(Execution)).one()
            end = worker._as_utc(db.get(BackgroundJob, row.job_id).lease_until)
        monkeypatch.setattr(worker, "_utc_now", lambda: end - timedelta(seconds=4))
        return result

    monkeypatch.setattr(worker, "audit", record)
    monkeypatch.setattr(worker.plans, "recheck", delayed)
    assert run() == "failed" and not calls
    with factory() as db:
        assert db.scalars(select(Execution)).one().error_code == "QUERY_LEASE_END"


def test_short_lease_before_dispatch_is_not_unknown(confirmed, monkeypatch):
    _, gateway, factory, run = confirmed
    calls = []
    gateway.submit_personal_query = lambda **kw: calls.append("submit")
    original = worker._remaining

    def ending(state, job):
        with factory() as db:
            if db.scalars(select(Execution)).one().status == "submitting":
                raise DtbGatewayError(
                    category="poll_transient", code="QUERY_LEASE_END", message="Lease ending"
                )
        return original(state, job)

    monkeypatch.setattr(worker, "_remaining", ending)
    assert run() == "failed" and calls == []
    with factory() as db:
        row = db.scalars(select(Execution)).one()
        assert row.status == "failed" and row.error_code == "QUERY_LEASE_END"


def test_only_polling_retries_after_a_transient_disconnect(confirmed):
    _, gateway, factory, run = confirmed
    calls = []

    def submit(**kwargs):
        assert kwargs["default_limit"] == 0
        calls.append("submit")
        return SubmitQueryResult(query_key="saved")

    def poll(**kwargs):
        assert kwargs["query_key"] == "saved"
        with factory() as db:
            row = db.scalars(select(Execution)).one()
            assert (row.status, row.query_key) == ("polling", "saved")
        calls.append("poll")
        if calls.count("poll") == 1:
            raise DtbGatewayError(
                category="poll_transient", code="DTB_GATEWAY_UNREACHABLE", message="hidden"
            )
        return PollQueryResult(completed=True, progress=1, total_count=0, columns=["amount"])

    gateway.submit_personal_query = submit
    gateway.poll_query_result = poll
    assert run() == "failed"
    with factory() as db:
        assert db.scalars(select(Execution)).one().status == "polling"
        assert (
            db.scalar(select(BackgroundJob).where(BackgroundJob.kind == "query.execute")).state
            == "pending_dispatch"
        )
    assert run() == "succeeded"
    assert calls == ["submit", "poll", "poll"]
    with factory() as db:
        assert db.scalars(select(Execution)).one().row_count == 0


def test_missing_acknowledgement_is_never_resubmitted_or_echoed(confirmed):
    _, gateway, factory, run = confirmed
    calls = []

    def timeout(**kwargs):
        calls.append(1)
        raise TimeoutError("private-message")

    gateway.submit_personal_query = timeout
    assert run() == "needs_reconcile"
    assert run() == "not_claimed"
    with factory() as db:
        row = db.scalars(select(Execution)).one()
        assert row.status == "unknown" and not row.query_key
        assert "private-message" not in db.get(BackgroundJob, row.job_id).error_message
    assert calls == [1]


def test_rotation_during_poll_stops_the_next_request(confirmed):
    client, gateway, factory, run = confirmed
    gateway.submit_personal_query = lambda **kw: SubmitQueryResult(query_key="saved")
    calls = []

    def poll(**kwargs):
        assert not calls, "rotated credential must prevent a second request"
        calls.append("poll")
        data(client.put(KEY, json=dict(dev_key=secrets.token_urlsafe(24))))
        return PollQueryResult(completed=False, progress=0.1)

    gateway.poll_query_result = poll
    assert run() == "failed"
    assert calls == ["poll"]
    with factory() as db:
        assert db.scalars(select(Execution)).one().status == "failed"


def test_deadline_applies_across_restarts_before_any_new_outbound_call(confirmed):
    from datetime import timedelta

    _, gateway, factory, run = confirmed
    with factory.begin() as db:
        row = db.scalars(select(Execution)).one()
        row.created_at -= timedelta(days=1)
        row.status = "polling"
        row.query_key = "saved"
    calls = []

    def poll(**kwargs):
        calls.append("poll")
        return PollQueryResult(completed=True, progress=1)

    gateway.poll_query_result = poll
    assert run() == "failed"
    assert not calls
    with factory() as db:
        assert db.scalars(select(Execution)).one().error_code == "DTB_QUERY_TIMEOUT"


def test_malformed_submit_response_blocks_replay(confirmed):
    _, gateway, factory, run = confirmed
    gateway.submit_personal_query = lambda **kw: None
    assert run() == "needs_reconcile"
    assert run() == "not_claimed"
    with factory() as db:
        assert db.scalars(select(Execution)).one().status == "unknown"


def test_idle_poll_is_bounded_by_the_wall_budget(confirmed, monkeypatch):
    from types import SimpleNamespace

    client, gateway, factory, run = confirmed
    calls = []
    elapsed = 0.0

    def sleep(seconds):
        nonlocal elapsed
        elapsed += seconds

    def poll(**kwargs):
        calls.append(1)
        assert len(calls) < 5
        return PollQueryResult(completed=False, progress=0)

    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=sleep))
    client.app.state.settings.dtb_pull_deadline_seconds = 10
    client.app.state.settings.dtb_pull_poll_interval_seconds = 6
    gateway.submit_personal_query = lambda **kw: SubmitQueryResult(query_key="saved")
    gateway.poll_query_result = poll
    assert run() == "failed"
    assert calls and elapsed <= 10
    with factory() as db:
        assert db.scalars(select(Execution)).one().error_code == "DTB_QUERY_TIMEOUT"
