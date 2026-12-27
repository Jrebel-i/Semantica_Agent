"""One immutable batch definition and one durable task per selected revision."""

from collections import Counter
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, bindparam, case, func, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.chat.models import ChatEvent, ChatRun, RunEvent
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob

from .cases import CaseRevision
from .gold import Gold

KIND = "evaluation.case"
MAX_CASES = 100
UNFINISHED = {"queued", "running", "querying"}


class Batch(Base):
    __tablename__ = "eval_runs"
    __table_args__ = (Index("ix_eval_history", "project_id", "user_id", "created_at"),)
    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    login_id: Mapped[str] = mapped_column(String(64))
    fingerprint: Mapped[str] = mapped_column(String(64))
    snapshot: Mapped[dict] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Task(Base):
    __tablename__ = "eval_tasks"
    run_id: Mapped[str] = mapped_column(ForeignKey("eval_runs.run_id"), primary_key=True)
    case_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    revision: Mapped[int]
    job_id: Mapped[str] = mapped_column(String(64), unique=True)
    turn_id: Mapped[str] = mapped_column(String(32), unique=True)
    status: Mapped[str] = mapped_column(String(32))
    report: Mapped[dict] = mapped_column(JSON)
    execution_ids: Mapped[list] = mapped_column(JSON)


