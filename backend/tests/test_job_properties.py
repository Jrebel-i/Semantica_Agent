"""Outbox guarantees across claim, expiration and broker failures (S01, #86–88)."""

import os
from datetime import UTC, datetime, timedelta
from itertools import product

import pytest
from test_postgres_projects import pg as pg

from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.jobs.usecases import (
    BUSINESS_KINDS,
    JobExecutionOutcome,
    SubmitJobInput,
    claim_job,
    complete_job,
    fail_job,
    get_job_detail,
    renew_job_lease,
    run_claimed_job,
    scan_and_recover_jobs,
    submit_job,
)

EPOCH = datetime(2026, 12, 14, 4, tzinfo=UTC)


@pytest.fixture
def engine(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    db = create_db_engine(settings.database_url)
    try:
        yield db
    finally:
        db.dispose()


def test_all_lease_writes_require_the_current_unexpired_attempt(engine):
    """Expiration is exclusive even when the recovery sweep has not run yet."""
    for action, offset, same_token, same_attempt in product(
        ("finish", "renew", "fail"), (-1, 0, 1), (True, False), (True, False)
    ):
        case = action, offset, same_token, same_attempt
        jid = submit_job(engine, SubmitJobInput(kind="system.noop", dedupe_key=str(case))).job_id
        grant = claim_job(engine, jid, now=EPOCH, lease_seconds=7)
        now = grant.lease_until + timedelta(microseconds=offset)
        lease = dict(
            lease_token=grant.lease_token if same_token else "different",
            attempt=grant.attempt + (not same_attempt),
            now=now,
        )
        before = get_job_detail(engine, jid)
        if action == "finish":
            wrote = complete_job(engine, jid, result_payload={}, effect_payload={}, **lease)
        elif action == "renew":
            wrote = renew_job_lease(engine, jid, **lease)
        else:
            wrote = fail_job(engine, jid, error_code="STOP", error_message="halt", **lease)
        valid = same_token and same_attempt and offset < 0
        assert wrote is valid, case
        if not valid:
            assert get_job_detail(engine, jid) == before


def test_unconfigured_business_jobs_survive_generic_recovery(engine):
    # #86. The outbox can contain jobs from every workflow at the same time.
    jobs = [
        submit_job(engine, SubmitJobInput(kind=kind, dedupe_key="shared"))
        for kind in sorted(BUSINESS_KINDS)
    ]
    sent = []
    for include in (True, False, True):
        scan_and_recover_jobs(engine, sent.append, include_business=include)
        for job in jobs:
            assert run_claimed_job(engine, job.job_id) == "not_claimed"
    assert not sent
    for job in jobs:
        grant = claim_job(engine, job.job_id)
        assert grant and grant.attempt == 1


def test_expiration_during_a_handler_rejects_every_late_result(engine):
    for status in ("succeeded", "failed", "unknown_external"):
        job = submit_job(
            engine,
            SubmitJobInput(kind="external.submit", dedupe_key=status, idempotent=False),
            now=EPOCH,
        )
        clock = iter((EPOCH, EPOCH + timedelta(seconds=30)))
        outcome = JobExecutionOutcome(status=status)
        result = run_claimed_job(
            engine,
            job.job_id,
            handlers={job.kind: lambda _, value=outcome: value},
            now_fn=clock.__next__,
        )
        assert result == "stale_lease_rejected", status
        assert get_job_detail(engine, job.job_id).state == "running"
        sent = []
        sweep = scan_and_recover_jobs(engine, sent.append, now=EPOCH + timedelta(minutes=1))
        assert not sent and sweep.reconcile_job_ids == [job.job_id]


def test_refused_dispatch_is_recoverable_exactly_once(engine):
    # #87. Repeated false receipts and exceptions cannot strand the job in queued.
    now = EPOCH + timedelta(minutes=3)
    for attempt, failures in product((0, 1, 2), (1, 2, 4)):
        request = SubmitJobInput(kind="system.noop", dedupe_key=f"{attempt}-{failures}")
        jid = submit_job(engine, request, now=EPOCH).job_id
        for n in range(attempt):
            assert claim_job(engine, jid, now=EPOCH + timedelta(minutes=n))
        for n in range(failures):
            if n % 2:
                with pytest.raises(ConnectionError):
                    scan_and_recover_jobs(engine, _reject, now=now)
            else:
                scan_and_recover_jobs(engine, lambda _: False, now=now)
            detail = get_job_detail(engine, jid)
            assert (detail.state, detail.attempt) == ("pending_dispatch", attempt)
        sent = []
        scan_and_recover_jobs(engine, sent.append, now=now)
        assert sent == [jid]
        assert run_claimed_job(engine, jid) == "succeeded"
        assert run_claimed_job(engine, jid) == "not_claimed"
        assert get_job_detail(engine, jid).business_effect_count == 1


def _reject(_):
    raise ConnectionError("broker offline")


def _interrupted_rows(count):
    return [
        dict(
            job_id=f"external_{i}",
            project_id="outbox",
            dedupe_key=str(i),
            kind="external.submit",
            idempotent=False,
            state="running",
            user_id="test",
            attempt=i % 3 + 1,
            max_attempts=3,
            input_version="1",
            payload_json="{}",
            lease_token=f"old-{i}",
            lease_until=EPOCH,
            created_at=EPOCH,
            updated_at=EPOCH,
        )
        for i in range(count)
    ]


@pytest.mark.parametrize("returning", (True, False))
def test_bulk_recovery_rechecks_each_expired_generation_after_dispatch(
    engine, monkeypatch, returning
):
    from sqlalchemy import event, insert, select, update

    from semantica_agent.modules.jobs.models import BackgroundJob as Job

    if not returning:
        monkeypatch.setattr(engine.dialect, "update_returning", False)
    rows = _interrupted_rows(1003 if returning else 7)
    submit = submit_job(engine, SubmitJobInput(kind="system.noop", dedupe_key="before"))
    with engine.begin() as db:
        db.execute(insert(Job), rows)
    changed = {
        "external_0": dict(lease_until=EPOCH + timedelta(microseconds=1)),
        "external_1": dict(attempt=3),
        "external_2": dict(state="succeeded"),
    }

    def dispatch(jid):
        assert jid == submit.job_id
        with engine.begin() as db:
            for job_id, updates in changed.items():
                db.execute(update(Job).where(Job.job_id == job_id).values(**updates))

    writes = []

    def count(conn, cursor, statement, params, context, many):
        if statement.startswith("UPDATE background_jobs"):
            writes.append(statement)

    event.listen(engine, "before_cursor_execute", count)
    try:
        sweep = scan_and_recover_jobs(engine, dispatch, now=EPOCH, limit=len(rows) + 1)
    finally:
        event.remove(engine, "before_cursor_execute", count)
    expected = {row["job_id"] for row in rows} - changed.keys()
    assert sweep.recovered_job_ids == [submit.job_id]
    assert sweep.marked_needs_reconcile == len(expected)
    assert set(sweep.reconcile_job_ids) == expected
    if returning:
        assert len(writes) <= 8
    with engine.connect() as db:
        stuck = list(
            db.execute(
                select(Job.job_id, Job.lease_token, Job.lease_until, Job.error_code).where(
                    Job.state == "needs_reconcile"
                )
            )
        )
        assert {jid for jid, *_ in stuck} == expected
        assert all(
            token is end is None and err == "EXTERNAL_SUBMIT_UNKNOWN"
            for _, token, end, err in stuck
        )
    again = scan_and_recover_jobs(engine, pytest.fail, now=EPOCH)
    assert again.reconcile_job_ids == ["external_1"]
    last = scan_and_recover_jobs(engine, pytest.fail, now=EPOCH + timedelta(microseconds=1))
    assert last.reconcile_job_ids == ["external_0"]
    assert not scan_and_recover_jobs(engine, pytest.fail, now=EPOCH).reconcile_job_ids


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
def test_interleaved_session_outboxes_are_independent(pg, monkeypatch):
    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.jobs import business
    from semantica_agent.modules.jobs.models import BackgroundJob
    from semantica_agent.modules.jobs.usecases import submit_job_in_session

    monkeypatch.setattr(business, "ready", lambda *_: True)
    factory = create_session_factory(pg[0].app.state.engine)
    first, second = [], []
    with (
        factory(info={"outbox_dispatcher": first.append}) as a,
        factory(info={"outbox_dispatcher": second.append}) as b,
    ):
        with a.begin_nested():
            lost = submit_job_in_session(
                a, SubmitJobInput(kind="feedback.draft", dedupe_key="lost")
            )
            kept = submit_job_in_session(
                b, SubmitJobInput(kind="feedback.draft", dedupe_key="kept")
            )
            b.commit()
            assert not first and second == [kept.job_id]
        a.rollback()
        assert a.get(BackgroundJob, lost.job_id) is None
        assert b.get(BackgroundJob, kept.job_id).state == "queued"
        assert not first and second == [kept.job_id]


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
def test_slow_git_tree_allows_heartbeat_and_commits_past_first_deadline(pg, monkeypatch):
    from threading import Event

    from native_air import ONTOLOGY, air_docs, reviewed
    from test_project_pg import BASE, PAYLOAD

    from semantica_agent.modules.jobs import usecases as jobs
    from semantica_agent.modules.semantics.git_repo import ZoneCGitAdapter

    client = pg[0]
    state = client.app.state
    project = "slow_commit"
    client.post(BASE, json=dict(PAYLOAD, id=project)).raise_for_status()
    text = air_docs()[ONTOLOGY]
    reviewed(client, project, {ONTOLOGY: text})
    review = f"/api/v1/distillation/{project}"
    draft = client.post(
        review + "/proposals",
        json={
            "title": "slow commit",
            "files": [
                dict(
                    file_path=ONTOLOGY,
                    operation="update",
                    yaml_content=text.replace("出票承运人", "出票方航司"),
                )
            ],
        },
    )
    draft.raise_for_status()
    proposal = draft.json()["data"]
    approved = client.post(
        f"{review}/items/{proposal['proposal_id']}/decide",
        json=dict(
            action="approve",
            expected_revision=1,
            expected_manifest_sha256=proposal["manifest_sha256"],
            expected_evidence_sha256=proposal["evidence_sha256"],
        ),
    )
    approved.raise_for_status()
    jid = approved.json()["data"]["commit_job_id"]
    building, renewed = Event(), Event()
    original_git = ZoneCGitAdapter._run_git
    original_renew = jobs.renew_job_lease
    clock = datetime.now(UTC)
    start = clock

    def renew(*args, **kwargs):
        if not building.is_set():
            return original_renew(*args, **kwargs)
        ok = original_renew(*args, **kwargs)
        if ok:
            renewed.set()
        return ok

    def slow_tree(self, args, **kwargs):
        nonlocal clock
        if args[0] == "write-tree":
            clock = start + timedelta(seconds=2)
            building.set()
            if not renewed.wait(6):
                raise TimeoutError("heartbeat blocked by Git worker")
            clock = start + timedelta(seconds=4)
        return original_git(self, args, **kwargs)

    monkeypatch.setattr(jobs, "renew_job_lease", renew)
    monkeypatch.setattr(jobs, "_utc_now", lambda now=None: now or clock)
    monkeypatch.setattr(ZoneCGitAdapter, "_run_git", slow_tree)
    result = run_claimed_job(
        state.engine, jid, settings=state.settings, lease_seconds=3, now_fn=lambda: clock
    )
    assert building.is_set() and renewed.is_set()
    assert result == "succeeded" and clock > start + timedelta(seconds=3)


@pytest.mark.skipif(not os.getenv("SEMANTICA_TEST_PG_BIN"), reason="requires isolated PostgreSQL")
def test_two_scanners_only_report_expired_generations_they_won(pg):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from sqlalchemy import event, insert, select, update

    from semantica_agent.modules.jobs.models import BackgroundJob as Job

    engine = pg[0].app.state.engine
    gate = submit_job(
        engine, SubmitJobInput(kind="system.noop", project_id="outbox", dedupe_key="gate")
    )
    rows = _interrupted_rows(1013)
    rows[0].update(project_id="elsewhere")
    rows[1].update(kind="query.execute")
    rows[2].update(lease_until=EPOCH + timedelta(microseconds=1))
    rows[3].update(state="succeeded")
    rows[4].update(idempotent=True, attempt=3, kind="system.noop")
    rows[5].update(idempotent=True, attempt=1, kind="system.noop")
    with engine.begin() as db:
        db.execute(insert(Job), rows)

    def change_while_dispatching():
        with engine.begin() as db:
            for i, fields in enumerate(
                (dict(attempt=5), dict(project_id="moved"), dict(idempotent=True)), start=6
            ):
                db.execute(update(Job).where(Job.job_id == f"external_{i}").values(**fields))

    scanned = Barrier(2, action=change_while_dispatching, timeout=15)

    def after_scan(conn, cursor, statement, params, context, many):
        # Both scanners can read the batch, but only one can reserve the gate.
        if statement.startswith("SELECT") and "FROM background_jobs" in statement:
            scanned.wait()

    def dispatch(jid):
        if jid == gate.job_id:
            return False
        assert jid == "external_5"
        return True

    def scan():
        return scan_and_recover_jobs(
            engine,
            dispatch,
            job_filter=Job.project_id == "outbox",
            include_business=False,
            now=EPOCH,
            limit=len(rows) + 1,
        )

    event.listen(engine, "after_cursor_execute", after_scan)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(scan) for _ in range(2)]
            results = [future.result(timeout=30) for future in futures]
    finally:
        event.remove(engine, "after_cursor_execute", after_scan)
    won = [jid for summary in results for jid in summary.reconcile_job_ids]
    assert len(won) == len(set(won)) == len(rows) - 9
    assert set(won) == {row["job_id"] for row in rows[9:]}
    assert all(s.marked_needs_reconcile == len(s.reconcile_job_ids) for s in results)
    assert sum(s.marked_failed for s in results) == 1
    assert [jid for s in results for jid in s.recovered_job_ids] == ["external_5"]
    with engine.connect() as db:
        actual = dict(db.execute(select(Job.job_id, Job.state)).all())
    assert [actual[f"external_{n}"] for n in range(9)] == [
        "running",
        "running",
        "running",
        "succeeded",
        "failed",
        "queued",
        "running",
        "running",
        "running",
    ]
    assert actual[gate.job_id] == "pending_dispatch"
    assert all(actual[key] == "needs_reconcile" for key in won)


