"""Durable S11 budget fences. No transaction spans a model or tool call."""

from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from math import isfinite
from threading import Event

import sqlalchemy as sa
from sqlalchemy import JSON, DateTime, ForeignKeyConstraint, Index, String, select, text
from sqlalchemy.exc import DBAPIError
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


_MAX_AMOUNT = 2**63 - 1
_ADMIT_LOCK_TIMEOUT_MS = 2000
_ADMIT_MAX_ATTEMPTS = 5
_ADMIT_RETRY_DELAY = 0.05


def _amounts(values: dict) -> None:
    if any(type(n) is not int or not 0 <= n <= _MAX_AMOUNT for n in values.values()):
        raise BudgetError("Invalid budget amount")


_TASK = Limits(86400, 64_000_000, 8_000_000, 10000, 16)
_CONCEPT = Limits(3600, 2_000_000, 1_024_000, 512, 4)
_ATTEMPT = Limits(90, 256_000, 32_000, 12, 4, rounds=4, batches=6)
_ATTEMPT_CEILING = replace(_ATTEMPT, seconds=900)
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


_SCOPE_KEY = sa.tuple_(_Scope.project_id, _Scope.task_id, _Scope.concept_id, _Scope.attempt_id)
_SCOPES = select(_Scope).where(_SCOPE_KEY.in_(sa.bindparam("keys")))
# Nonempty IDs give task, concept and attempt ranks (0,0), (1,0), (1,1).
_LOCK_SCOPES = (
    _SCOPES.order_by(_Scope.concept_id != "", _Scope.attempt_id != "")
    .with_for_update()
    .execution_options(populate_existing=True)
)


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
    updated = {key: scope.usage[key] + value for key, value in delta.items()}
    if any(not 0 <= value <= _MAX_AMOUNT for value in updated.values()):
        raise BudgetError("Invalid budget amount")
    scope.usage = {**scope.usage, **updated}


def _mark_failed_version(concept: _Scope, version: int) -> None:
    prior = concept.usage.get("failed_version")
    if prior is None or version > prior:
        concept.usage = {**concept.usage, "failed_version": version}


def _expire(db, task, now):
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


class ConcurrencyBusyError(BudgetError):
    pass


def concept_failed_version(db, project_id: str, task_id: str, concept_id: str) -> int | None:
    scope = db.get(_Scope, (project_id, task_id, concept_id, ""))
    return scope.usage.get("failed_version") if scope else None


