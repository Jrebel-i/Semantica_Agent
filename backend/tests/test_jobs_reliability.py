"""Delivery and recovery contracts for persisted jobs."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Event

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import event, update
from test_builds import FULL
from test_builds import URL as BUILDS_URL
from test_builds import workspace as workspace
from test_projects import _setup_admin_and_member

from semantica_agent.app import create_app
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.jobs import router
from semantica_agent.modules.jobs.models import BackgroundJob as Job
from semantica_agent.modules.jobs.usecases import (
    SubmitJobInput,
    claim_job,
    dispatch_pending_job,
    get_job_detail,
    scan_and_recover_jobs,
    submit_job,
)

START = datetime(2026, 1, 1, tzinfo=UTC)
LATER = START + timedelta(days=7)
URL = "/api/v1/system/jobs"


@pytest.fixture
def db(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        yield engine, settings
    finally:
        engine.dispose()


def pending(engine, key, **kwargs):
    payload = SubmitJobInput(kind="system.noop", dedupe_key=key, **kwargs)
    return submit_job(engine, payload, now=START).job_id


def test_concurrent_dispatch_has_one_sender_and_one_winner(db):
    engine, _ = db
    jid = pending(engine, "race")
    entered, release = Event(), Event()
    sent = []

    def blocked(job_id):
        sent.append(job_id)
        entered.set()
        assert release.wait(10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(dispatch_pending_job, engine, jid, blocked)
        try:
            assert entered.wait(10)
            second = dispatch_pending_job(engine, jid, sent.append)
        finally:
            release.set()
        assert (first.result(), second, sent) == (True, False, [jid])


@pytest.mark.parametrize("claimed", [True, False])
def test_refusal_only_releases_own_dispatch(db, claimed):
    engine, _ = db
    jid = pending(engine, "refusal")

    def refuse(job_id):
        if claimed:
            assert claim_job(engine, job_id, now=START)
        return False

    assert not dispatch_pending_job(engine, jid, refuse, now=START)
    detail = get_job_detail(engine, jid)
    assert detail.state == ("running" if claimed else "pending_dispatch")
    assert dispatch_pending_job(engine, jid, lambda _: None) is not claimed


def test_queued_timeout_skips_fresh_and_merged_builds(db):
    engine, settings = db
    lost = pending(engine, "lost")
    fresh = pending(engine, "fresh")
    merged = pending(engine, "merged")
    for jid in (lost, fresh, merged):
        assert dispatch_pending_job(
            engine, jid, lambda _: None, now=LATER if jid == fresh else START
        )
    with engine.begin() as conn:
        conn.execute(
            update(Job)
            .filter_by(job_id=merged)
            .values(kind="s07_build", result_json='{"merged_into":"leader"}', attempt=3)
        )
    sent = []
    report = scan_and_recover_jobs(engine, sent.append, now=LATER, settings=settings)
    assert report.recovered_job_ids == sent == [lost]
    assert report.requeued_expired == 1
    assert get_job_detail(engine, merged).state == "queued"
    assert get_job_detail(engine, merged).result == {"merged_into": "leader"}
    assert not scan_and_recover_jobs(engine, pytest.fail, now=LATER).recovered_job_ids


def test_periodic_build_dispatch_recovers_lost_message_and_releases_lock(workspace, monkeypatch):
    from semantica_agent.modules.builds import dispatch

    client, engine, settings = workspace
    jid = client.post(BUILDS_URL, json=FULL).json()["data"]["job_id"]
    sent = []
    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", lambda _, job: sent.append(job))
    expired_at = datetime.now(UTC) - timedelta(days=7)
    assert dispatch_pending_job(engine, jid, lambda _: None, settings=settings, now=expired_at)
    assert client.post(BUILDS_URL, json=FULL).json()["code"] == "BUILD_QUEUE_LOCKED"
    assert dispatch.dispatch(engine, settings).recovered_job_ids == sent == [jid]
    with engine.begin() as conn:
        conn.execute(
            update(Job)
            .filter_by(job_id=jid)
            .values(attempt=Job.max_attempts, dispatched_at=expired_at)
        )
    assert dispatch.dispatch(engine, settings).marked_failed == 1
    assert client.post(BUILDS_URL, json=FULL).json()["data"]["job_id"] != jid
    assert sent == [jid]


def test_recovery_respects_one_limit_across_states(db):
    engine, _ = db
    ids = sorted(pending(engine, str(i)) for i in range(5))
    assert dispatch_pending_job(engine, ids[0], lambda _: None, now=START)
    assert claim_job(engine, ids[1], now=START, lease_seconds=1)
    sent = []
    for expected in (ids[:2], ids[2:4], ids[4:]):
        report = scan_and_recover_jobs(engine, sent.append, now=LATER, limit=2)
        assert report.recovered_job_ids == expected
    assert sent == ids


def test_recovery_rechecks_scanned_queue_before_reset(db):
    engine, _ = db
    # Gate is an earlier stale queued job so it executes first under expired/stale priority.
    gate = submit_job(
        engine,
        SubmitJobInput(kind="system.noop", dedupe_key="gate"),
        now=START - timedelta(seconds=1),
    ).job_id
    assert dispatch_pending_job(engine, gate, lambda _: None, now=START - timedelta(seconds=1))
    claimed, refreshed, replaced = [pending(engine, str(i)) for i in range(3)]
    for jid in (claimed, refreshed, replaced):
        assert dispatch_pending_job(engine, jid, lambda _: None, now=START)

    def deliver(jid):
        assert jid == gate
        assert claim_job(engine, claimed, now=LATER)
        with engine.begin() as conn:
            # Even a replacement timestamp that is itself expired fences this scan.
            conn.execute(
                update(Job)
                .filter_by(job_id=refreshed)
                .values(dispatched_at=START + timedelta(seconds=1))
            )
            conn.execute(update(Job).filter_by(job_id=replaced).values(attempt=1))

    assert scan_and_recover_jobs(engine, deliver, now=LATER).recovered_job_ids == [gate]
    assert get_job_detail(engine, claimed).state == "running"
    assert get_job_detail(engine, refreshed).state == "queued"
    assert get_job_detail(engine, replaced).attempt == 1


def test_late_refusal_cannot_roll_back_replacement_delivery(db):
    engine, _ = db
    jid = pending(engine, "late", idempotent=False)

    def delayed(job_id):
        report = scan_and_recover_jobs(
            engine, lambda _: None, now=START + timedelta(seconds=10), queued_timeout_seconds=10
        )
        assert report.recovered_job_ids == [job_id]
        raise ConnectionError("lost ack")

    with pytest.raises(ConnectionError):
        dispatch_pending_job(engine, jid, delayed, now=START)
    assert get_job_detail(engine, jid).state == "queued"
    assert get_job_detail(engine, jid).attempt == 0


def test_queued_terminal_rules(db):
    engine, _ = db
    failed = pending(engine, "failed")
    unknown = pending(engine, "unknown", idempotent=False)
    with engine.begin() as conn:
        conn.execute(update(Job).values(state="queued", attempt=3, dispatched_at=START))
    report = scan_and_recover_jobs(engine, pytest.fail, now=LATER)
    assert report.marked_failed == 1
    assert report.reconcile_job_ids == [unknown]
    assert get_job_detail(engine, failed).state == "failed"
    assert get_job_detail(engine, unknown).state == "needs_reconcile"
    assert pending(engine, "failed") != failed


def test_recovery_reads_pending_batch_without_per_job_selects(db):
    engine, _ = db
    ids = [pending(engine, f"batch-{i}") for i in range(50)]
    selects = []

    def record(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    event.listen(engine, "before_cursor_execute", record)
    try:
        report = scan_and_recover_jobs(engine, lambda _: None, now=START)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert report.dispatched_pending == len(ids)
    assert len(selects) <= 2
    assert report.recovered_job_ids == sorted(ids)


@pytest.mark.parametrize("mode", ["pending", "stale_queued", "expired_running"])
def test_fast_worker_claim_keeps_select_count_constant(db, mode):
    engine, _ = db
    ids = [pending(engine, f"fast-{mode}-{i}") for i in range(50)]
    if mode == "stale_queued":
        with engine.begin() as conn:
            conn.execute(
                update(Job)
                .where(Job.job_id.in_(ids))
                .values(state="queued", dispatched_at=START, updated_at=START)
            )
    elif mode == "expired_running":
        with engine.begin() as conn:
            conn.execute(
                update(Job)
                .where(Job.job_id.in_(ids))
                .values(state="running", attempt=1, lease_until=START, updated_at=START)
            )
    selects = []

    def record(conn, cursor, statement, params, context, many):
        if statement.lstrip().upper().startswith("SELECT"):
            selects.append(statement)

    def fast_worker_dispatch(jid):
        # Simulate a fast worker claiming the job via UPDATE before dispatch confirms.
        with engine.begin() as conn:
            conn.execute(
                update(Job)
                .filter_by(job_id=jid)
                .values(state="running", attempt=Job.attempt + 1, lease_token="fast_worker")
            )

    event.listen(engine, "before_cursor_execute", record)
    try:
        report = scan_and_recover_jobs(engine, fast_worker_dispatch, now=LATER)
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert len(report.recovered_job_ids) == 50
    assert len(selects) <= 4
    if mode == "pending":
        assert report.dispatched_pending == 50
    else:
        assert report.requeued_expired == 50


def test_broker_outage_returns_created_job_and_preserves_partial_recovery(
    migrated_settings_factory, monkeypatch, caplog
):
    settings, _ = migrated_settings_factory()
    admin, _, _ = _setup_admin_and_member(settings)
    sent = []
    failures = set()

    def broker(cfg, jid):
        if not failures or jid in failures:
            raise ConnectionError("private broker address")
        sent.append(jid)

    monkeypatch.setattr(router, "dispatch_job_via_celery", broker)
    with TestClient(create_app(settings), headers=admin, raise_server_exceptions=False) as client:
        payload = dict(project_id="air-dw", kind="system.noop", dedupe_key="first")
        response = client.post(URL, json=dict(payload, dispatch_mode="broker"))
        assert response.status_code == 201
        job = response.json()["data"]
        assert job["state"] == "pending_dispatch"
        assert job["job_id"] in caplog.text
        assert "private broker address" not in caplog.text
        outage = client.post(URL + "/recover")
        assert outage.status_code == 503
        assert outage.json()["code"] == "BROKER_UNAVAILABLE"
        assert outage.json()["data"]["failed_dispatches"] == 1
        middle, last = [
            client.post(URL, json=dict(payload, dedupe_key=k)).json()["data"]["job_id"]
            for k in ("middle", "last")
        ]
        failures.add(middle)
        partial = client.post(URL + "/recover")
        assert partial.status_code == 200
        assert partial.json()["data"]["recovered_job_ids"] == sent == [job["job_id"], last]
        assert partial.json()["message"] == "Recovered jobs. Broker delivery failures: 1"
        assert client.get(f"{URL}/{middle}").json()["data"]["state"] == "pending_dispatch"
        # Two simultaneous failures alongside one success report exact failure count 2.
        extra1 = client.post(URL, json=dict(payload, dedupe_key="extra1")).json()["data"]["job_id"]
        extra2 = client.post(URL, json=dict(payload, dedupe_key="extra2")).json()["data"]["job_id"]
        failures.clear()
        failures.update({extra1, extra2})
        multi_fail = client.post(URL + "/recover")
        assert multi_fail.status_code == 200
        assert multi_fail.json()["data"]["recovered_job_ids"] == [middle]
        assert multi_fail.json()["message"] == "Recovered jobs. Broker delivery failures: 2"
        failures.clear()
        failures.add("none")
        recovered_rest = client.post(URL + "/recover")
        assert recovered_rest.status_code == 200
        assert set(recovered_rest.json()["data"]["recovered_job_ids"]) == {extra1, extra2}
        # Mixed broker failure + terminal exhausted recovery in one call keeps both summaries.
        with create_session_factory(client.app.state.engine).begin() as db:
            term = pending(client.app.state.engine, "mixed-term")
            db.execute(
                update(Job)
                .filter_by(job_id=term)
                .values(state="queued", attempt=3, dispatched_at=START)
            )
        fail_only = client.post(URL, json=dict(payload, dedupe_key="mixed-fail")).json()["data"][
            "job_id"
        ]
        failures.clear()
        failures.add(fail_only)
        mixed = client.post(URL + "/recover")
        assert mixed.status_code == 503
        assert mixed.json()["data"]["marked_failed"] == 1
        assert mixed.json()["data"]["failed_dispatches"] == 1


def test_unready_and_ready_pending_jobs_do_not_starve_later_recoverable_jobs(db):
    engine, settings = db
    # 105 earlier unready business pending_dispatch rows ahead of a strictly later target.
    for i in range(105):
        submit_job(
            engine,
            SubmitJobInput(kind="zone_a.migrate", dedupe_key=f"unready-{i}", payload={}),
            now=START,
        )
    later_ts = START + timedelta(seconds=10)
    target = submit_job(
        engine, SubmitJobInput(kind="system.noop", dedupe_key="starved-target"), now=later_ts
    ).job_id
    assert dispatch_pending_job(engine, target, lambda _: None, now=later_ts)
    # Add 10 earlier ready pending jobs and verify expired/stale still gets priority in limit=5.
    ready_ids = [pending(engine, f"ready-{i}") for i in range(10)]
    sent = []
    report = scan_and_recover_jobs(engine, sent.append, now=LATER, settings=settings, limit=5)
    assert target in report.recovered_job_ids
    assert report.requeued_expired == 1
    assert len(report.recovered_job_ids) == 5
    assert set(report.recovered_job_ids) - {target} <= set(ready_ids)


def test_periodic_dispatch_recovers_stale_system_job_even_after_broker_outage(
    workspace, monkeypatch
):
    from semantica_agent.modules.builds import dispatch

    _, engine, settings = workspace
    deferred = pending(engine, "deferred-system")
    stale = pending(engine, "stale-system")
    expired_at = datetime.now(UTC) - timedelta(days=7)
    assert dispatch_pending_job(engine, stale, lambda _: None, now=expired_at)

    # First periodic dispatch encounters a broker outage after resetting stale -> pending_dispatch.
    def fail_broker(_, job):
        raise ConnectionError("broker down")

    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", fail_broker)
    with pytest.raises(ConnectionError):
        dispatch.dispatch(engine, settings)
    assert get_job_detail(engine, stale).state == "pending_dispatch"

    # Once broker recovers, next periodic dispatch still recovers stale while skipping deferred.
    sent = []
    monkeypatch.setattr(dispatch, "dispatch_job_via_celery", lambda _, job: sent.append(job))
    report = dispatch.dispatch(engine, settings)
    assert report.recovered_job_ids == sent == [stale]
    assert get_job_detail(engine, deferred).state == "pending_dispatch"
    assert get_job_detail(engine, stale).state == "queued"


def test_slow_delivery_crossing_timeout_cannot_claim_double_success(db):
    engine, _ = db
    jid = pending(engine, "slow-delivery")
    replacement_time = START + timedelta(seconds=10)
    recovered = []

    def slow_first_sender(job_id):
        report = scan_and_recover_jobs(
            engine,
            recovered.append,
            now=replacement_time,
            queued_timeout_seconds=10,
        )
        assert report.recovered_job_ids == [job_id]
        return True

    assert dispatch_pending_job(engine, jid, slow_first_sender, now=START) is False
    assert recovered == [jid]
    detail = get_job_detail(engine, jid)
    assert detail.state == "queued"
    assert detail.dispatched_at_utc == replacement_time.strftime("%Y-%m-%dT%H:%M:%SZ")


@pytest.mark.parametrize("state", ["queued", "pending_dispatch"])
def test_claim_job_rejects_exhausted_queued_or_pending_job(db, state):
    engine, _ = db
    jid = pending(engine, f"exhausted-{state}", max_attempts=2)
    with engine.begin() as conn:
        conn.execute(update(Job).filter_by(job_id=jid).values(state=state, attempt=2))
    assert claim_job(engine, jid, now=START) is None
    assert get_job_detail(engine, jid).attempt == 2


def test_cross_process_unready_rotation_and_terminal_before_broker_outage(db):
    engine, settings = db
    # 2,005 unready pending business rows ahead of a ready redeliver system job.
    with create_session_factory(engine).begin() as session:
        session.add_all(
            [
                Job(
                    job_id=f"job_unready_{i:04d}",
                    project_id="air-dw",
                    kind="zone_a.migrate",
                    dedupe_key=f"unready-{i}",
                    state="pending_dispatch",
                    attempt=0,
                    max_attempts=3,
                    idempotent=True,
                    user_id="system",
                    input_version="v1",
                    payload_json="{}",
                    created_at=START,
                    updated_at=START,
                )
                for i in range(2005)
            ]
        )
    target = submit_job(
        engine,
        SubmitJobInput(kind="system.noop", dedupe_key="cross-proc-target"),
        now=START + timedelta(seconds=1),
    ).job_id
    with engine.begin() as conn:
        conn.execute(update(Job).filter_by(job_id=target).values(lease_token="redeliver"))

    # Use a brand-new Engine per round (simulating independent K8s CronJob processes).
    sent = []
    for _ in range(2):
        fresh_engine = create_db_engine(settings.database_url)
        try:
            scan_and_recover_jobs(fresh_engine, sent.append, now=LATER, settings=settings)
        finally:
            fresh_engine.dispose()
    assert sent == [target]

    # Exhausted queued/running jobs still converge to terminal failed even if broker raises.
    q_term = pending(engine, "q-term")
    r_term = pending(engine, "r-term")
    p_fail = pending(engine, "p-fail")
    with engine.begin() as conn:
        conn.execute(
            update(Job)
            .filter_by(job_id=q_term)
            .values(state="queued", attempt=3, dispatched_at=START)
        )
        conn.execute(
            update(Job)
            .filter_by(job_id=r_term)
            .values(state="running", attempt=3, lease_until=START)
        )

    def failing_broker(_):
        raise ConnectionError("broker down")

    with pytest.raises(ConnectionError):
        scan_and_recover_jobs(engine, failing_broker, now=LATER)
    assert get_job_detail(engine, q_term).state == "failed"
    assert get_job_detail(engine, r_term).state == "failed"
    assert get_job_detail(engine, p_fail).state == "pending_dispatch"