def test_malformed_commit_payload_is_a_terminal_validation_error(migrated_settings_factory):
    from test_projects import _setup_admin_and_member

    from semantica_agent.modules.jobs import business

    settings, _ = migrated_settings_factory()
    _, _, uid = _setup_admin_and_member(settings)
    engine = create_db_engine(settings.database_url)
    fields = dict(proposal_id="proposal", revision=1, manifest_sha256="0" * 64)
    try:
        for index, (key, wrong) in enumerate(
            [("proposal_id", []), ("revision", True), ("revision", 1.0), ("manifest_sha256", {})]
        ):
            for missing in (True, False):
                payload = dict(fields)
                if missing:
                    del payload[key]
                else:
                    payload[key] = wrong
                record = submit_job(
                    engine,
                    SubmitJobInput(
                        kind="zone_c_commit", dedupe_key=f"bad-{index}-{missing}", payload=payload
                    ),
                    user_id=uid,
                )
                claim = claim_job(engine, record.job_id)
                outcome = business.execute(engine, settings, claim, None)
                assert (outcome.status, outcome.error_code) == ("failed", "VALIDATION_ERROR")
                assert not outcome.retryable and outcome.result is None
    finally:
        engine.dispose()


@pytest.mark.parametrize("failed_job_already_running", (False, True))
def test_broker_outage_does_not_strand_other_unknown_external_results(
    engine, failed_job_already_running
):
    from sqlalchemy import insert, update

    from semantica_agent.modules.jobs.models import BackgroundJob as Job

    # The pending path is attempted before expired leases. The idempotent
    # retry path can also fail after the scan has already reconciled some jobs.
    job = submit_job(engine, SubmitJobInput(kind="system.noop", dedupe_key="outage"), now=EPOCH)
    if failed_job_already_running:
        assert claim_job(engine, job.job_id, now=EPOCH, lease_seconds=1)
    rows = _interrupted_rows(4)
    rows[0]["lease_until"] = EPOCH + timedelta(seconds=90)
    rows[1]["project_id"] = "excluded"
    with engine.begin() as db:
        db.execute(insert(Job), rows)
    attempted = []

    def down(jid):
        attempted.append(jid)
        with engine.begin() as db:
            db.execute(
                update(Job).filter_by(job_id="external_2", state="running").values(attempt=4)
            )
        raise ConnectionError("unavailable")

    for elapsed in (60, 120, 180):
        with pytest.raises(ConnectionError, match="unavailable"):
            scan_and_recover_jobs(
                engine,
                down,
                now=EPOCH + timedelta(seconds=elapsed),
                job_filter=Job.project_id != "excluded",
            )
        assert get_job_detail(engine, job.job_id).state == "pending_dispatch"
        assert get_job_detail(engine, "external_3").state == "needs_reconcile"
        assert get_job_detail(engine, "external_1").state == "running"
        expected = "running" if elapsed < 90 else "needs_reconcile"
        assert get_job_detail(engine, "external_0").state == expected
        # If a dispatch callback changed an attempt, only a later scan owns it.
        if not failed_job_already_running:
            assert get_job_detail(engine, "external_2").state == expected
    assert attempted == [job.job_id] * 3
    sent = []
    summary = scan_and_recover_jobs(engine, sent.append, now=EPOCH + timedelta(seconds=200))
    assert sent == [job.job_id]
    assert summary.reconcile_job_ids == ["external_1"]