def _budget_error(scopes, amounts) -> BudgetError | None:
    for scope in scopes:
        if scope.usage["overruns"]:
            return BudgetError("Prior reservation exceeded")
        if any(scope.usage[k] + n > scope.limits[k] for k, n in amounts.items()):
            return BudgetError("Budget exhausted")
    for scope in scopes:
        if scope.usage["in_flight"] >= scope.limits["concurrency"]:
            return ConcurrencyBusyError("Concurrency exhausted")
    return None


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
        with self._locked() as (db, now, _, _):
            defaults = _TASK, _CONCEPT, _ATTEMPT
            for key, row, configured, default in zip(
                self._keys, self._scopes(db), (task, concept, attempt), defaults, strict=True
            ):
                if configured is not None and default is _ATTEMPT:
                    ceiling = asdict(_ATTEMPT_CEILING)
                    configured = Limits(
                        **{k: min(v, ceiling[k]) for k, v in asdict(configured).items()}
                    )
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
    def _locked(self, *, before_lock=None, lock_scopes: bool = False):
        from semantica_agent.modules.documents.snapshots import (
            bind_preloaded_evidence,
            capture_preloaded_evidence,
        )

        preloaded = None
        preload = getattr(before_lock, "preload", None) if before_lock is not None else None
        if preload is not None:
            with self._factory() as pre_db:
                if pre_db.get_bind().dialect.name == "sqlite":
                    preload(pre_db)
                    preloaded = capture_preloaded_evidence(pre_db)
        attempts = _ADMIT_MAX_ATTEMPTS if before_lock is not None else 1
        retry_wait = Event()
        for attempt in range(attempts):
            yielded = False
            try:
                with self._factory.begin() as db:
                    sqlite = db.get_bind().dialect.name == "sqlite"
                    if sqlite:
                        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
                        bind_preloaded_evidence(db, preloaded)
                    recheck = before_lock(db) if before_lock is not None else None
                    bounded = not sqlite and before_lock is not None and _ADMIT_LOCK_TIMEOUT_MS > 0
                    if not sqlite:
                        if bounded:
                            db.execute(
                                text("SELECT set_config('lock_timeout', :timeout, true)"),
                                {"timeout": f"{_ADMIT_LOCK_TIMEOUT_MS}ms"},
                            )
                        db.execute(
                            text(
                                "SELECT pg_advisory_xact_lock("
                                "hashtext('s11-budget'), hashtext(:key))"
                            ),
                            {"key": repr(self._task)},
                        )
                    scopes = self._scopes(db, lock=True) if lock_scopes else None
                    if bounded:
                        db.execute(text("SELECT set_config('lock_timeout', '0', true)"))
                    now = _utc_now()
                    if recheck is not None:
                        recheck(now)
                    _expire(db, self._task, now)
                    yielded = True
                    # Keep the locked instances, including any unflushed expiry adjustments.
                    yield db, now, recheck, scopes
                    return
            except DBAPIError as exc:
                if (
                    not yielded
                    and before_lock is not None
                    and getattr(getattr(exc, "orig", None), "sqlstate", None) == "55P03"
                ):
                    if attempt + 1 < attempts:
                        retry_wait.wait(_ADMIT_RETRY_DELAY)
                        continue
                    raise TimeoutError("Budget lock wait exceeded") from exc
                raise

    def void_unsent(self, request_id: str, *, fail_version: int | None = None) -> None:
        """Release an unsent reservation before dispatch without recording unknown usage."""
        self._void_unsent(request_id, fail_version=fail_version)

    def _void_unsent(self, request_id: str, *, fail_version: int | None = None) -> None:
        with self._locked(lock_scopes=True) as (db, _, _, scopes):
            entry = db.get(_Reservation, (*self._task, _id(request_id)))
            if (
                entry is not None
                and (entry.concept_id, entry.attempt_id) == self._keys[-1][2:]
                and entry.status in ("reserved", "unknown")
            ):
                reverse = {k: -entry.reserved[k] for k in _USAGE}
                for scope in scopes:
                    _charge(
                        scope,
                        **reverse,
                        requests=-1,
                        in_flight=-int(entry.status == "reserved"),
                        unknown=-int(entry.status == "unknown"),
                    )
                db.delete(entry)
            if fail_version is not None:
                _mark_failed_version(scopes[1], fail_version)

    def left(self) -> float:
        with self._locked() as (db, now, _, _):
            return _remaining(self._scopes(db), now)

    def _scopes(self, db, *, lock: bool = False) -> list[_Scope]:
        rows = db.scalars(_LOCK_SCOPES if lock else _SCOPES, {"keys": self._keys})
        found = {(row.concept_id, row.attempt_id): row for row in rows}
        return [found.get(key[2:]) for key in self._keys]

    def fail_version(self, version: int) -> None:
        with self._locked() as (db, _, _, _):
            _mark_failed_version(self._scopes(db)[1], version)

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
        fail_version: int | None = None,
        admit=None,
        wait_concurrency: bool = False,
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
        req_timeout = timeout
        wait_event = Event()
        delay = _ADMIT_RETRY_DELAY
        waited = False
        check_policy = getattr(admit, "check_policy", None)
        while True:
            if waited and check_policy is not None:
                check_policy()
            failed_error: BudgetError | TimeoutError | None = None
            concurrency_busy: ConcurrencyBusyError | None = None
            expires_at: datetime | None = None
            lease_until: datetime | None = None
            on_lease_lost = None
            attempt_timeout = req_timeout
            with self._locked(before_lock=admit, lock_scopes=True) as (db, now, recheck, scopes):
                lease_until = getattr(recheck, "lease_until", None)
                on_lease_lost = getattr(recheck, "on_lease_lost", None)
                concept = scopes[1]
                if fail_version is not None and concept.usage.get("failed_version") == fail_version:
                    failed_error = BudgetError("Budget exhausted")
                else:
                    try:
                        attempt_timeout = min(req_timeout, _remaining(scopes, now))
                    except TimeoutError as exc:
                        failed_error = exc
                    else:
                        if db.get(_Reservation, (*self._task, _id(request_id))):
                            raise BudgetError("Request already reserved")
                        failed_error = _budget_error(scopes, amounts)
                if isinstance(failed_error, ConcurrencyBusyError):
                    concurrency_busy = failed_error
                    failed_error = None
                elif failed_error is not None:
                    if fail_version is None:
                        raise failed_error
                    _mark_failed_version(concept, fail_version)
                else:
                    expires_at = now + timedelta(seconds=attempt_timeout)
                    sp = db.begin_nested()
                    for scope in scopes:
                        _charge(scope, **amounts, in_flight=1, requests=1)
                    db.add(
                        _Reservation(
                            **dict(zip(_KEYS, self._keys[-1], strict=True)),
                            request_id=request_id,
                            status="reserved",
                            reserved=amounts,
                            created_at=now,
                            expires_at=expires_at,
                        )
                    )
                    db.flush()
                    if recheck is not None:
                        recheck(_utc_now())
                    commit_now = _utc_now()
                    try:
                        remaining_budget = _remaining(scopes, commit_now)
                    except TimeoutError as exc:
                        failed_error = exc
                    else:
                        remaining_res = (expires_at - commit_now).total_seconds()
                        if remaining_res <= 0:
                            failed_error = TimeoutError("Investigation deadline exceeded")
                        else:
                            attempt_timeout = min(attempt_timeout, remaining_budget, remaining_res)
                    if failed_error is not None:
                        sp.rollback()
                        if fail_version is None:
                            raise failed_error
                        concept = self._scopes(db, lock=True)[1]
                        _mark_failed_version(concept, fail_version)
                    else:
                        sp.commit()
            if concurrency_busy is not None:
                if not wait_concurrency:
                    raise concurrency_busy
                now_after = _utc_now()
                if lease_until is not None and lease_until <= now_after:
                    raise on_lease_lost()
                remaining_wait = (
                    min(attempt_timeout, (lease_until - now_after).total_seconds())
                    if lease_until is not None
                    else attempt_timeout
                )
                if remaining_wait <= 0:
                    raise TimeoutError("Investigation deadline exceeded")
                wait_event.wait(min(delay, remaining_wait))
                delay = min(delay * 2, 0.5)
                waited = True
                continue
            if failed_error is not None:
                raise failed_error
            break
        post_now = _utc_now()
        if lease_until is not None and lease_until <= post_now:
            self._void_unsent(request_id)
            raise on_lease_lost()
        remaining_post = (expires_at - post_now).total_seconds()
        attempt_timeout = min(attempt_timeout, remaining_post)
        if attempt_timeout <= 0:
            self._void_unsent(request_id, fail_version=fail_version)
            raise TimeoutError("Investigation deadline exceeded")
        return float(attempt_timeout)

    def settle(
        self,
        request_id: str,
        *,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        fail_version: int | None = None,
        allow_partial_overrun: bool = False,
        force_overrun: bool = False,
    ) -> None:
        """Release concurrency. Missing usage keeps the full debit until reconciliation."""
        actual = None
        partial = False
        if input_tokens is not None or output_tokens is not None:
            if (allow_partial_overrun or force_overrun) and (
                input_tokens is None or output_tokens is None
            ):
                actual = {
                    k: v
                    for k, v in (
                        ("input_tokens", input_tokens),
                        ("output_tokens", output_tokens),
                    )
                    if v is not None
                }
                partial = True
            else:
                actual = dict(input_tokens=input_tokens, output_tokens=output_tokens)
            _amounts(actual)
        with self._locked() as (db, now, _, _):
            entry = db.get(_Reservation, (*self._task, _id(request_id)))
            if entry is None or (entry.concept_id, entry.attempt_id) != self._keys[-1][2:]:
                raise BudgetError("Reservation unavailable")
            scopes = self._scopes(db)
            if fail_version is not None:
                _mark_failed_version(scopes[1], fail_version)
            prior_actual = entry.actual or {}
            prior_tokens = {
                k: v for k, v in prior_actual.items() if k in ("input_tokens", "output_tokens")
            }
            prior_overrun = bool(prior_actual.get("overrun")) or any(
                value > entry.reserved[k] for k, value in prior_tokens.items()
            )
            effective_actual = dict(actual) if actual is not None else None
            effective_force = force_overrun
            if effective_actual and entry.status != "settled":
                overflowed = False
                for k in list(effective_actual):
                    delta = effective_actual[k] - prior_tokens.get(k, entry.reserved[k])
                    if any(scope.usage[k] + delta > _MAX_AMOUNT for scope in scopes):
                        del effective_actual[k]
                        effective_force = True
                        overflowed = True
                if overflowed:
                    for k in list(effective_actual):
                        if effective_actual[k] <= entry.reserved[k]:
                            del effective_actual[k]
                if not effective_actual:
                    effective_actual = None
            token_overrun = any(
                value > entry.reserved[k] for k, value in (effective_actual or {}).items()
            )
            overrun = effective_force or token_overrun
            if partial and not overrun:
                raise BudgetError("Invalid budget amount")
            if entry.status == "unknown" and effective_actual is None and not effective_force:
                return
            keep_unknown = effective_actual is None or partial or effective_force
            preserve_marker = effective_force or bool(prior_actual.get("overrun"))
            stored_actual = (
                {**(effective_actual or {}), "overrun": True}
                if preserve_marker
                else effective_actual
            )
            if entry.status == "unknown" and (partial or effective_force) and prior_actual:
                if prior_actual != stored_actual:
                    raise BudgetError("Conflicting settlement")
                already_settled = True
            elif entry.status == "settled":
                if partial or effective_force:
                    if any(prior_tokens.get(k) != v for k, v in (effective_actual or {}).items()):
                        raise BudgetError("Conflicting settlement")
                elif prior_tokens != effective_actual:
                    raise BudgetError("Conflicting settlement")
                already_settled = True
            else:
                already_settled = False
            if not already_settled:
                if (
                    entry.status == "unknown"
                    and effective_actual is not None
                    and not partial
                    and not effective_force
                    and prior_actual
                ):
                    if any(effective_actual.get(k) != v for k, v in prior_tokens.items()):
                        raise BudgetError("Conflicting settlement")
                for scope in scopes:
                    _charge(
                        scope,
                        overruns=int(overrun and not prior_overrun),
                        in_flight=-int(entry.status == "reserved"),
                        unknown=int(keep_unknown) - int(entry.status == "unknown"),
                        **{
                            k: n - prior_tokens.get(k, entry.reserved[k])
                            for k, n in (effective_actual or {}).items()
                        },
                    )
                entry.status = "unknown" if keep_unknown else "settled"
                entry.actual = stored_actual
                entry.settled_at = now

        if overrun or prior_overrun:
            raise BudgetError("Reservation exceeded")

    def snapshot(self) -> dict:
        with self._locked() as (db, now, _, _):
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
