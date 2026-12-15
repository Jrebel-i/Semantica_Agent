"""Leased inference and comparison. Only the explicit confirmation route enqueues SQL."""

from contextlib import contextmanager
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.chat import grants, producer, sandbox
from semantica_agent.modules.chat.models import ChatConfiguration, ChatEvent, ChatRun, ChatSession
from semantica_agent.modules.chat.pi_runner import context_sha256
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob
from semantica_agent.modules.jobs.usecases import JobExecutionOutcome, complete_in_session
from semantica_agent.modules.query.execution import Execution

from . import run_queries, scoring
from .cases import CaseRevision
from .gold import Gold
from .run_router import snapshot
from .runs import Batch, Task, unavailable
from .tickets import authorize


def _task(db, row, payload, lock=False):
    task = db.get(
        Task, (payload.get("run_id", ""), payload.get("case_id", "")), with_for_update=lock
    )
    batch = db.get(Batch, task.run_id) if task else None
    if not batch or (task.job_id, batch.user_id, batch.project_id) != (
        row.job_id,
        row.user_id,
        row.project_id,
    ):
        return None, None
    return batch, task


def ready(db, row, payload):
    _, task = _task(db, row, payload)
    if not task:
        return False
    if task.status != "querying":
        return True
    # Wait in the outbox without spending leases polling the warehouse.
    return not db.scalar(
        select(Execution.query_exec_id)
        .where(
            Execution.query_exec_id.in_(task.execution_ids),
            Execution.status.in_(("queued", "submitting", "polling")),
        )
        .limit(1)
    )


class Lost(Exception):
    pass


@contextmanager
def locked(state, job):
    with create_session_factory(state.engine).begin() as db:
        if state.engine.dialect.name == "sqlite":
            db.connection().exec_driver_sql("BEGIN IMMEDIATE")
        lease = db.get(BackgroundJob, job.job_id, with_for_update=True)
        if not lease or lease.state != "running" or lease.lease_token != job.lease_token:
            raise Lost
        batch, task = _task(db, job, job.payload, True)
        if not task or _as_utc(lease.lease_until) <= _utc_now():
            raise Lost
        db.expunge(lease)
        yield db, batch, task
        if _as_utc(lease.lease_until) <= _utc_now():
            raise Lost


def _begin(db, state, batch, task, question, dialect):
    scope = batch.snapshot
    pid, uid = batch.project_id, batch.user_id
    project, actor = authorize(db, uid, pid, "eval:manage", write=False)
    view = read_release(
        state.engine, state.settings, pid, user_id=uid, release_id=scope["release_id"]
    )
    config = ChatConfiguration(
        agent_runner=scope["agent_runner"], model_id=scope["model_id"], dialect=dialect
    )
    if snapshot(state, db, actor, project, config, view) != scope:
        raise unavailable()
    now = _utc_now()
    sid = "eval_" + task.turn_id
    params = dict(
        agent_runner=config.agent_runner,
        model_id=config.model_id,
        dialect=dialect or project.default_dialect,
        thinking_level=None,
    )
    db.add(
        ChatSession(
            session_id=sid,
            project_id=pid,
            owner_user_id=uid,
            title="评测",
            lifecycle="evaluation",
            updated_at=now,
            **params,
        )
    )
    db.flush()
    run = ChatRun(
        is_evaluation=True,
        session_id=sid,
        active_slot=sid,
        user_id=uid,
        project_id=pid,
        run_id=task.turn_id,
        login_session_id=task.report.get("login_id", batch.login_id),
        message_id=uuid4().hex,
        client_request_id=task.turn_id,
        fingerprint=task.turn_id,
        content=question,
        status="running",
        release_id=view.release_id,
        backend=view.storage_backend,
        created_at=now,
        expires_at=now + timedelta(minutes=5),
        runner_build=scope["build"],
        context_manifest=dict(
            sha256=context_sha256((), ()),
            binding=scope["binding"],
            evaluation_data_version=scope["data_version"],
            evaluation_target=scope["target"],
        ),
        **params,
    )
    req = sandbox.SandboxRequest(
        run.run_id,
        sid,
        uid,
        pid,
        run.release_id,
        run.backend,
        run.model_id,
        None,
        question,
        grants.issue(run, "mcp"),
        grants.issue(run, "model"),
        agent_runner=config.agent_runner,
        runner_build=run.runner_build,
    )
    db.add(run)
    task.status = "running"
    return req


