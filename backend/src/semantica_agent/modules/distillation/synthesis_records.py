"""S16 durable operations and the last trusted result of each immutable model input."""

from hashlib import sha256
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, String, UniqueConstraint, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.request_budget import BudgetError

from . import semantic_extract, semantic_reduce
from .evidence_identity import Rule, parse_statement
from .evidence_ledger import Run, invalid
from .evidence_sources import reauthorize
from .semantic_batches import encoded, request_id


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
    attempts: Mapped[list] = mapped_column(JSON, default=list)
    usage: Mapped[dict] = mapped_column(JSON, default=dict)


def uncertain():
    return AppError(
        status_code=409,
        code="SYNTHESIS_USAGE_UNCERTAIN",
        message="有请求未确认落盘，请先核对网关用量。重试可能重复计费",
    )


def pending_requests(db, run):
    from .budget_ledger import _Reservation

    rows = db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, state="sent"))
    for row in rows:
        if not row.attempts:
            continue
        token = row.attempts[-1]["request"]
        for stage in ("map", "verify") if row.stage == "map" else (row.stage,):
            key = request_id(run.run_id, token, stage)
            receipt = db.get(_Reservation, (run.project_id, run.task_id, f"{key}/model/1"))
            if receipt:
                yield key, receipt.status


def reconcile(db, run, *, ack):
    receipts = list(pending_requests(db, run))
    if any(status == "reserved" for _, status in receipts):
        raise uncertain()
    records = db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, state="sent"))
    for record in records:
        if not ack:
            raise uncertain()
        record.state = "retry"


def digest(value):
    return sha256(encoded(value)).hexdigest()


def configuration(models):
    return dict(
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
        self.config = configuration(calls.models)
        self.remaining = 6
        self.active = None
        self.ordinal = 0
        with self.factory.begin() as db:
            run = self.lock(db)
            reconcile(db, run, ack=False)
            run.config = self.config
            calls.usage = run.usage
            if job:
                # A redelivery of the same job does not replenish its allowance.
                rows = db.scalars(select(BatchRecord).filter_by(run_id=run.run_id, stage="map"))
                self.remaining -= sum(a["job"] == job.job_id for row in rows for a in row.attempts)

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
        self.ordinal += 1
        key = (
            self.calls.run.run_id,
            stage,
            digest([self.calls.run.frozen, self.config, [sha256(r).hexdigest() for r in requests]]),
        )
        with self.factory.begin() as db:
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
                    if prior and prior.state == "verified" and prior.inputs == inputs:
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
                            )
                        )
                        return prior.result
            if row:
                if row.inputs != inputs:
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
                )
                db.add(row)
            if stage == "map":
                if self.remaining <= 0:
                    raise BatchLimit
                self.remaining -= 1
            row.state = "sent"
            token = uuid4().hex
            row.attempts = [
                *row.attempts,
                dict(
                    job=self.job.job_id if self.job else None,
                    generation=self.job.attempt if self.job else 0,
                    version=run.version,
                    request=token,
                ),
            ]
            self.active = (key, token)
            self.calls.token = token
        return None

    def complete(self, result, *, valid):
        key, token = self.active
        self.calls.check()
        with self.factory.begin() as db:
            run = self.lock(db)
            row = db.get(BatchRecord, key)
            if row.state != "sent" or row.attempts[-1]["request"] != token:
                raise invalid()
            row.state = "verified" if valid else "rejected"
            row.result = result if valid else {}
            row.checksum = digest(row.result)
            run.usage = row.usage = self.calls.usage
            paused = False
            if self.job:
                from .synthesis_worker import Paused, pause_at_checkpoint

                paused = pause_at_checkpoint(db, self.job, run)
        self.active = None
        if paused:
            raise Paused

    def extract(self, batch, extract):
        cached = self.begin("map", [batch.generate, batch.verify], [s["id"] for s in batch.sources])
        if cached is not None:
            return {k: [parse_statement(v) for v in values] for k, values in cached.items()}, {}
        try:
            rules, issues = extract(batch, self.calls.run.target, self.calls)
        except (TypeError, ValueError, KeyError, IndexError):
            if self.calls.received:
                self.complete({}, valid=False)
            raise
        data = {k: [v.model_dump() for v in values] for k, values in rules.items()}
        self.complete(data, valid=not issues)
        return rules, issues

    def reduce(self, stage, request):
        import json

        keys = list(json.loads(json.loads(request)["messages"][1]["content"])["rules"])
        cached = self.begin(stage, [request], keys)
        if cached is not None:
            return cached
        result = self.calls(stage, request)
        self.complete(result, valid=result == {"review": []})
        return result


class BatchLimit(Exception):
    pass
