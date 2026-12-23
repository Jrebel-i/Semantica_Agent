"""S16 durable operations and the last trusted result of each immutable model input."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint, select, text
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.request_budget import BudgetError

from . import budget_ledger, semantic_extract, semantic_reduce
from .evidence_identity import Rule, parse_statement
from .evidence_ledger import Run, invalid
from .evidence_sources import reauthorize
from .semantic_batches import (
    InvalidResponse,
    PreDispatchError,
    ResponseBudgetError,
    encoded,
    request_id,
)


class Operation(Base):
    __tablename__ = "distillation_synthesis_operations"
    __table_args__ = (UniqueConstraint("run_id", "user_id", "key"),)
    id: Mapped[str] = mapped_column(String(32), primary_key=True, default=lambda: uuid4().hex)
    run_id: Mapped[str] = mapped_column(ForeignKey("distillation_synthesis_runs.run_id"))
    user_id: Mapped[str] = mapped_column(String(64))
    action: Mapped[str] = mapped_column(String(32))
    key: Mapped[str] = mapped_column(String(128))
    expected_version: Mapped[int]
    retry_uncertain: Mapped[bool] = mapped_column(default=False)
    result: Mapped[dict] = mapped_column(JSON)


class BatchRecord(Base):
    __tablename__ = "distillation_map_batches"
    run_id: Mapped[str] = mapped_column(
        ForeignKey("distillation_synthesis_runs.run_id"), primary_key=True
    )
    stage: Mapped[str] = mapped_column(String(16), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    ordinal: Mapped[int]
    inputs: Mapped[list] = mapped_column(JSON)
    state: Mapped[str] = mapped_column(String(16))
    result: Mapped[dict] = mapped_column(JSON, default=dict)
    checksum: Mapped[str] = mapped_column(String(64), default="")
    group_digest: Mapped[str] = mapped_column(String(64), default="", server_default="")
    candidate_digest: Mapped[str] = mapped_column(String(64), default="", server_default="")
    protocol_version: Mapped[str] = mapped_column(
        String(32), default="legacy", server_default="legacy"
    )
    role: Mapped[str] = mapped_column(String(32), default="", server_default="")
    repair_round: Mapped[int] = mapped_column(default=0, server_default="0")
    request_ids: Mapped[list[str]] = mapped_column(JSON, default=list, server_default="[]")
    attempts: Mapped[list] = mapped_column(JSON, default=list)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)


def uncertain(receipts=()):
    return AppError(
        status_code=409,
        code="SYNTHESIS_USAGE_UNCERTAIN",
        data={"unconfirmed_request_ids": [key for key, _ in receipts]} if receipts else None,
        message="有请求未确认落盘，请先核对网关用量。重试可能重复计费",
    )


def has_sent_batches(db, run_id: str) -> bool:
    return (
        db.scalar(select(BatchRecord.digest).filter_by(run_id=run_id, state="sent").limit(1))
        is not None
    )


def budget_failure_kind(db, run: Run) -> str | None:
    version = run.version
    failures = db.execute(
        select(BatchRecord.attempts, BatchRecord.usage).where(
            BatchRecord.run_id == run.run_id,
            BatchRecord.state.in_(("rejected", "retry")),
        )
    )
    kind = None
    for attempts, usage in failures:
        if any(a.get("budget_error") and a.get("version") == version for a in attempts):
            return "response"
        if (usage or {}).get("pre_dispatch_budget_version") == version:
            kind = "pre_dispatch"
    if budget_ledger.concept_failed_version(db, run.project_id, run.task_id, run.run_id) == version:
        return "pre_dispatch"
    return kind


def _raise_budget_failure(kind: str) -> None:
    if kind == "response":
        raise ResponseBudgetError("模型响应超过配置的字节上限")
    raise PreDispatchError("预检或预算预留不足")


def _is_provably_unsent(record: BatchRecord, receipt_ids: set[str]) -> bool:
    return bool(
        record.attempts
        and record.attempts[-1].get("fenced_dispatch") is True
        and record.request_ids
        and receipt_ids.isdisjoint(record.request_ids)
    )


def _sent_receipts(db, run: Run, records):
    from .budget_ledger import _Reservation

    for row in records:
        keys = row.request_ids
        if not keys and row.attempts:
            token = row.attempts[-1]["request"]
            stages = ("map", "verify") if row.stage == "map" else (row.stage,)
            keys = [request_id(run.run_id, token, stage) for stage in stages]
        for key in keys:
            receipt = db.get(_Reservation, (run.project_id, run.task_id, f"{key}/model/1"))
            if receipt:
                yield key, receipt.status


def _refresh_iam(db) -> None:
    from semantica_agent.modules.iam.models import IamRole, IamUser
    from semantica_agent.modules.projects.models import ProjectMember

    for obj in list(db.identity_map.values()):
        if isinstance(obj, (IamRole, IamUser, ProjectMember)):
            db.expire(obj)


def uncertain_summary(db, run: Run) -> tuple[int, list[str]]:
    records = list(db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, state="sent")))
    request_ids = [key for key, _ in _sent_receipts(db, run, records)]
    receipt_ids = set(request_ids)
    uncertain = sum(not _is_provably_unsent(record, receipt_ids) for record in records)
    return uncertain, request_ids


def preload_registered_call(db, *, run) -> None:
    from .synthesis_locks import prepare

    prior = db.scalar(select(Run).filter_by(run_id=run.run_id, project_id=run.project_id))
    if prior is None:
        return
    ids = {prior.proposal_id} if prior.proposal_id else set()
    prepare(db, prior.project_id, ids)


def call_admitter(*, run, job, key, token, req_id, settings=None):
    def admit(db):
        return admit_registered_call(
            db,
            run=run,
            job=job,
            key=key,
            token=token,
            req_id=req_id,
            settings=settings,
        )

    if settings is not None:
        admit.preload = lambda db: preload_registered_call(db, run=run)
    return admit


def admit_registered_call(db, *, run, job, key, token, req_id, settings=None):
    from semantica_agent.modules.documents.snapshots import has_preloaded_evidence

    from .synthesis_locks import lock_run
    from .synthesis_worker import _lost, require_active_lease

    already_preloaded = has_preloaded_evidence(db, run.project_id)
    live_run = lock_run(
        db, run.run_id, pid=run.project_id, preflight=settings is not None and not already_preloaded
    )
    if (
        live_run is None
        or live_run.version != run.version
        or (job is not None and live_run.phase != "queued")
    ):
        raise _lost() if job else invalid()
    lease_row = require_active_lease(db, job, live_run)[0] if job is not None else None
    user_id = (job.user_id if job else live_run.user_id) if settings is not None else None
    if settings is not None:
        reauthorize(db, user_id=user_id, frozen=live_run.frozen, settings=settings)
        verify_run_origin(db, live_run, user_id)
    rec = (
        db.get(BatchRecord, key, with_for_update=True, populate_existing=True)
        if key is not None
        else None
    )
    if (
        rec is None
        or rec.state != "sent"
        or not rec.attempts
        or rec.attempts[-1].get("request") != token
        or req_id not in (rec.request_ids or [])
    ):
        raise _lost() if job else invalid()
    kind = budget_failure_kind(db, live_run)
    if kind is not None:
        _raise_budget_failure(kind)
    if lease_row is None and settings is None:
        return None

    def recheck(now):
        if lease_row is not None and (
            not lease_row.lease_until or _as_utc(lease_row.lease_until) <= now
        ):
            raise _lost()
        if settings is not None:
            _refresh_iam(db)
            reauthorize(db, user_id=user_id, frozen=live_run.frozen, settings=settings)
            if lease_row is not None and (
                not lease_row.lease_until
                or _as_utc(lease_row.lease_until) <= budget_ledger._utc_now()
            ):
                raise _lost()

    recheck.lease_until = (
        _as_utc(lease_row.lease_until)
        if lease_row is not None and lease_row.lease_until is not None
        else None
    )
    recheck.on_lease_lost = _lost
    return recheck


def pending_requests(db, run):
    rows = db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, state="sent"))
    yield from _sent_receipts(db, run, rows)


def reconcile(db, run, *, ack, bounded: bool = False):
    task_key = (run.project_id, run.task_id)
    if db.get_bind().dialect.name != "sqlite":
        use_timeout = bounded and budget_ledger._ADMIT_LOCK_TIMEOUT_MS > 0
        if use_timeout:
            db.execute(
                text("SELECT set_config('lock_timeout', :timeout, true)"),
                {"timeout": f"{budget_ledger._ADMIT_LOCK_TIMEOUT_MS}ms"},
            )
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('s11-budget'), hashtext(:key))"),
            {"key": repr(task_key)},
        )
        if use_timeout:
            db.execute(text("SELECT set_config('lock_timeout', '0', true)"))
    budget_ledger._expire(db, task_key, _utc_now())
    receipts = list(pending_requests(db, run))
    if any(status == "reserved" for _, status in receipts):
        raise uncertain(receipts)
    records = db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, state="sent"))
    receipt_ids = {key for key, _ in receipts}
    for record in records:
        if _is_provably_unsent(record, receipt_ids):
            record.attempts = record.attempts[:-1]
            record.request_ids = []
            record.state = "rejected" if _version_attempts(record, run) else "retry"
            continue
        if not ack:
            raise uncertain(receipts)
        record.state = "retry"
        if record.attempts:
            record.attempts = [
                *record.attempts[:-1],
                {**record.attempts[-1], "reconciled": True},
            ]
    db.flush()


def digest(value):
    return sha256(encoded(value)).hexdigest()


def configuration(models, *, policy=None):
    config = dict(
        models=[
            dict(
                model=m.model,
                version=m.version,
                budget=m.window.version,
                **({"disable_thinking": True} if getattr(m, "disable_thinking", False) else {}),
            )
            for m in models
        ],
        prompt=digest([semantic_extract.MAP_SYSTEM, semantic_reduce._SYSTEM]),
        rules="semantic-v9",
        schema=digest(
            [semantic_extract.BatchSemanticExtract.model_json_schema(), Rule.model_json_schema()]
        ),
    )
    if policy and policy.protocol_version == "semantic_v2":
        from . import semantic_verify

        config.update(
            rules=semantic_verify.RULES_V2,
            protocol=semantic_verify.PROTOCOL_V2,
            policy_digest=policy.policy_digest,
            prompt=digest(semantic_verify.PROMPTS),
            schema=digest([schema.model_json_schema() for schema in semantic_verify.SCHEMAS]),
        )
    return config


def authorize(db, run, settings, job):
    if job:
        from .synthesis_worker import _lease_seconds, guard

        guard(db, job, run, lease_seconds=_lease_seconds(settings))
    user_id = job.user_id if job else run.user_id
    reauthorize(db, user_id=user_id, frozen=run.frozen, settings=settings)
    verify_run_origin(db, run, user_id)
    return user_id


def verify_run_origin(db, run, user_id, *, latest=False):
    if run.source != "migration":
        from .models import DistillationProposal
        from .regeneration_sources import verify_link

        proposal = db.get(DistillationProposal, run.proposal_id)
        if (
            not proposal
            or proposal.project_id != run.project_id
            or proposal.source != run.source
            or proposal.current_revision != run.revision
        ):
            raise invalid()
        verify_link(
            db, proposal, run.frozen, user_id, provenance_only=latest or bool(run.previous_id)
        )


def _version_attempts(row, run):
    return sum(
        1 for a in row.attempts if a.get("version") == run.version and not a.get("reconciled")
    )


class _ParallelPauseDefer(Exception):
    pass


class _ParallelValidationFailure(Exception):
    def __init__(self, original):
        super().__init__(original)
        self.original = original


class Journal:
    """Reconcile missing receipts before retrying a model request."""

    def __init__(self, calls, job):
        self.factory = create_session_factory(calls.engine)
        self.calls = calls
        self.job = job
        self.config = configuration(calls.models, policy=calls.policy)
        self.remaining = calls.settings.synthesis_map_batches_per_job
        self.progressed = False
        self.active = None
        self.ordinal = 0
        from threading import Event

        from sqlalchemy.exc import DBAPIError

        attempts = budget_ledger._ADMIT_MAX_ATTEMPTS if job is not None else 1
        retry_wait = Event()
        for attempt in range(attempts):
            try:
                with self.factory.begin() as db:
                    run = self.lock(db)
                    reconcile(db, run, ack=False, bounded=job is not None)
                    self._budget_failed = budget_failure_kind(db, run)
                    run.config = self.config
                    calls.usage = run.usage
                    if job:
                        rows = db.execute(
                            select(BatchRecord.stage, BatchRecord.attempts).filter_by(
                                run_id=run.run_id
                            )
                        )
                        self.remaining -= sum(
                            a["job"] == job.job_id and a.get("count_map_batch", stage == "map")
                            for stage, attempts in rows
                            for a in attempts
                        )
                    break
            except DBAPIError as exc:
                if (
                    job is not None
                    and getattr(getattr(exc, "orig", None), "sqlstate", None) == "55P03"
                ):
                    if attempt + 1 < attempts:
                        retry_wait.wait(budget_ledger._ADMIT_RETRY_DELAY)
                        continue
                    raise TimeoutError("Budget lock wait exceeded") from exc
                raise

    def lock(self, db):
        expected = self.calls.run
        from semantica_agent.modules.documents.snapshots import (
            bind_preloaded_evidence,
            capture_preloaded_evidence,
            has_preloaded_evidence,
        )

        from .synthesis_locks import lock_run

        already_preloaded = has_preloaded_evidence(db, expected.project_id)
        if db.get_bind().dialect.name == "sqlite" and not already_preloaded:
            with self.factory() as pre_db:
                preload_registered_call(pre_db, run=expected)
                preloaded = capture_preloaded_evidence(pre_db)
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
            bind_preloaded_evidence(db, preloaded)
            already_preloaded = preloaded is not None
        run = lock_run(db, expected.run_id, preflight=not already_preloaded)
        if not run or run.version != expected.version or run.phase != expected.phase:
            raise invalid()
        authorize(db, run, self.calls.settings, self.job)
        if run.config and run.config != self.config:
            raise BudgetError("执行配置已过期，请重新分析")
        return run

    def begin(self, stage, requests, inputs):
        key = (
            self.calls.run.run_id,
            stage,
            digest([self.calls.run.frozen, self.config, [sha256(r).hexdigest() for r in requests]]),
        )
        stages = ("map", "verify") if stage == "map" else (stage,)
        token = uuid4().hex
        ids = [request_id(key[0], token, s) for s in stages]
        cached, _ = self._begin(key, inputs, token, ids, stage == "map")
        if cached is None:
            self.active = (key, token)
            self.calls.token = token
            self.calls.active_key = key
            self.calls.dispatched = False
        return cached

    def _begin(
        self,
        key,
        inputs,
        token,
        ids,
        count_map_batch,
        *,
        validation_retry=False,
        retry_error=None,
        _parallel=False,
        **metadata,
    ):
        stage = key[1]
        with self.factory.begin() as db:
            run = self.lock(db)
            self.ordinal += 1
            row = db.get(BatchRecord, key)
            if not row and run.previous_id:
                parent = db.get(Run, run.previous_id)
                if (
                    parent
                    and parent.project_id == run.project_id
                    and parent.target == run.target
                    and parent.proposal_id == run.proposal_id
                    and parent.source == run.source
                    and parent.frozen == run.frozen
                    and parent.config == self.config
                ):
                    prior = db.get(BatchRecord, (parent.run_id, stage, key[2]))
                    if (
                        prior
                        and prior.state == "verified"
                        and prior.inputs == inputs
                        and all(getattr(prior, k) == v for k, v in metadata.items())
                    ):
                        if digest(prior.result) != prior.checksum:
                            raise invalid()
                        db.add(
                            BatchRecord(
                                run_id=run.run_id,
                                stage=stage,
                                digest=key[2],
                                ordinal=self.ordinal,
                                inputs=inputs,
                                state="verified",
                                result=prior.result,
                                checksum=prior.checksum,
                                **metadata,
                            )
                        )
                        return prior.result, False
            if row:
                if row.inputs != inputs or any(getattr(row, k) != v for k, v in metadata.items()):
                    raise invalid()
                if row.state == "verified":
                    if digest(row.result) != row.checksum:
                        raise invalid()
                    return row.result, False
            if self._budget_failed:
                if retry_error is not None:
                    if _parallel:
                        raise _ParallelValidationFailure(retry_error) from retry_error
                    raise retry_error
                _raise_budget_failure(self._budget_failed)
            if self.job:
                from .synthesis_worker import (
                    Paused,
                    check_next_batch,
                    pause_at_checkpoint,
                    pause_requested,
                )

                if pause_requested(db, run):
                    if _parallel:
                        if retry_error is not None:
                            raise _ParallelValidationFailure(retry_error) from retry_error
                        raise _ParallelPauseDefer()
                    if pause_at_checkpoint(db, self.job, run):
                        db.commit()
                        raise Paused
                    if retry_error is not None:
                        raise retry_error
                    check_next_batch(db, self.job, run)
            if row:
                if row.state == "sent":
                    raise uncertain()
                if validation_retry and row.state == "rejected":
                    if any(
                        a.get("budget_error")
                        for a in row.attempts
                        if a.get("version") == run.version
                    ):
                        self._budget_failed = "response"
                        raise ResponseBudgetError("模型响应超过配置的字节上限")
                    attempts = _version_attempts(row, run)
                    if attempts >= 2:
                        raise InvalidResponse("模型响应未通过校验")
                    if attempts == 1:
                        count_map_batch = False
            else:
                row = BatchRecord(
                    run_id=key[0],
                    stage=stage,
                    digest=key[2],
                    inputs=inputs,
                    ordinal=self.ordinal,
                    attempts=[],
                    **metadata,
                )
                db.add(row)
            if count_map_batch:
                if self.remaining <= 0:
                    raise BatchLimit
                self.remaining -= 1
            row.state = "sent"
            row.request_ids = ids
            row.attempts = [
                *row.attempts,
                dict(
                    job=self.job.job_id if self.job else None,
                    generation=self.job.attempt if self.job else 0,
                    version=run.version,
                    request=token,
                    count_map_batch=count_map_batch,
                    fenced_dispatch=True,
                ),
            ]
        return None, count_map_batch

    def _abort_unsent(self, key, token, *, count_map_batch=False, validation_retry=False):
        if not validation_retry:
            self.calls.active_key = None
        with self.factory.begin() as db:
            run = self.lock(db)
            self._budget_failed = self._budget_failed or "pre_dispatch"
            row = db.get(BatchRecord, key)
            if not row or row.state != "sent" or not row.attempts:
                return
            if row.attempts[-1]["request"] != token:
                return
            row.state = (
                "rejected" if validation_retry and _version_attempts(row, run) > 1 else "retry"
            )
            row.request_ids = []
            row.attempts = row.attempts[:-1]
            row.usage = {**(row.usage or {}), "pre_dispatch_budget_version": run.version}
            if count_map_batch:
                self.remaining += 1

    def complete(self, result, *, valid):
        self.calls.active_key = None
        self._complete(*self.active, result, valid=valid, pause=True)
        self.active = None

    def _complete(self, key, token, result, *, valid, pause, allow_retry=True):
        from .synthesis_worker import (
            Paused,
            check_guard_lease,
            pause_at_checkpoint,
            pause_requested,
        )

        self.calls.check()
        with self.factory.begin() as db:
            run = self.lock(db)
            with self.calls._usage_lock:
                usage = dict(self.calls.usage)
            row = db.get(BatchRecord, key)
            if row.state != "sent" or row.attempts[-1]["request"] != token:
                raise invalid()
            row.state = "verified" if valid else "rejected"
            if not valid and not allow_retry:
                self._budget_failed = "response"
                row.attempts = [*row.attempts[:-1], {**row.attempts[-1], "budget_error": True}]
            row.result = result if valid else {}
            row.checksum = digest(row.result)
            run.usage = row.usage = usage
            pause_pending = bool(self.job and pause_requested(db, run))
            paused = pause and pause_pending and pause_at_checkpoint(db, self.job, run)
            can_retry = (
                not valid
                and allow_retry
                and not self._budget_failed
                and not paused
                and not pause_pending
                and _version_attempts(row, run) == 1
            )
            if self.job:
                db.flush()
                check_guard_lease(db, self.job)
        if valid:
            self.progressed = True
        if paused:
            raise Paused
        return can_retry

    def run_call(
        self,
        stage,
        request_bytes,
        inputs,
        *,
        model_spec,
        group_digest="",
        candidate_digest="",
        protocol_version="semantic_v2",
        role="",
        repair_round=0,
        count_map_batch=False,
        validate=None,
        _parallel=False,
    ):
        run = self.calls.run
        self.calls.preflight_request(model_spec, stage, request_bytes)
        metadata = dict(
            group_digest=group_digest,
            candidate_digest=candidate_digest,
            protocol_version=protocol_version,
            role=role,
            repair_round=repair_round,
        )
        key = (
            run.run_id,
            stage,
            digest(
                [
                    run.frozen,
                    self.config,
                    stage,
                    protocol_version,
                    role,
                    repair_round,
                    group_digest,
                    candidate_digest,
                    sha256(request_bytes).hexdigest(),
                ]
            ),
        )

        retry_error = None
        while True:
            token = uuid4().hex
            req_id = request_id(run.run_id, token, stage)
            admit = call_admitter(
                run=run,
                job=self.job,
                key=key,
                token=token,
                req_id=req_id,
                settings=self.calls.settings,
            )
            cached, count_map_batch = self._begin(
                key,
                inputs,
                token,
                [req_id],
                count_map_batch,
                validation_retry=True,
                retry_error=retry_error,
                _parallel=_parallel,
                **metadata,
            )
            if cached is not None:
                return cached, True
            received = False
            try:
                result, received = self.calls.invoke_request(
                    model_spec,
                    stage,
                    request_bytes,
                    key=req_id,
                    batches=int(count_map_batch),
                    admit=admit,
                )
                if validate:
                    validated = validate(result)
                    if validated is not None:
                        result = validated
            except PreDispatchError:
                self._abort_unsent(
                    key, token, count_map_batch=count_map_batch, validation_retry=True
                )
                raise
            except (TypeError, ValueError, KeyError, IndexError, InvalidResponse) as exc:
                is_budget = isinstance(exc, BudgetError)
                if received or isinstance(exc, InvalidResponse):
                    can_retry = self._complete(
                        key,
                        token,
                        {},
                        valid=False,
                        pause=not _parallel and not is_budget,
                        allow_retry=not is_budget,
                    )
                    if can_retry:
                        retry_error = exc
                        count_map_batch = False
                        continue
                    if _parallel and not is_budget:
                        raise _ParallelValidationFailure(exc) from exc
                raise
            self._complete(key, token, result, valid=True, pause=not _parallel)
            return result, False

    def run_calls_parallel(self, specs):
        if len(specs) <= 1:
            return [self.run_call(**spec) for spec in specs]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.run_call, **spec, _parallel=True) for spec in specs]
        results = []
        validation_error = None
        pause_deferred = False
        fatal_errors = []
        for future in futures:
            error = future.exception()
            if error is None:
                results.append(future.result())
            elif isinstance(error, _ParallelPauseDefer):
                pause_deferred = True
            elif isinstance(error, _ParallelValidationFailure):
                if validation_error is None:
                    validation_error = error.original
            else:
                fatal_errors.append(error)
        if fatal_errors:
            for kind in (AppError, ResponseBudgetError, BudgetError):
                for error in fatal_errors:
                    if isinstance(error, kind):
                        raise error
            raise fatal_errors[0]
        if self.job:
            from .synthesis_worker import Paused, pause_at_checkpoint

            with self.factory.begin() as db:
                paused = pause_at_checkpoint(db, self.job, self.lock(db))
            if paused:
                raise Paused
        if pause_deferred:
            raise uncertain()
        if validation_error is not None:
            raise validation_error
        return results

    def extract(self, batch, extract):
        self.calls.preflight_request(self.calls.models[0], "map", batch.generate)
        self.calls.preflight_request(self.calls.models[1], "verify", batch.verify)
        cached = self.begin("map", [batch.generate, batch.verify], [s["id"] for s in batch.sources])
        if cached is not None:
            return {k: [parse_statement(v) for v in values] for k, values in cached.items()}, {}
        try:
            rules, issues = extract(batch, self.calls.run.target, self.calls)
        except PreDispatchError:
            if not self.calls.dispatched:
                self._abort_unsent(*self.active, count_map_batch=True)
                self.active = None
            raise
        except (TypeError, ValueError, KeyError, IndexError, InvalidResponse):
            if self.calls.received:
                self.complete({}, valid=False)
            raise
        finally:
            self.calls.active_key = None
        data = {k: [v.model_dump() for v in values] for k, values in rules.items()}
        self.complete(data, valid=not issues)
        return rules, issues

    def reduce(self, stage, request):
        import json

        self.calls.preflight_request(self.calls.models[0], stage, request)
        keys = list(json.loads(json.loads(request)["messages"][1]["content"])["rules"])
        cached = self.begin(stage, [request], keys)
        if cached is not None:
            return cached
        try:
            result = self.calls(stage, request)
        except PreDispatchError:
            self._abort_unsent(*self.active)
            self.active = None
            raise
        except (TypeError, ValueError, KeyError, IndexError, InvalidResponse):
            if self.calls.received:
                self.complete({}, valid=False)
            raise
        finally:
            self.calls.active_key = None
        self.complete(result, valid=result == {"review": []})
        return result


class BatchLimit(Exception):
    pass
