"""Durable S16 reservations, including restarts and concurrent workers."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from test_postgres_projects import pg as pg
from test_postgres_projects import pytestmark as needs_pg

from semantica_agent.db.engine import create_db_engine
from semantica_agent.modules.distillation import budget_ledger
from semantica_agent.modules.distillation.budget_ledger import Ledger, Limits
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
        ledger.settle("req", input_tokens=11, output_tokens=2)
    assert ledger.snapshot()["task"]["input_tokens"] == 11
    with pytest.raises(BudgetError):
        Ledger(engine, "p", "t", "d", "b").reserve("again", calls=1)


def _race(engine):
    barrier = Barrier(8)

    def compete(n):
        barrier.wait()
        ledger = Ledger(engine, "p", "race", str(n), "a", task=Limits(120, 100, 100, 10, 2))
        try:
            ledger.reserve(str(n), calls=1, input_tokens=40)
            return n, ledger
        except BudgetError:
            return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        winners = list(filter(None, pool.map(compete, range(8))))
        assert len(winners) == 2
        n, ledger = winners[0]
        other = Ledger(engine, "p", "race", "other", "a")
        with pytest.raises(BudgetError):
            other.reserve("other", calls=1)
        list(pool.map(lambda _: ledger.settle(str(n), input_tokens=35, output_tokens=0), range(5)))
    with pytest.raises(BudgetError):
        other.reserve("other", calls=1, input_tokens=26)
    other.reserve("other", calls=1, input_tokens=25)
    usage = ledger.snapshot()["task"]
    assert (usage["input_tokens"], usage["in_flight"], usage["requests"]) == (100, 2, 3)


def test_concurrent_task_budget(engine):
    _race(engine)


@needs_pg
def test_concurrent_task_budget_pg(pg):
    engine = create_db_engine(pg[2]("semantica_runtime"))
    try:
        _race(engine)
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
