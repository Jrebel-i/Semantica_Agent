"""Durable S16 reservations, including restarts and concurrent workers."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import UTC, datetime, timedelta
from itertools import product
from threading import Barrier, Event
from time import monotonic

import pytest
from sqlalchemy import event, text
from test_postgres_projects import pg as pg
from test_postgres_projects import pytestmark as needs_pg
from test_synthesis_worker import enqueue

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_db_engine, create_session_factory
from semantica_agent.modules.distillation import budget_ledger, synthesis_records, synthesis_worker
from semantica_agent.modules.distillation.budget_ledger import Ledger, Limits
from semantica_agent.modules.distillation.evidence_ledger import Run
from semantica_agent.modules.jobs import usecases as job_usecases
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import claim_job
from semantica_agent.request_budget import BudgetError


@pytest.fixture
def engine(migrated_settings_factory):
    settings, _ = migrated_settings_factory()
    engine = create_db_engine(settings.database_url)
    try:
        yield engine
    finally:
        engine.dispose()


def test_restart_keeps_reservations_and_reconciliation_is_idempotent(engine):
    key = ("project", "task", "concept", "attempt")
    limit = Limits(
        seconds=90, input_tokens=100, output_tokens=50, calls=12, rounds=4, concurrency=2
    )
    first = Ledger(engine, *key, attempt=limit)
    assert 0 < first.reserve("model", input_tokens=80, output_tokens=40, rounds=1) <= 30
    engine.dispose()
    resumed = Ledger(engine, *key)
    with pytest.raises(BudgetError):
        resumed.reserve("model", input_tokens=80, output_tokens=40, rounds=1)
    with pytest.raises(BudgetError):
        resumed.reserve("tool", input_tokens=21, calls=1)
    resumed.settle("model")
    resumed.settle("model")
    usage = resumed.snapshot()
    for scope in usage.values():
        assert scope["input_tokens"] == 80 and scope["output_tokens"] == 40
        assert scope["unknown"] == 1 and scope["in_flight"] == 0
        assert scope["rounds"] == 1 and scope["requests"] == 1
    with pytest.raises(BudgetError):
        resumed.reserve("tool", output_tokens=11, calls=1)
    for _ in range(2):
        resumed.settle("model", input_tokens=60, output_tokens=30)
    with pytest.raises(BudgetError):
        resumed.settle("model", input_tokens=0, output_tokens=0)
    resumed.reserve("tool", input_tokens=40, output_tokens=20, calls=1)
    for scope in first.snapshot().values():
        assert scope["unknown"] == 0 and scope["input_tokens"] == 100
        assert scope["output_tokens"] == 50 and scope["in_flight"] == 1


def test_expired_reservation_frees_slot_across_concepts_but_not_balance(engine, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    ids = ("p", "t", "c", "a")
    old = Ledger(engine, *ids, task=Limits(45, 100, 100, 3, 1))
    assert old.reserve("old", input_tokens=70, calls=1, timeout=10) == 10
    now += timedelta(seconds=11)
    new = Ledger(engine, "p", "t", "other", "a")
    with pytest.raises(BudgetError):
        new.reserve("old", calls=1)
    with pytest.raises(BudgetError):
        new.reserve("fresh", input_tokens=31, calls=1)
    with pytest.raises(BudgetError):
        new.settle("old", input_tokens=0, output_tokens=0)
    assert new.reserve("fresh", input_tokens=30, calls=1) == 30
    assert old.snapshot()["attempt"]["unknown"] == 1
    old.settle("old", input_tokens=10, output_tokens=0)
    now += timedelta(seconds=30)
    assert Ledger(engine, *ids).left() == 4
    assert old.reserve("last", calls=1) == 4
    now += timedelta(seconds=4)
    with pytest.raises(TimeoutError):
        old.left()
    with pytest.raises(TimeoutError):
        new.reserve("late", calls=1)
    assert old.snapshot()["task"]["unknown"] == 2
    assert new.snapshot()["task"]["input_tokens"] == 40


@pytest.mark.parametrize("db", ["sqlite", pytest.param("pg", marks=needs_pg)])
@pytest.mark.parametrize(
    "concept,attempt,reopen", list(product(("c", "other"), ("a", "other"), (False, True)))
)
def test_expired_slot_reuse(db, concept, attempt, reopen, request, monkeypatch):
    engine = (
        request.getfixturevalue("pg")[0].app.state.engine
        if db == "pg"
        else request.getfixturevalue("engine")
    )
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    task = f"expired-{concept}-{attempt}-{reopen}"
    first = Ledger(engine, "p", task, "c", "a", task=Limits(60, 100, 100, 10, 1))
    if not reopen:
        second = Ledger(engine, "p", task, concept, attempt)
    first.reserve("old", calls=1, input_tokens=70, timeout=2)
    now += timedelta(seconds=3)
    if reopen:
        second = Ledger(engine, "p", task, concept, attempt)
    second.reserve("new", calls=1, input_tokens=20, timeout=10)

    def check(ledger, own, other):
        levels = ledger.snapshot()
        shared = (True, concept == "c", (concept, attempt) == ("c", "a"))
        for level, same in zip(("task", "concept", "attempt"), shared, strict=True):
            row = levels[level]
            actual = (row["input_tokens"], row["in_flight"], row["unknown"], row["requests"])
            assert actual == tuple(a + same * b for a, b in zip(own, other, strict=True))

    check(first, (70, 0, 1, 1), (20, 1, 0, 1))
    check(second, (20, 1, 0, 1), (70, 0, 1, 1))
    ready = Barrier(2, timeout=5)

    def settle(ledger, key, amount):
        ready.wait()
        ledger.settle(key, input_tokens=amount, output_tokens=0)

    with ThreadPoolExecutor(1) as workers:
        old = workers.submit(settle, first, "old", 30)
        settle(second, "new", 10)
        old.result(timeout=10)
    check(first, (30, 0, 0, 1), (10, 0, 0, 1))
    check(second, (10, 0, 0, 1), (30, 0, 0, 1))


def test_late_settlement_preserves_newer_concept_failure(engine, monkeypatch):
    now = budget_ledger._utc_now()
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    old = Ledger(engine, "p", "task", "concept", "v1")
    old.reserve("late", calls=1, input_tokens=80, output_tokens=40, timeout=1, fail_version=1)
    now += timedelta(seconds=2)
    current = Ledger(engine, "p", "task", "concept", "v2")
    assert old.snapshot()["attempt"]["unknown"] == 1
    current.fail_version(2)
    assert current.snapshot()["concept"]["failed_version"] == 2

    old.settle("late", input_tokens=30, output_tokens=10, fail_version=1)
    usage = old.snapshot()
    assert usage["concept"]["failed_version"] == 2
    for scope in usage.values():
        assert (scope["input_tokens"], scope["output_tokens"]) == (30, 10)
        assert scope["unknown"] == scope["in_flight"] == 0
    with pytest.raises(BudgetError, match="Budget exhausted"):
        current.reserve("sibling", calls=1, input_tokens=1, fail_version=2)
    assert current.snapshot()["attempt"]["requests"] == 0


def test_restart_preserves_frozen_concept_output_limit(engine):
    old = Limits(3600, 2_000_000, 256_000, 512, 2)
    Ledger(engine, "p", "t", "existing", "seed", concept=old)
    for n in range(8):
        ledger = Ledger(engine, "p", "t", "existing", str(n))
        ledger.reserve(str(n), output_tokens=32_000, rounds=1)
        ledger.settle(str(n), input_tokens=0, output_tokens=32_000)
    engine.dispose()

    resumed = Ledger(engine, "p", "t", "existing", "next")
    concept = resumed.snapshot()["concept"]
    assert concept["limits"]["output_tokens"] == concept["output_tokens"] == 256_000
    with pytest.raises(BudgetError):
        resumed.reserve("over", output_tokens=1, rounds=1)
    fresh = Ledger(engine, "p", "t", "new", "first")
    assert fresh.snapshot()["concept"]["limits"]["output_tokens"] == 1_024_000
    assert fresh.snapshot()["concept"]["limits"]["concurrency"] == 4
    assert fresh.snapshot()["task"]["limits"]["concurrency"] == 16
    assert concept["limits"]["concurrency"] == 2


def test_default_concept_output_budget_accumulates_across_attempts(engine):
    for n in range(32):
        ledger = Ledger(engine, "p", "t", "c", str(n))
        ledger.reserve(str(n), output_tokens=32_000, rounds=1)
        ledger.settle(str(n), input_tokens=0, output_tokens=32_000)
    fresh = Ledger(engine, "p", "t", "c", "next")
    assert fresh.snapshot()["concept"]["output_tokens"] == 1_024_000
    with pytest.raises(BudgetError):
        fresh.reserve("over", output_tokens=1, rounds=1)


def test_attempt_deadline_default_and_explicit_ceiling(engine, monkeypatch):
    now = budget_ledger._utc_now()
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    ids = ("p", "t", "c")
    assert Ledger(engine, *ids, "default", attempt=None).left() == 90
    for seconds, expected in ((300, 300), (900, 900), (901, 900)):
        attempt = Limits(seconds, 300_000, 40_000, 13, 5, rounds=5, batches=7)
        ledger = Ledger(engine, *ids, str(seconds), attempt=attempt)
        assert ledger.left() == expected
        assert ledger.snapshot()["attempt"]["limits"] == asdict(
            Limits(expected, 256_000, 32_000, 12, 4, rounds=4, batches=6)
        )


def test_attempt_limits_are_frozen_and_shared_with_parent_scopes(engine):
    ids = ("p", "t", "c")
    ledger = Ledger(engine, *ids, "a", concept=Limits(1000, 500, 500, 13, 1))
    for n in range(4):
        ledger.reserve(str(n), calls=3, rounds=1)
        ledger.settle(str(n))
    for kw in (dict(calls=1), dict(rounds=1), dict(batches=7)):
        with pytest.raises(BudgetError):
            ledger.reserve("late", **kw)
    with pytest.raises(BudgetError):
        Ledger(engine, *ids, "a", concept=Limits(1000, 500, 500, 100, 1))
    ledger.reserve("map", batches=6)
    ledger.settle("map")
    second = Ledger(engine, *ids, "b")
    second.reserve("next", calls=1, batches=6)
    second.settle("next")
    with pytest.raises(BudgetError):
        second.reserve("over", calls=1)
    assert second.snapshot()["concept"]["batches"] == 12
    assert second.snapshot()["task"]["requests"] == 6
    assert Ledger(engine, "p2", "t", "c", "a").snapshot()["task"]["requests"] == 0


def test_invalid_debits_and_overruns_fail_closed(engine):
    ledger = Ledger(engine, "p", "t", "c", "a")
    for kw in (
        dict(),
        dict(calls=-1),
        dict(calls=True),
        dict(calls=1, timeout=0),
        dict(calls=1, input_tokens=-1),
    ):
        with pytest.raises(BudgetError):
            ledger.reserve("req", **kw)
    ledger.reserve("req", rounds=1, input_tokens=10, output_tokens=5)
    with pytest.raises(BudgetError):
        ledger.settle("req", input_tokens=-1, output_tokens=0)
    with pytest.raises(BudgetError):
        ledger.settle("req", input_tokens=2)
    with pytest.raises(BudgetError):
        ledger.settle("req", input_tokens=2, allow_partial_overrun=True)
    with pytest.raises(BudgetError):
        ledger.settle("req", input_tokens=11, output_tokens=2)
    assert ledger.snapshot()["task"]["input_tokens"] == 11
    with pytest.raises(BudgetError):
        Ledger(engine, "p", "t", "d", "b").reserve("again", calls=1)


@pytest.mark.parametrize(
    "partial_kw,expected_partial,full_kw,expected_full",
    [
        (
            dict(input_tokens=110),
            (110, 5),
            dict(input_tokens=110, output_tokens=3),
            (110, 3),
        ),
        (
            dict(output_tokens=55),
            (10, 55),
            dict(input_tokens=8, output_tokens=55),
            (8, 55),
        ),
    ],
)
def test_partial_overrun_settlement_persists_overrun_and_reconciles(
    engine, partial_kw, expected_partial, full_kw, expected_full
):
    ledger = Ledger(engine, "p", "t", "c", "a")
    ledger.reserve("req", rounds=1, input_tokens=10, output_tokens=5)
    for _ in range(2):
        with pytest.raises(BudgetError, match="Reservation exceeded"):
            ledger.settle("req", allow_partial_overrun=True, **partial_kw)
    for scope in ledger.snapshot().values():
        assert (scope["input_tokens"], scope["output_tokens"]) == expected_partial
        assert scope["unknown"] == 1 and scope["overruns"] == 1 and scope["in_flight"] == 0
    with pytest.raises(BudgetError, match="Prior reservation exceeded"):
        Ledger(engine, "p", "t", "c", "next").reserve("retry", calls=1)
    with pytest.raises(BudgetError, match="Prior reservation exceeded"):
        Ledger(engine, "p", "t", "sibling", "a").reserve("sib", calls=1)
    with pytest.raises(BudgetError, match="Reservation exceeded"):
        ledger.settle("req", **full_kw)
    for scope in ledger.snapshot().values():
        assert (scope["input_tokens"], scope["output_tokens"]) == expected_full
        assert scope["unknown"] == 0 and scope["overruns"] == 1 and scope["in_flight"] == 0


def test_force_overrun_persists_fence_without_invalid_counter_and_reconciles(engine):
    ledger = Ledger(engine, "p", "t", "c", "a")
    ledger.reserve("req", rounds=1, input_tokens=10, output_tokens=5)
    for _ in range(2):
        with pytest.raises(BudgetError, match="Reservation exceeded"):
            ledger.settle("req", force_overrun=True, fail_version=1)
    for scope in ledger.snapshot().values():
        assert (scope["input_tokens"], scope["output_tokens"]) == (10, 5)
        assert scope["unknown"] == 1 and scope["overruns"] == 1 and scope["in_flight"] == 0
    assert ledger.snapshot()["concept"]["failed_version"] == 1
    with pytest.raises(BudgetError, match="Prior reservation exceeded"):
        Ledger(engine, "p", "t", "c", "next").reserve("retry", calls=1)
    with pytest.raises(BudgetError, match="Prior reservation exceeded"):
        Ledger(engine, "p", "t", "sibling", "a").reserve("sib", calls=1)
    for _ in range(2):
        with pytest.raises(BudgetError, match="Reservation exceeded"):
            ledger.settle("req", input_tokens=9, output_tokens=4)
    for scope in ledger.snapshot().values():
        assert (scope["input_tokens"], scope["output_tokens"]) == (9, 4)
        assert scope["unknown"] == 0 and scope["overruns"] == 1 and scope["in_flight"] == 0
    with ledger._factory() as db:
        assert db.get(budget_ledger._Reservation, ("p", "t", "req")).actual == {
            "input_tokens": 9,
            "output_tokens": 4,
            "overrun": True,
        }

    ledger2 = Ledger(engine, "p2", "t2", "c2", "a2")
    ledger2.reserve("req2", rounds=1, input_tokens=10, output_tokens=5)
    with pytest.raises(BudgetError, match="Reservation exceeded"):
        ledger2.settle("req2", force_overrun=True)
    for _ in range(2):
        with pytest.raises(BudgetError, match="Reservation exceeded"):
            ledger2.settle("req2", input_tokens=11, output_tokens=4)
    with ledger2._factory() as db:
        assert db.get(budget_ledger._Reservation, ("p2", "t2", "req2")).actual == {
            "input_tokens": 11,
            "output_tokens": 4,
            "overrun": True,
        }


def test_sqlite_heartbeat_rejects_lease_expired_during_update(engine, monkeypatch):
    factory = create_session_factory(engine)
    _, jid = enqueue((engine, None, factory))
    job = claim_job(engine, jid)
    orig_utc_now = job_usecases._utc_now
    now = orig_utc_now(job.lease_until) - timedelta(seconds=10)
    monkeypatch.setattr(
        job_usecases,
        "_utc_now",
        lambda value=None: orig_utc_now(value) if value is not None else now,
    )
    armed = [True]

    def delay_before_update(_conn, _cursor, statement, _params, _context, _executemany):
        nonlocal now
        if armed[0] and statement.lstrip().upper().startswith("UPDATE BACKGROUND_JOBS"):
            armed[0] = False
            now = job_usecases._utc_now(job.lease_until) + timedelta(seconds=5)

    event.listen(engine, "before_cursor_execute", delay_before_update)
    try:
        assert (
            job_usecases.renew_job_lease(
                engine,
                jid,
                lease_token=job.lease_token,
                attempt=job.attempt,
                lease_seconds=240,
            )
            is False
        )
    finally:
        event.remove(engine, "before_cursor_execute", delay_before_update)
    assert armed == [False]
    with factory() as db:
        persisted = db.get(BackgroundJob, jid)
        assert job_usecases._utc_now(persisted.lease_until) == job_usecases._utc_now(
            job.lease_until
        )


def test_guard_rejects_lease_expired_during_update_and_blocks_finish(engine, monkeypatch):
    factory = create_session_factory(engine)
    rid, jid = enqueue((engine, None, factory))
    job = claim_job(engine, jid)
    orig_utc_now = job_usecases._utc_now
    now = orig_utc_now(job.lease_until) - timedelta(seconds=10)
    monkeypatch.setattr(synthesis_worker, "_utc_now", lambda: now)
    armed = [True]

    def delay_before_update(_conn, _cursor, statement, _params, _context, _executemany):
        nonlocal now
        if armed[0] and statement.lstrip().upper().startswith("UPDATE BACKGROUND_JOBS"):
            armed[0] = False
            now = orig_utc_now(job.lease_until) + timedelta(seconds=5)

    event.listen(engine, "before_cursor_execute", delay_before_update)
    try:
        with pytest.raises(AppError) as error, factory.begin() as db:
            run = db.get(Run, rid)
            synthesis_worker.guard(db, job, run)
            run.phase = "merged"
            run.version += 1
            synthesis_worker.finish(db, job, run)
    finally:
        event.remove(engine, "before_cursor_execute", delay_before_update)
    assert error.value.code == synthesis_worker.LEASE_LOST
    assert armed == [False]
    with factory() as db:
        persisted = db.get(BackgroundJob, jid)
        assert persisted.state == "running"
        assert orig_utc_now(persisted.lease_until) == orig_utc_now(job.lease_until)
        assert db.get(Run, rid).phase == "queued"


def test_aggregate_counter_overflow_preserves_domain_and_overrun_fence(engine):
    max_amount = budget_ledger._MAX_AMOUNT
    seed = Ledger(engine, "p", "t", "c", "seed")
    seed.reserve("seed-req", calls=1, input_tokens=1, output_tokens=1)
    seed.settle("seed-req", input_tokens=1, output_tokens=1)

    ledger = Ledger(engine, "p", "t", "c", "a")
    ledger.reserve("mixed", rounds=1, input_tokens=10, output_tokens=5)
    for _ in range(2):
        with pytest.raises(BudgetError, match="Reservation exceeded"):
            ledger.settle(
                "mixed",
                output_tokens=max_amount,
                allow_partial_overrun=True,
                force_overrun=True,
                fail_version=1,
            )
    usage = ledger.snapshot()
    for name, scope in usage.items():
        assert scope["input_tokens"] <= max_amount and scope["output_tokens"] <= max_amount
        assert scope["overruns"] == 1 and scope["unknown"] == 1 and scope["in_flight"] == 0
        expected_out = 6 if name in ("task", "concept") else 5
        assert scope["output_tokens"] == expected_out
    with pytest.raises(BudgetError, match="Prior reservation exceeded"):
        Ledger(engine, "p", "t", "sibling", "a").reserve("sib", calls=1)

    seed2 = Ledger(engine, "p2", "t2", "c2", "seed")
    seed2.reserve("seed-req", calls=1, input_tokens=1, output_tokens=1)
    seed2.settle("seed-req", input_tokens=1, output_tokens=1)
    ledger2 = Ledger(engine, "p2", "t2", "c2", "a2")
    ledger2.reserve("full-max", rounds=1, input_tokens=10, output_tokens=5)
    with pytest.raises(BudgetError, match="Reservation exceeded"):
        ledger2.settle("full-max", input_tokens=max_amount, output_tokens=2)
    usage2 = ledger2.snapshot()
    for name, scope in usage2.items():
        assert scope["input_tokens"] <= max_amount and scope["output_tokens"] <= max_amount
        assert scope["overruns"] == 1 and scope["unknown"] == 1
        expected_in = 11 if name in ("task", "concept") else 10
        expected_out = 6 if name in ("task", "concept") else 5
        assert (scope["input_tokens"], scope["output_tokens"]) == (expected_in, expected_out)


def test_post_commit_expiry_voids_unsent_charges_and_blocks_expired_lease(engine, monkeypatch):
    from semantica_agent.modules.distillation.synthesis_worker import LEASE_LOST, _lost

    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)

    ledger = Ledger(engine, "p", "t", "c", "a", concept=Limits(1, 100, 100, 10, 2))
    armed = [True]

    def advance_after_commit(_session):
        nonlocal now
        if armed[0]:
            armed[0] = False
            now = now + timedelta(seconds=2)

    event.listen(ledger._factory, "after_commit", advance_after_commit)
    try:
        with pytest.raises(TimeoutError):
            ledger.reserve(
                "commit-exp",
                input_tokens=10,
                output_tokens=5,
                rounds=1,
                calls=1,
                batches=1,
                fail_version=1,
            )
    finally:
        event.remove(ledger._factory, "after_commit", advance_after_commit)
    with ledger._factory() as db:
        assert db.get(budget_ledger._Reservation, ("p", "t", "commit-exp")) is None
    usage = ledger.snapshot()
    for scope in usage.values():
        assert scope["input_tokens"] == 0 and scope["output_tokens"] == 0
        assert scope["rounds"] == 0 and scope["calls"] == 0 and scope["batches"] == 0
        assert scope["requests"] == 0 and scope["in_flight"] == 0 and scope["unknown"] == 0
    assert usage["concept"]["failed_version"] == 1

    now = datetime(2026, 1, 1, tzinfo=UTC)
    lease_until = now + timedelta(seconds=1)
    ledger2 = Ledger(engine, "p", "t2", "c2", "a2", concept=Limits(30, 100, 100, 10, 2))
    armed2 = [True]

    def advance_past_lease(_session):
        nonlocal now
        if armed2[0]:
            armed2[0] = False
            now = now + timedelta(seconds=2)

    def admit(_db):
        def recheck(ts):
            if lease_until <= ts:
                raise _lost()

        recheck.lease_until = lease_until
        recheck.on_lease_lost = _lost
        return recheck

    event.listen(ledger2._factory, "after_commit", advance_past_lease)
    try:
        with pytest.raises(AppError) as err:
            ledger2.reserve(
                "commit-lease",
                input_tokens=10,
                output_tokens=5,
                rounds=1,
                calls=1,
                batches=1,
                timeout=30,
                fail_version=1,
                admit=admit,
            )
    finally:
        event.remove(ledger2._factory, "after_commit", advance_past_lease)
    assert err.value.code == LEASE_LOST
    with ledger2._factory() as db:
        assert db.get(budget_ledger._Reservation, ("p", "t2", "commit-lease")) is None
    usage2 = ledger2.snapshot()
    for scope in usage2.values():
        assert scope["input_tokens"] == 0 and scope["output_tokens"] == 0
        assert scope["rounds"] == 0 and scope["calls"] == 0 and scope["batches"] == 0
        assert scope["requests"] == 0 and scope["in_flight"] == 0 and scope["unknown"] == 0
    assert usage2["concept"].get("failed_version") is None


def test_delayed_reservation_flush_aborts_expired_or_shrinks_timeout(engine, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    ledger = Ledger(engine, "p", "t", "c", "a", concept=Limits(1, 100, 100, 10, 2))
    delay = timedelta(seconds=2)

    def advance_on_flush(session, flush_context):
        nonlocal now
        if any(isinstance(obj, budget_ledger._Reservation) for obj in session.new):
            now = now + delay

    event.listen(ledger._factory, "after_flush", advance_on_flush)
    try:
        with pytest.raises(TimeoutError):
            ledger.reserve("expired-flush", calls=1, fail_version=1)
        usage = ledger.snapshot()
        assert usage["concept"]["requests"] == 0
        assert usage["concept"]["unknown"] == 0
        assert usage["concept"]["in_flight"] == 0
        assert usage["concept"]["failed_version"] == 1

        now = datetime(2026, 1, 1, tzinfo=UTC)
        ledger2 = Ledger(engine, "p", "t2", "c2", "a2", concept=Limits(1, 100, 100, 10, 2))
        delay = timedelta(milliseconds=400)
        event.listen(ledger2._factory, "after_flush", advance_on_flush)
        try:
            granted = ledger2.reserve("shrunk-flush", calls=1, timeout=10)
            assert 0 < granted <= 0.61
        finally:
            event.remove(ledger2._factory, "after_flush", advance_on_flush)
    finally:
        event.remove(ledger._factory, "after_flush", advance_on_flush)


def _race(engine, reserved, settled):
    barrier = Barrier(8)
    task = f"race-{reserved}-{settled}"

    def compete(n):
        barrier.wait()
        ledger = Ledger(engine, "p", task, str(n), "a", task=Limits(120, 100, 100, 10, 2))
        try:
            ledger.reserve(str(n), calls=1, input_tokens=reserved)
            return n, ledger
        except BudgetError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        winners = list(filter(None, pool.map(compete, range(8))))
        assert len(winners) == 2
        n, ledger = winners[0]
        other = Ledger(engine, "p", task, "other", "a")
        with pytest.raises(BudgetError):
            other.reserve("other", calls=1)
        list(
            pool.map(
                lambda _: ledger.settle(str(n), input_tokens=settled, output_tokens=0), range(5)
            )
        )
    remaining = 100 - reserved - settled
    with pytest.raises(BudgetError):
        other.reserve("other", calls=1, input_tokens=remaining + 1)
    other.reserve("other", calls=1, input_tokens=remaining)
    usage = ledger.snapshot()["task"]
    assert (usage["input_tokens"], usage["in_flight"], usage["requests"]) == (100, 2, 3)


def _check_reservations(engine):
    for reserved, settled in ((40, 35), (50, 0), (50, 50)):
        _race(engine, reserved, settled)


def test_concurrent_task_budget(engine):
    _check_reservations(engine)


@needs_pg
def test_concurrent_task_budget_pg(pg):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    try:
        _check_reservations(engine)
    finally:
        engine.dispose()


def _sent_map_batch(run_id, digest, *, token, request_id):
    return synthesis_records.BatchRecord(
        run_id=run_id,
        stage="map",
        digest=digest,
        ordinal=1,
        inputs=[],
        state="sent",
        attempts=[{"request": token}],
        request_ids=[request_id],
    )


@needs_pg
def test_takeover_waits_for_registered_reservation_commit_pg(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    factory = create_session_factory(engine)
    try:
        rid, jid = enqueue((engine, pg[0].app.state.settings, factory))
        job = claim_job(engine, jid)
        key = (rid, "map", "batch")
        with factory.begin() as db:
            run = db.get(Run, rid)
            db.add(_sent_map_batch(rid, "batch", token="token", request_id="req"))
        ledger = Ledger(engine, run.project_id, run.task_id, rid, "attempt")
        receipt = (run.project_id, run.task_id, "req/model/1")
        takeover_engine = create_db_engine(pg[2]("semantica_runtime"))
        takeover_pid: list[int] = []

        @event.listens_for(takeover_engine, "connect")
        def _record_takeover_pid(dbapi_conn, _record):
            takeover_pid.append(dbapi_conn.info.backend_pid)

        def takeover():
            replacement = claim_job(
                takeover_engine, jid, now=job.lease_until + timedelta(seconds=1)
            )
            assert replacement.attempt == job.attempt + 1
            with factory() as db:
                assert db.get(budget_ledger._Reservation, receipt) is not None

        def admit(db):
            return synthesis_records.admit_registered_call(
                db, run=run, job=job, key=key, token="token", req_id="req"
            )

        check_lease = synthesis_worker.require_active_lease
        try:
            with ThreadPoolExecutor(max_workers=1) as pool:
                pending = None

                def pause_after_lease_read(db, job, run):
                    nonlocal pending
                    lease = check_lease(db, job, run)
                    pending = pool.submit(takeover)
                    blocked = text(
                        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
                        "AND pid = :waiter_pid AND pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                    )
                    deadline = monotonic() + 5
                    while True:
                        if pending.done():
                            pending.result()
                            pytest.fail("takeover committed during admission")
                        if takeover_pid and db.scalar(blocked, {"waiter_pid": takeover_pid[0]}):
                            break
                        assert monotonic() < deadline, "takeover did not wait on admission"
                    assert not db.scalar(
                        text(
                            "SELECT 1 FROM pg_locks "
                            "WHERE pid = pg_backend_pid() AND locktype = 'advisory'"
                        )
                    )
                    return lease

                monkeypatch.setattr(
                    synthesis_worker, "require_active_lease", pause_after_lease_read
                )
                ledger.reserve(receipt[-1], calls=1, fail_version=1, admit=admit)
                assert pending is not None
                pending.result(timeout=5)
        finally:
            takeover_engine.dispose()
    finally:
        engine.dispose()


def _wait_until_blocked(factory, holder_pid, locktype, future, label, worker_pid):
    stmt = text(
        "SELECT EXISTS (SELECT FROM pg_locks WHERE NOT granted "
        "AND locktype = :locktype AND pid = :worker_pid "
        "AND :holder_pid = ANY(pg_blocking_pids(pid)))"
    )
    deadline = monotonic() + 5
    with factory() as db:
        while True:
            if future.done():
                future.result()
                pytest.fail(f"{label} did not wait on {locktype} lock")
            if worker_pid:
                params = {
                    "locktype": locktype,
                    "holder_pid": holder_pid[0],
                    "worker_pid": worker_pid[0],
                }
                if db.scalar(stmt, params):
                    return
            assert monotonic() < deadline, f"{label} did not block on {locktype} lock"


def _acquire_budget_lock(db, task_key):
    db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext('s11-budget'), hashtext(:key))"),
        {"key": repr(task_key)},
    )


@needs_pg
def test_lease_expiry_while_waiting_for_budget_lock_aborts_without_poisoning_pg(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    factory = create_session_factory(engine)
    try:
        rid, jid = enqueue((engine, pg[0].app.state.settings, factory), task_id="lease-advisory")
        job = claim_job(engine, jid)
        key = (rid, "map", "batch-expired")
        with factory.begin() as db:
            run = db.get(Run, rid)
            db.add(
                _sent_map_batch(
                    rid, "batch-expired", token="token-expired", request_id="req-expired"
                )
            )
        task_key = (run.project_id, run.task_id)
        now = job.lease_until - timedelta(seconds=10)
        monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
        monkeypatch.setattr(synthesis_worker, "_utc_now", lambda: now)
        ledger = Ledger(
            engine,
            run.project_id,
            run.task_id,
            rid,
            "attempt-expired",
            concept=Limits(5, 100, 100, 10, 2),
        )
        receipt = (run.project_id, run.task_id, "req-expired/model/1")
        locked = Event()
        release = Event()
        holder_pid: list[int] = []
        worker_pid: list[int] = []

        def hold_advisory():
            with factory.begin() as db:
                holder_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
                _acquire_budget_lock(db, task_key)
                locked.set()
                assert release.wait(timeout=15)

        def admit(db):
            worker_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            return synthesis_records.admit_registered_call(
                db, run=run, job=job, key=key, token="token-expired", req_id="req-expired"
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            holder = pool.submit(hold_advisory)
            assert locked.wait(timeout=5)
            worker = pool.submit(
                ledger.reserve, receipt[-1], calls=1, fail_version=run.version, admit=admit
            )
            try:
                _wait_until_blocked(
                    factory, holder_pid, "advisory", worker, "worker", worker_pid=worker_pid
                )
                now = job.lease_until + timedelta(seconds=1)
            finally:
                release.set()
            holder.result(timeout=5)
            with pytest.raises(AppError) as error:
                worker.result(timeout=5)
        assert error.value.code == synthesis_worker.LEASE_LOST
        with factory() as db:
            assert db.get(budget_ledger._Reservation, receipt) is None
            assert (
                budget_ledger.concept_failed_version(db, run.project_id, run.task_id, rid) is None
            )
    finally:
        engine.dispose()


@needs_pg
def test_role_revocation_while_waiting_for_budget_lock_aborts_pg(pg):
    import json

    from semantica_agent.modules.builds.models import Build, CurrentRelease
    from semantica_agent.modules.iam.models import IamRole, IamUser
    from semantica_agent.modules.projects.models import Project, ProjectMember

    engine = create_db_engine(pg[2]("semantica_runtime"))
    factory = create_session_factory(engine)
    settings = pg[0].app.state.settings
    try:
        now = budget_ledger._utc_now()
        pid = "proj_role_race"
        role_id = "role_custom_race"
        user_id = "usr_role_race"
        release_id = "rel_role_race"
        build_job_id = "job_build_role_race"
        frozen = {
            "project_id": pid,
            "project_type": "knowledge_only",
            "release_id": release_id,
            "a_snapshot_ref": "a_snap_empty",
            "b_snapshot_ref": None,
            "base_c_commit": "empty_tree",
            "manifest_digest": "digest-role-race",
            "backend": "postgresql",
        }
        with factory.begin() as db:
            db.add(
                IamRole(
                    role_id=role_id,
                    name="Custom Race Role",
                    description="custom",
                    permissions_json=json.dumps(["distill:manage", "knowledge:assets", "ask:chat"]),
                    is_builtin=False,
                    enabled=True,
                    version=1,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                IamUser(
                    user_id=user_id,
                    username="race_operator",
                    display_name="Race Operator",
                    auth_method="password",
                    status="active",
                    role_id=role_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                Project(
                    project_id=pid,
                    name="Role Race Project",
                    description="",
                    project_type="knowledge_only",
                    status="active",
                    provision_state_json="{}",
                    owner_token="tok",
                    git_head=None,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                ProjectMember(
                    project_id=pid,
                    user_id=user_id,
                    role_id=role_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.add(
                BackgroundJob(
                    job_id=build_job_id,
                    project_id=pid,
                    kind="build",
                    state="succeeded",
                    dedupe_key=build_job_id,
                    input_version="1",
                    payload_json="{}",
                    result_json="{}",
                    user_id=user_id,
                    created_at=now,
                    updated_at=now,
                )
            )
            db.flush()
            db.add(
                Build(
                    job_id=build_job_id,
                    project_id=pid,
                    storage_backend="postgresql",
                    online_recall=True,
                    trigger_reason="test",
                    a_version="a_snap_empty",
                    b_version=None,
                    c_commit="empty_tree",
                    manifest="{}",
                    stage="published",
                    graph_total=0,
                    chunk_total=0,
                    graph_count=0,
                    chunk_count=0,
                    release_id=release_id,
                    published_digest="digest-role-race",
                )
            )
            db.flush()
            db.add(CurrentRelease(project_id=pid, release_id=release_id))
            from semantica_agent.modules.distillation import evidence_ledger as ledger_mod

            run = ledger_mod.create(
                db,
                user_id=user_id,
                task_id="task-role-race",
                target="有效订单",
                source="migration",
                frozen=frozen,
            )
            run.phase = "queued"
            submitted = job_usecases.submit_job_in_session(
                db,
                job_usecases.SubmitJobInput(
                    project_id=pid,
                    kind="synthesis",
                    dedupe_key=f"{run.run_id}:1",
                    input_version="1",
                    payload=dict(run_id=run.run_id, version=1),
                ),
                user_id=user_id,
            )
            rid, jid = run.run_id, submitted.job_id
            db.add(
                _sent_map_batch(
                    rid, "batch-role-race", token="token-role-race", request_id="req-role-race"
                )
            )
        job = claim_job(engine, jid)
        with factory() as db:
            run = db.get(Run, rid)
        key = (rid, "map", "batch-role-race")
        task_key = (run.project_id, run.task_id)
        ledger = Ledger(engine, run.project_id, run.task_id, rid, "attempt-role-race")
        receipt = (run.project_id, run.task_id, "req-role-race/model/1")
        locked = Event()
        release = Event()
        holder_pid: list[int] = []
        worker_pid: list[int] = []

        def hold_advisory():
            with factory.begin() as db:
                holder_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
                _acquire_budget_lock(db, task_key)
                locked.set()
                assert release.wait(timeout=15)

        def admit(db):
            worker_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            return synthesis_records.admit_registered_call(
                db,
                run=run,
                job=job,
                key=key,
                token="token-role-race",
                req_id="req-role-race",
                settings=settings,
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            holder = pool.submit(hold_advisory)
            assert locked.wait(timeout=5)
            worker = pool.submit(
                ledger.reserve, receipt[-1], calls=1, fail_version=run.version, admit=admit
            )
            try:
                _wait_until_blocked(
                    factory, holder_pid, "advisory", worker, "worker", worker_pid=worker_pid
                )
                with factory.begin() as db:
                    role = db.get(IamRole, role_id)
                    role.enabled = False
                    role.version += 1
            finally:
                release.set()
            holder.result(timeout=5)
            with pytest.raises(AppError) as error:
                worker.result(timeout=5)
        assert error.value.code == "IAM_PERMISSION_DENIED"
        with factory() as db:
            assert db.get(budget_ledger._Reservation, receipt) is None
            assert (
                budget_ledger.concept_failed_version(db, run.project_id, run.task_id, rid) is None
            )
            assert ledger.snapshot()["concept"]["requests"] == 0
    finally:
        engine.dispose()


@needs_pg
def test_lease_expiry_while_waiting_for_scope_row_lock_aborts_pg(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    factory = create_session_factory(engine)
    try:
        rid, jid = enqueue((engine, pg[0].app.state.settings, factory), task_id="lease-scope")
        job = claim_job(engine, jid)
        key = (rid, "map", "batch-scope")
        with factory.begin() as db:
            run = db.get(Run, rid)
            db.add(_sent_map_batch(rid, "batch-scope", token="token-scope", request_id="req-scope"))
        now = job.lease_until - timedelta(seconds=10)
        monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
        monkeypatch.setattr(synthesis_worker, "_utc_now", lambda: now)
        ledger = Ledger(engine, run.project_id, run.task_id, rid, "attempt-scope")
        receipt = (run.project_id, run.task_id, "req-scope/model/1")
        locked = Event()
        release = Event()
        holder_pid: list[int] = []
        worker_pid: list[int] = []

        def hold_scope_row():
            with factory.begin() as db:
                holder_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
                db.get(
                    budget_ledger._Scope,
                    (run.project_id, run.task_id, rid, ""),
                    with_for_update=True,
                )
                locked.set()
                assert release.wait(timeout=15)

        def admit(db):
            worker_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            return synthesis_records.admit_registered_call(
                db, run=run, job=job, key=key, token="token-scope", req_id="req-scope"
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            holder = pool.submit(hold_scope_row)
            assert locked.wait(timeout=5)
            worker = pool.submit(
                ledger.reserve, receipt[-1], calls=1, fail_version=run.version, admit=admit
            )
            try:
                _wait_until_blocked(
                    factory, holder_pid, "transactionid", worker, "worker", worker_pid=worker_pid
                )
                now = job.lease_until + timedelta(seconds=1)
            finally:
                release.set()
            holder.result(timeout=5)
            with pytest.raises(AppError) as error:
                worker.result(timeout=5)
        assert error.value.code == synthesis_worker.LEASE_LOST
        with factory() as db:
            assert db.get(budget_ledger._Reservation, receipt) is None
            assert ledger.snapshot()["concept"]["requests"] == 0
    finally:
        engine.dispose()


@needs_pg
def test_concept_budget_expiry_while_waiting_for_scope_row_lock_aborts_pg(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    factory = create_session_factory(engine)
    try:
        rid, jid = enqueue((engine, pg[0].app.state.settings, factory), task_id="budget-scope")
        job = claim_job(engine, jid)
        key = (rid, "map", "batch-budget-exp")
        with factory.begin() as db:
            run = db.get(Run, rid)
            db.add(
                _sent_map_batch(
                    rid, "batch-budget-exp", token="token-budget-exp", request_id="req-budget-exp"
                )
            )
        now = job.lease_until - timedelta(seconds=60)
        monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
        monkeypatch.setattr(synthesis_worker, "_utc_now", lambda: now)
        ledger = Ledger(
            engine,
            run.project_id,
            run.task_id,
            rid,
            "attempt-budget-exp",
            concept=Limits(10, 100, 100, 10, 2),
        )
        receipt = (run.project_id, run.task_id, "req-budget-exp/model/1")
        locked = Event()
        release = Event()
        holder_pid: list[int] = []
        worker_pid: list[int] = []

        def hold_scope_row():
            with factory.begin() as db:
                holder_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
                db.get(
                    budget_ledger._Scope,
                    (run.project_id, run.task_id, rid, ""),
                    with_for_update=True,
                )
                locked.set()
                assert release.wait(timeout=15)

        def admit(db):
            worker_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            return synthesis_records.admit_registered_call(
                db, run=run, job=job, key=key, token="token-budget-exp", req_id="req-budget-exp"
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            holder = pool.submit(hold_scope_row)
            assert locked.wait(timeout=5)
            worker = pool.submit(
                ledger.reserve, receipt[-1], calls=1, fail_version=run.version, admit=admit
            )
            try:
                _wait_until_blocked(
                    factory, holder_pid, "transactionid", worker, "worker", worker_pid=worker_pid
                )
                now = now + timedelta(seconds=15)
            finally:
                release.set()
            holder.result(timeout=5)
            with pytest.raises(TimeoutError):
                worker.result(timeout=5)
        with factory() as db:
            assert db.get(budget_ledger._Reservation, receipt) is None
            assert ledger.snapshot()["concept"]["requests"] == 0
            assert (
                budget_ledger.concept_failed_version(db, run.project_id, run.task_id, rid)
                == run.version
            )
    finally:
        engine.dispose()


@needs_pg
def test_blocked_heartbeat_cannot_revive_expired_lease_pg(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    factory = create_session_factory(engine)
    try:
        rid, jid = enqueue((engine, pg[0].app.state.settings, factory))
        job = claim_job(engine, jid)
        now = job.lease_until - timedelta(seconds=10)
        monkeypatch.setattr(job_usecases, "_utc_now", lambda value=None: value or now)
        locked = Event()
        release = Event()
        holder_pid: list[int] = []
        heartbeat_engine = create_db_engine(pg[2]("semantica_runtime"))
        heartbeat_pid: list[int] = []

        @event.listens_for(heartbeat_engine, "connect")
        def _record_hb_pid(dbapi_conn, _record):
            heartbeat_pid.append(dbapi_conn.info.backend_pid)

        def hold_job_row():
            with factory.begin() as db:
                holder_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
                db.get(BackgroundJob, jid, with_for_update=True)
                locked.set()
                assert release.wait(timeout=15)

        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                holder = pool.submit(hold_job_row)
                assert locked.wait(timeout=5)
                heartbeat = pool.submit(
                    job_usecases.renew_job_lease,
                    heartbeat_engine,
                    jid,
                    lease_token=job.lease_token,
                    attempt=job.attempt,
                    lease_seconds=240,
                )
                try:
                    _wait_until_blocked(
                        factory,
                        holder_pid,
                        "transactionid",
                        heartbeat,
                        "heartbeat",
                        worker_pid=heartbeat_pid,
                    )
                    now = job.lease_until + timedelta(seconds=10)
                finally:
                    release.set()
                holder.result(timeout=5)
                assert heartbeat.result(timeout=5) is False
        finally:
            heartbeat_engine.dispose()
        with factory() as db:
            persisted = db.get(BackgroundJob, jid)
            assert job_usecases._utc_now(persisted.lease_until) == job_usecases._utc_now(
                job.lease_until
            )
    finally:
        engine.dispose()


@needs_pg
def test_prolonged_budget_lock_releases_job_row_for_heartbeat_pg(pg, monkeypatch):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    factory = create_session_factory(engine)
    try:
        rid, jid = enqueue((engine, pg[0].app.state.settings, factory))
        job = claim_job(engine, jid)
        key = (rid, "map", "batch-lock-timeout")
        with factory.begin() as db:
            run = db.get(Run, rid)
            db.add(
                _sent_map_batch(
                    rid,
                    "batch-lock-timeout",
                    token="token-lock-timeout",
                    request_id="req-lock-timeout",
                )
            )
        task_key = (run.project_id, run.task_id)
        ledger = Ledger(engine, run.project_id, run.task_id, rid, "attempt-lock-timeout")
        receipt = (run.project_id, run.task_id, "req-lock-timeout/model/1")
        monkeypatch.setattr(budget_ledger, "_ADMIT_LOCK_TIMEOUT_MS", 150)
        monkeypatch.setattr(budget_ledger, "_ADMIT_MAX_ATTEMPTS", 25)
        monkeypatch.setattr(budget_ledger, "_ADMIT_RETRY_DELAY", 0.05)
        locked = Event()
        release = Event()
        holder_pid: list[int] = []
        worker_pid: list[int] = []

        def hold_advisory():
            with factory.begin() as db:
                holder_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
                _acquire_budget_lock(db, task_key)
                locked.set()
                assert release.wait(timeout=15)

        def admit(db):
            if not worker_pid:
                worker_pid.append(db.scalar(text("SELECT pg_backend_pid()")))
            return synthesis_records.admit_registered_call(
                db,
                run=run,
                job=job,
                key=key,
                token="token-lock-timeout",
                req_id="req-lock-timeout",
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            holder = pool.submit(hold_advisory)
            assert locked.wait(timeout=5)
            worker = pool.submit(
                ledger.reserve, receipt[-1], calls=1, fail_version=run.version, admit=admit
            )
            try:
                _wait_until_blocked(
                    factory, holder_pid, "advisory", worker, "worker", worker_pid=worker_pid
                )
                assert (
                    job_usecases.renew_job_lease(
                        engine,
                        jid,
                        lease_token=job.lease_token,
                        attempt=job.attempt,
                        lease_seconds=240,
                    )
                    is True
                )
                with factory() as db:
                    renewed = db.get(BackgroundJob, jid)
                    assert job_usecases._utc_now(renewed.lease_until) > job_usecases._utc_now(
                        job.lease_until
                    )
            finally:
                release.set()
            holder.result(timeout=5)
            assert worker.result(timeout=5) > 0
        with factory() as db:
            assert db.get(budget_ledger._Reservation, receipt) is not None
    finally:
        engine.dispose()


def test_each_investigation_has_its_own_deadline_in_a_shared_concept(engine, monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    ids = ("p", "task", "concept")
    first = Ledger(engine, *ids, "attempt", concept=Limits(100, 100, 100, 100, 1))
    first.reserve("api", calls=1)
    now += timedelta(seconds=89)
    resumed = Ledger(engine, *ids, "attempt")
    assert resumed.reserve("second", calls=1) == 1
    now += timedelta(seconds=1)
    with pytest.raises(TimeoutError):
        Ledger(engine, *ids, "attempt").reserve("third", calls=1)
    following = Ledger(engine, *ids, "next")
    assert following.left() == 10
    assert following.snapshot()["concept"]["unknown"] == 2
    assert following.snapshot()["attempt"]["unknown"] == 0
    now += timedelta(seconds=10)
    with pytest.raises(TimeoutError):
        following.left()
    assert Ledger(engine, "p", "task", "different", "attempt").left() == 90
