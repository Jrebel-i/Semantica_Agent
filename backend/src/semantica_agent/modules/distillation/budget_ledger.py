"""Durable S11 budget fences. No transaction spans a model or tool call."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from math import isfinite

from sqlalchemy import JSON, DateTime, ForeignKeyConstraint, Index, String, select, text
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.request_budget import BudgetError


@dataclass(frozen=True)
class Limits:
    seconds: int
    input_tokens: int
    output_tokens: int
    calls: int
    concurrency: int
    rounds: int = 10000
    batches: int = 10000

    def __post_init__(self):
        _amounts(asdict(self))
        if not self.seconds or not self.concurrency:
            raise BudgetError("Invalid budget limits")


def _amounts(values: dict) -> None:
    if any(type(n) is not int or not 0 <= n < 2**63 for n in values.values()):
        raise BudgetError("Invalid budget amount")


_TASK = Limits(86400, 64_000_000, 8_000_000, 10000, 4)
_CONCEPT = Limits(3600, 2_000_000, 256_000, 512, 2)
_ATTEMPT = Limits(90, 256_000, 32_000, 12, 4, rounds=4, batches=6)
_USAGE = ("input_tokens", "output_tokens", "rounds", "calls", "batches")
_KEYS = ("project_id", "task_id", "concept_id", "attempt_id")


class _Scope(Base):
    __tablename__ = "distillation_budgets"
    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    concept_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    attempt_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    limits: Mapped[dict] = mapped_column(JSON)
    usage: Mapped[dict] = mapped_column(JSON)


class _Reservation(Base):
    __tablename__ = "distillation_reservations"
    __table_args__ = (
        ForeignKeyConstraint(_KEYS, ["distillation_budgets." + k for k in _KEYS]),
        Index("ix_budget_expiry", "project_id", "task_id", "status", "expires_at"),
    )
    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    task_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    concept_id: Mapped[str] = mapped_column(String(128))
    attempt_id: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))
    reserved: Mapped[dict] = mapped_column(JSON)
    actual: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    settled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


def _id(value: str, size: int = 128) -> str:
    if (
        not isinstance(value, str)
        or not 0 < len(value) <= size
        or value.strip() != value
        or not value.isprintable()
    ):
        raise BudgetError("Invalid budget identity")
    return value


def _keys(project, task, concept, attempt):
    return (
        (project, task, "", ""),
        (project, task, concept, ""),
        (project, task, concept, attempt),
    )


def _charge(scope: _Scope, **delta: int) -> None:
    scope.usage = {**scope.usage, **{key: scope.usage[key] + value for key, value in delta.items()}}


def _expire(db, task, now):
    # Expiry frees concurrency only. Debits remain until usage is known.
    stmt = (
        select(_Reservation)
        .filter_by(project_id=task[0], task_id=task[1], status="reserved")
        .where(_Reservation.expires_at <= now)
    )
    for entry in db.scalars(stmt):
        for key in _keys(*task, entry.concept_id, entry.attempt_id):
            _charge(db.get(_Scope, key), in_flight=-1, unknown=1)
        entry.status = "unknown"
        entry.settled_at = now


def _remaining(scopes: list[_Scope], now: datetime) -> float:
    elapsed = [(now - _as_utc(scope.started_at)).total_seconds() for scope in scopes]
    left = min(scope.limits["seconds"] - used for scope, used in zip(scopes, elapsed, strict=True))
    if min(elapsed) < 0 or left <= 0:
        raise TimeoutError("Investigation deadline exceeded")
    return left


class Ledger:
    """Callers supply stable server identities across job leases and retries."""

    def __init__(
        self,
        engine,
        project_id: str,
        task_id: str,
        concept_id: str,
        attempt_id: str,
        *,
        task: Limits | None = None,
        concept: Limits | None = None,
        attempt: Limits | None = None,
    ):
        self._factory = create_session_factory(engine)
        self._keys = _keys(_id(project_id, 64), _id(task_id), _id(concept_id), _id(attempt_id))
        self._task = self._keys[0][:2]
        with self._locked() as (db, now):
            for key, configured, default in zip(
                self._keys, (task, concept, attempt), (_TASK, _CONCEPT, _ATTEMPT), strict=True
            ):
                if configured is not None and default is _ATTEMPT:
                    ceiling = asdict(default)
                    configured = Limits(
                        **{k: min(v, ceiling[k]) for k, v in asdict(configured).items()}
                    )
                row = db.get(_Scope, key)
                if row is None:
                    db.add(
                        _Scope(
                            **dict(zip(_KEYS, key, strict=True)),
                            started_at=now,
                            limits=asdict(configured or default),
                            usage=dict.fromkeys(
                                (*_USAGE, "in_flight", "unknown", "requests", "overruns"), 0
                            ),
                        )
                    )
                elif configured is not None and row.limits != asdict(configured):
                    raise BudgetError("Budget limits already frozen")

    @contextmanager
    def _locked(self):
        with self._factory.begin() as db:
            # Lock the task even on first allocation, before any scope rows exist.
            if db.get_bind().dialect.name == "sqlite":
                db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            else:
                db.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext('s11-budget'), hashtext(:key))"),
                    {"key": repr(self._task)},
                )
            now = _utc_now()
            _expire(db, self._task, now)
            yield db, now

    def left(self) -> float:
        with self._locked() as (db, now):
            return _remaining(self._scopes(db), now)

    def _scopes(self, db) -> list[_Scope]:
        return [db.get(_Scope, key) for key in self._keys]

    def reserve(
        self,
        request_id: str,
        *,
        input_tokens: int = 0,
        output_tokens: int = 0,
        rounds: int = 0,
        calls: int = 0,
        batches: int = 0,
        timeout: float = 30,
    ) -> float:
        """Commit all three debits before dispatch and return the bounded call timeout."""
        amounts = dict(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            rounds=rounds,
            calls=calls,
            batches=batches,
        )
        _amounts(amounts)
        if not (rounds or calls or batches):
            raise BudgetError("Missing work unit")
        if type(timeout) not in (float, int) or not 0 < timeout <= 2**63 or not isfinite(timeout):
            raise BudgetError("Invalid timeout")
        with self._locked() as (db, now):
            scopes = self._scopes(db)
            timeout = min(timeout, _remaining(scopes, now))
            if db.get(_Reservation, (*self._task, _id(request_id))):
                raise BudgetError("Request already reserved")
            for scope in scopes:
                if scope.usage["overruns"]:
                    raise BudgetError("Prior reservation exceeded")
                if scope.usage["in_flight"] >= scope.limits["concurrency"]:
                    raise BudgetError("Concurrency exhausted")
                if any(scope.usage[k] + n > scope.limits[k] for k, n in amounts.items()):
                    raise BudgetError("Budget exhausted")
                _charge(scope, **amounts, in_flight=1, requests=1)
            db.add(
                _Reservation(
                    **dict(zip(_KEYS, self._keys[-1], strict=True)),
                    request_id=request_id,
                    status="reserved",
                    reserved=amounts,
                    created_at=now,
                    expires_at=now + timedelta(seconds=timeout),
                )
            )
        return float(timeout)

    def settle(
        self, request_id: str, *, input_tokens: int | None = None, output_tokens: int | None = None
    ) -> None:
        """Release concurrency. Missing usage keeps the full debit until reconciliation."""
        actual = None
        if input_tokens is not None or output_tokens is not None:
            actual = dict(input_tokens=input_tokens, output_tokens=output_tokens)
            _amounts(actual)
        with self._locked() as (db, now):
            entry = db.get(_Reservation, (*self._task, _id(request_id)))
            if entry is None or (entry.concept_id, entry.attempt_id) != self._keys[-1][2:]:
                raise BudgetError("Reservation unavailable")
            overrun = any(value > entry.reserved[k] for k, value in (actual or {}).items())
            if entry.status == "unknown" and actual is None:
                return
            if entry.status == "settled":
                if entry.actual != actual:
                    raise BudgetError("Conflicting settlement")
                if overrun:
                    raise BudgetError("Reservation exceeded")
                return
            for scope in self._scopes(db):
                _charge(
                    scope,
                    overruns=int(overrun),
                    in_flight=-int(entry.status == "reserved"),
                    unknown=int(actual is None) - int(entry.status == "unknown"),
                    **{k: n - entry.reserved[k] for k, n in (actual or {}).items()},
                )
            entry.status = "unknown" if actual is None else "settled"
            entry.actual = actual
            entry.settled_at = now

        # Never roll back the actual debit when reporting a provider overrun.
        if overrun:
            raise BudgetError("Reservation exceeded")

    def snapshot(self) -> dict:
        with self._locked() as (db, now):
            return {
                name: dict(
                    **scope.usage,
                    limits=scope.limits,
                    elapsed_ms=int((now - _as_utc(scope.started_at)).total_seconds() * 1000),
                )
                for name, scope in zip(
                    ("task", "concept", "attempt"), self._scopes(db), strict=True
                )
            }