class Start(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_runner: str = Field(min_length=1, max_length=64)
    model_id: str = Field(min_length=1, max_length=256)
    case_ids: list[str] | None = Field(default=None, min_length=1, max_length=MAX_CASES)
    expected_case_revisions: dict[str, StrictInt] | None = Field(default=None, max_length=MAX_CASES)
    expected_release_id: str | None = None
    client_request_id: str = Field(pattern="^[A-Za-z0-9_-]{1,64}$")


class Confirm(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(min_length=1, max_length=256)


class EvalConfirmation(BaseModel):
    candidate_sql: str
    gold_sql: str
    dialect: str
    token: str
    expires_at: str


class EvaluationSource(BaseModel):
    ref: str
    source_path: str
    anchor: str
    start_line: int | None
    end_line: int | None


class EvalResult(BaseModel):
    sources: list[EvaluationSource] = Field(default_factory=list)
    case_id: str
    revision: int
    question: str
    status: Literal[
        "queued",
        "running",
        "failed",
        "unauthorized",
        "pending_confirmation",
        "querying",
        "completed",
    ]
    error_code: str | None
    recall_denominator: int
    clarification_denominator: int
    consistency_denominator: int
    recall: float | None
    missing_refs: list[str]
    missing_choices: list[str]
    clarification_ok: bool | None
    answer_ok: bool | None
    result_ok: bool | None
    query: EvalConfirmation | None
    query_exec_ids: list[str]
    retryable: bool


class EvalMetric(BaseModel):
    value: float | None
    denominator: int


class EvalSummary(BaseModel):
    run_id: str
    project_id: str
    release_id: str
    backend: str
    data_version: str
    agent_runner: str
    model_id: str
    created_at: datetime
    k: int
    total: int
    failed: int
    unfinished: int
    unauthorized: int


class EvalReport(EvalSummary):
    items: list[EvalResult]
    recall: EvalMetric
    clarification: EvalMetric
    consistency: EvalMetric


def gold_digest(gold: Gold) -> str:
    return digest(gold.model_dump_json())


def unavailable():
    return AppError.conflict("EVAL_SNAPSHOT_CHANGED", "评测条件已变化，请重新发起")


def missing():
    return AppError.not_found("EVAL_NOT_FOUND", "评测记录不存在")


def _status(status, job_state, expiry, error=None):
    if status == "pending_confirmation" and _as_utc(datetime.fromisoformat(expiry)) <= _utc_now():
        status, error = "failed", "EVAL_CONFIRMATION_EXPIRED"
    if status in UNFINISHED and job_state in {"failed", "needs_reconcile"}:
        status, error = "failed", "EVAL_JOB_INTERRUPTED"
    return status, error


def effective_status(task, job_state):
    report = task.report
    return _status(
        task.status,
        job_state,
        (report.get("query") or {}).get("expires_at"),
        report.get("error_code"),
    )


def result(task, gold, job_state):
    report = task.report
    q = report.get("query")
    status, error = effective_status(task, job_state)
    return EvalResult(
        recall_denominator=len(set(gold.references)),
        clarification_denominator=int(bool(gold.clarifications)),
        consistency_denominator=int(bool(task.execution_ids)),
        case_id=task.case_id,
        revision=task.revision,
        question=gold.question,
        status=status,
        error_code=error,
        recall=report.get("recall"),
        missing_refs=report.get("missing_refs", []),
        missing_choices=report.get("missing_choices", []),
        clarification_ok=report.get("clarification_ok"),
        answer_ok=report.get("answer_ok"),
        result_ok=report.get("result_ok"),
        query=q if status == "pending_confirmation" else None,
        query_exec_ids=task.execution_ids,
        retryable=status == "failed" and not task.execution_ids,
    )


def _metric(values):
    return EvalMetric(value=sum(values) / len(values) if values else None, denominator=len(values))


_TASKS = (
    select(Task, CaseRevision.gold, BackgroundJob.state)
    .join(
        CaseRevision,
        (Task.case_id == CaseRevision.case_id) & (Task.revision == CaseRevision.revision),
    )
    .join(BackgroundJob, BackgroundJob.job_id == Task.job_id)
    .where(Task.run_id == bindparam("rid"), CaseRevision.project_id == bindparam("pid"))
)
_LOCKED = _TASKS.where(Task.case_id == bindparam("cid")).with_for_update(of=Task)
_TURN = (
    (ChatRun.run_id == Task.turn_id)
    & (ChatRun.project_id == bindparam("pid"))
    & (ChatRun.user_id == bindparam("uid"))
    & (ChatRun.release_id == bindparam("release"))
    & ChatRun.is_evaluation.is_(True)
)
_SCORE = (
    select(ChatRun)
    .join(Task, _TURN)
    .where(
        Task.run_id == bindparam("rid"),
        Task.case_id == bindparam("cid"),
        Task.turn_id == bindparam("tid"),
    )
)
_REPORT = (
    _TASKS.add_columns(
        ChatRun.run_id, ChatRun.user_id, ChatRun.project_id, ChatRun.release_id, ChatEvent.payload
    )
    .outerjoin(ChatRun, _TURN)
    .outerjoin(
        ChatEvent,
        (ChatEvent.run_id == ChatRun.run_id)
        & (ChatEvent.event == "tool.result")
        & (ChatEvent.seq <= ChatRun.seq),
    )
    .order_by(Task.case_id, ChatEvent.seq)
)


def _scope(batch):
    return dict(
        rid=batch.run_id,
        pid=batch.project_id,
        uid=batch.user_id,
        release=batch.snapshot["release_id"],
    )


def scoring_turn(db, batch, task):
    return db.scalar(_SCORE, dict(_scope(batch), cid=task.case_id, tid=task.turn_id))


def _item(row):
    return result(row.Task, Gold.model_validate(row.gold), row.state)


def locked_task(db, batch, key):
    row = db.execute(_LOCKED, dict(rid=batch.run_id, pid=batch.project_id, cid=key)).one_or_none()
    if row:
        return row.Task, _item(row)


def report(db, batch, settings):
    from semantica_agent.modules.chat.journal import visible_events

    items = []
    cache = {}
    for row in db.execute(_REPORT, _scope(batch)):
        # One task can contribute several events, but only one score.
        if not items or items[-1].case_id != row.Task.case_id:
            items.append(_item(row))
        if row.payload is None:
            continue
        event = RunEvent(event="tool.result", data=row.payload)
        visible_events(db, row, [event], cache, settings=settings)
        items[-1].sources.extend(
            EvaluationSource.model_validate(c)
            for c in event.data.get("citations", [])
            if c["zone"] == "C" and c.get("source_path") and c.get("release_id") == row.release_id
        )
    recall = []
    choices = []
    verified = []
    for item in items:
        if item.status in {"queued", "running"}:
            continue
        if item.recall_denominator:
            recall.append(item.recall or 0)
        if item.clarification_denominator:
            choices.append(bool(item.clarification_ok))
        if item.consistency_denominator and item.status != "querying":
            verified.append(bool(item.result_ok))
    return EvalReport(
        **_summary(batch, Counter(i.status for i in items)),
        items=items,
        recall=_metric(recall),
        clarification=_metric(choices),
        consistency=_metric(verified),
    )


def _summary(batch, statuses):
    scope = batch.snapshot
    return dict(
        run_id=batch.run_id,
        project_id=batch.project_id,
        created_at=_as_utc(batch.created_at),
        **{
            k: scope[k]
            for k in ("release_id", "backend", "data_version", "agent_runner", "model_id", "k")
        },
        total=statuses.total(),
        failed=statuses["failed"],
        unfinished=sum(statuses[key] for key in UNFINISHED),
        unauthorized=statuses["unauthorized"] + statuses["pending_confirmation"],
    )


# Only pending confirmations can change status at their own deadline.
_GROUPS = (
    Task.run_id,
    Task.status,
    BackgroundJob.state,
    case((Task.status == "pending_confirmation", Task.report["query"]["expires_at"].as_string())),
)
_HISTORY = (
    select(*_GROUPS, func.count())
    .join(BackgroundJob, BackgroundJob.job_id == Task.job_id)
    .where(Task.run_id.in_(bindparam("ids")))
    .group_by(*_GROUPS)
)


def summaries(db, batches):
    grouped = {batch.run_id: Counter() for batch in batches}
    if grouped:
        rows = db.execute(_HISTORY, dict(ids=list(grouped)))
        for rid, status, state, expiry, count in rows:
            grouped[rid][_status(status, state, expiry)[0]] += count
    return [EvalSummary(**_summary(batch, grouped[batch.run_id])) for batch in batches]