def _score(state, batch, task, gold):
    with create_session_factory(state.engine)() as db:
        run = db.get(ChatRun, task.turn_id)
        if not run or not run.is_evaluation:
            raise unavailable()
        events = db.scalars(
            select(ChatEvent).where(ChatEvent.run_id == task.turn_id).order_by(ChatEvent.seq)
        )
        refs, choices, answer = [], [], []
        refusal = None
        codes = (producer.MAPPING_UNAVAILABLE, producer.JOIN_FANOUT)
        for event in events:
            payload = event.payload
            if event.event == "tool.result":
                refs = payload.get("ranked_refs", [])
            if event.event == "message.delta":
                answer.append(payload["delta"])
            if event.event == "hitl.clarification" and not answer:
                choices = [o["title"] for o in payload["options"]]
            if event.event == "run.failed":
                if run.status != "failed" or payload["code"] not in codes:
                    return "failed", dict(error_code=payload["code"])
                refusal = payload["code"]
        if not refusal and run.status not in ("completed", "clarifying"):
            return "failed", dict(error_code="EVAL_INTERRUPTED")
    scores = scoring.score(
        gold, refs=refs, choices=choices, answer="".join(answer), k=batch.snapshot["k"]
    )
    # These two review labels require an actual server-side refusal. A model can
    # repeat a label verbatim without triggering either guard.
    if refusal or gold.expected_answer in codes:
        passed = refusal == gold.expected_answer and not gold.gold_sql and not answer
        scores["answer_ok"] = passed
        return ("completed" if passed else "failed"), dict(
            scores, error_code=refusal or "EVAL_EXPECTED_REJECTION_MISSING"
        )
    if not gold.gold_sql:
        return "completed", scores
    if not batch.snapshot["configured"] or run.status == "clarifying":
        return "unauthorized", dict(scores, error_code="EVAL_RESULT_UNVERIFIED")
    try:
        query = run_queries.prepare(state, run, gold)
    except AppError as exc:
        return "failed", dict(scores, error_code=exc.code)
    return "pending_confirmation", dict(scores, query=query)


def _work(state, job):
    with locked(state, job) as (db, batch, task):
        if task.status not in {"queued", "running", "querying"}:
            return
        case = db.get(CaseRevision, (task.case_id, task.revision))
        if not case or case.project_id != job.project_id or case.status != "approved":
            raise unavailable()
        gold = Gold.model_validate(case.gold)
        req = (
            _begin(db, state, batch, task, gold.question, gold.dialect)
            if task.status == "queued"
            else None
        )
    if task.status == "querying":
        ok = run_queries.compare_results(state, batch.user_id, task.execution_ids, gold)
        if ok is None:
            raise unavailable()
        status, scores = "completed", dict(task.report, result_ok=ok)
    else:
        if req:
            state.chat_sandbox = sandbox.for_gateway(
                state.engine, **state.settings.chat_sandbox.model_dump()
            )
            producer.produce(state, req, batch.snapshot["project_type"])
        status, scores = _score(state, batch, task, gold)
    with locked(state, job) as (db, batch, task):
        task.status = status
        task.report = scores
        _finish(db, job)


def _finish(db, job):
    if not complete_in_session(db, job.job_id, job.lease_token, job.attempt, {}, _utc_now()):
        raise Lost


def execute(engine, settings, job):
    state = SimpleNamespace(engine=engine, settings=settings)
    try:
        try:
            _work(state, job)
        except Lost:
            raise
        except Exception as exc:
            code = exc.code if isinstance(exc, AppError) else "EVAL_FAILED"
            with locked(state, job) as (db, _, task):
                task.status = "failed"
                task.report = dict(task.report, error_code=code)
                _finish(db, job)
    except Lost:
        return JobExecutionOutcome(status="failed", error_code="EVAL_LEASE_LOST")
    return JobExecutionOutcome(status="succeeded")
