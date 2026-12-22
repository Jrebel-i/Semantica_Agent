"""S16 durable operations and the last trusted result of each immutable model input."""

import threading
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint, select, text
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.request_budget import BudgetError

from . import budget_ledger, semantic_extract, semantic_reduce
from .evidence_identity import Rule, parse_statement
from .evidence_ledger import Run, invalid
from .evidence_sources import reauthorize
from .semantic_batches import InvalidResponse, PreDispatchError, encoded, request_id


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


def pending_requests(db, run):
    from .budget_ledger import _Reservation

    rows = db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, state="sent"))
    for row in rows:
        keys = row.request_ids
        if not keys and row.attempts:
            token = row.attempts[-1]["request"]
            stages = ("map", "verify") if row.stage == "map" else (row.stage,)
            keys = [request_id(run.run_id, token, stage) for stage in stages]
        for key in keys:
            receipt = db.get(_Reservation, (run.project_id, run.task_id, f"{key}/model/1"))
            if receipt:
                yield key, receipt.status


def reconcile(db, run, *, ack):
    task_key = (run.project_id, run.task_id)
    if db.get_bind().dialect.name != "sqlite":
        db.execute(
            text("SELECT pg_advisory_xact_lock(hashtext('s11-budget'), hashtext(:key))"),
            {"key": repr(task_key)},
        )
    budget_ledger._expire(db, task_key, _utc_now())
    receipts = list(pending_requests(db, run))
    if any(status == "reserved" for _, status in receipts):
        raise uncertain(receipts)
    records = db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, state="sent"))
    for record in records:
        if not ack:
            raise uncertain(receipts)
        record.state = "retry"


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
        from .synthesis_worker import guard

        guard(db, job, run)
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


class Journal:
    """Reconcile missing receipts before retrying a model request."""

    def __init__(self, calls, job):
        self.factory = create_session_factory(calls.engine)
        self.calls = calls
        self.job = job
        self.config = configuration(calls.models, policy=calls.policy)
        self.remaining = calls.settings.synthesis_map_batches_per_job
        self.progressed = False
        self._lock = threading.Lock()
        self.active = None
        self.ordinal = 0
        with self.factory.begin() as db:
            run = self.lock(db)
            reconcile(db, run, ack=False)
            run.config = self.config
            calls.usage = run.usage
            if job:
                # A redelivery of the same job does not replenish its allowance.
                rows = db.execute(
                    select(BatchRecord.stage, BatchRecord.attempts).filter_by(run_id=run.run_id)
                )
                self.remaining -= sum(
                    a["job"] == job.job_id and a.get("count_map_batch", stage == "map")
                    for stage, attempts in rows
                    for a in attempts
                )

    def lock(self, db):
        expected = self.calls.run
        from .synthesis_locks import lock_run

        run = lock_run(db, expected.run_id)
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
        cached = self._begin(key, inputs, token, ids, stage == "map")
        if cached is None:
            self.active = (key, token)
            self.calls.token = token
            self.calls.dispatched = False
        return cached

    def _begin(self, key, inputs, token, ids, count_map_batch, **metadata):
        stage = key[1]
        with self._lock, self.factory.begin() as db:
            self.ordinal += 1
            run = self.lock(db)
            if self.job:
                from .synthesis_worker import check_next_batch

                check_next_batch(db, self.job, run)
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
                        # Keep the original billing and attempts on the parent only.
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
                        return prior.result
            if row:
                if row.inputs != inputs or any(getattr(row, k) != v for k, v in metadata.items()):
                    raise invalid()
                if row.state == "verified":
                    if digest(row.result) != row.checksum:
                        raise invalid()
                    return row.result
                if row.state == "sent":
                    raise uncertain()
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
                ),
            ]
        return None

    def _abort_unsent(self, key, token, *, count_map_batch=False):
        with self._lock, self.factory.begin() as db:
            self.lock(db)
            row = db.get(BatchRecord, key)
            if not row or row.state != "sent" or not row.attempts:
                return
            if row.attempts[-1]["request"] != token:
                return
            row.state = "retry"
            row.request_ids = []
            row.attempts = row.attempts[:-1]
            if count_map_batch:
                self.remaining += 1

    def complete(self, result, *, valid):
        self._complete(*self.active, result, valid=valid, pause=True)
        self.active = None

    def _complete(self, key, token, result, *, valid, pause):
        self.calls.check()
        with self.calls._usage_lock:
            usage = dict(self.calls.usage)
        with self._lock, self.factory.begin() as db:
            run = self.lock(db)
            row = db.get(BatchRecord, key)
            if row.state != "sent" or row.attempts[-1]["request"] != token:
                raise invalid()
            row.state = "verified" if valid else "rejected"
            row.result = result if valid else {}
            row.checksum = digest(row.result)
            run.usage = row.usage = usage
            paused = False
            if self.job and pause:
                from .synthesis_worker import Paused, pause_at_checkpoint

                paused = pause_at_checkpoint(db, self.job, run)
        if valid:
            self.progressed = True
        if paused:
            raise Paused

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
        token = uuid4().hex
        req_id = request_id(run.run_id, token, stage)
        cached = self._begin(key, inputs, token, [req_id], count_map_batch, **metadata)
        if cached is not None:
            return cached, True
        received = False
        try:
            result, received = self.calls.invoke_request(
                model_spec, stage, request_bytes, key=req_id, batches=int(count_map_batch)
            )
            if validate:
                validated = validate(result)
                if validated is not None:
                    result = validated
        except PreDispatchError:
            self._abort_unsent(key, token, count_map_batch=count_map_batch)
            raise
        except (TypeError, ValueError, KeyError, IndexError, InvalidResponse) as exc:
            if received or isinstance(exc, InvalidResponse):
                self._complete(key, token, {}, valid=False, pause=not _parallel)
            raise
        self._complete(key, token, result, valid=True, pause=not _parallel)
        return result, False

    def run_calls_parallel(self, specs):
        if len(specs) <= 1:
            return [self.run_call(**spec) for spec in specs]
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(self.run_call, **spec, _parallel=True) for spec in specs]
        results = [future.result() for future in futures]
        if self.job:
            from .synthesis_worker import Paused, pause_at_checkpoint

            with self.factory.begin() as db:
                paused = pause_at_checkpoint(db, self.job, self.lock(db))
            if paused:
                raise Paused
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
        self.complete(result, valid=result == {"review": []})
        return result


class BatchLimit(Exception):
    pass
