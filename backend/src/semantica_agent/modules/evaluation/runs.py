"""One immutable batch definition and one durable task per selected revision."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt
from sqlalchemy import JSON, DateTime, ForeignKey, Index, String, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.jobs.models import BackgroundJob

from .cases import CaseRevision
from .gold import Gold

KIND = "evaluation.case"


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
    case_ids: list[str] | None = Field(default=None, min_length=1, max_length=100)
    expected_case_revisions: dict[str, StrictInt] | None = Field(default=None, max_length=100)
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


def unavailable():
    return AppError(
        status_code=409, code="EVAL_SNAPSHOT_CHANGED", message="评测条件已变化，请重新发起"
    )


def missing():
    return AppError(status_code=404, code="EVAL_NOT_FOUND", message="评测记录不存在")


def _status(status, job_state, expiry, error=None):
    if status == "pending_confirmation" and _as_utc(datetime.fromisoformat(expiry)) <= _utc_now():
        status, error = "failed", "EVAL_CONFIRMATION_EXPIRED"
    if status in {"queued", "running", "querying"} and job_state in {"failed", "needs_reconcile"}:
        status, error = "failed", "EVAL_JOB_INTERRUPTED"
    return status, error


def result(task, gold, job_state):
    report = task.report
    q = report.get("query")
    status, error = _status(
        task.status, job_state, (q or {}).get("expires_at"), report.get("error_code")
    )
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


def report(db, batch, settings):
    from semantica_agent.modules.chat.journal import visible_events
    from semantica_agent.modules.chat.models import ChatEvent, ChatRun, RunEvent

    locations = {}
    cache = {}
    for run, payload in db.execute(
        select(ChatRun, ChatEvent.payload)
        .join(Task, Task.turn_id == ChatRun.run_id)
        .join(ChatEvent, ChatEvent.run_id == ChatRun.run_id)
        .where(
            Task.run_id == batch.run_id,
            ChatRun.project_id == batch.project_id,
            ChatRun.release_id == batch.snapshot["release_id"],
            ChatRun.is_evaluation.is_(True),
            ChatEvent.event == "tool.result",
        )
    ):
        event = RunEvent(event="tool.result", data=payload)
        visible_events(db, run, [event], cache, settings=settings)
        locations.setdefault(run.run_id, []).extend(
            EvaluationSource.model_validate(c)
            for c in event.data.get("citations", [])
            if c["zone"] == "C" and c.get("source_path") and c.get("release_id") == run.release_id
        )
    rows = db.execute(
        select(Task, CaseRevision.gold, BackgroundJob.state)
        .join(
            CaseRevision,
            (Task.case_id == CaseRevision.case_id) & (Task.revision == CaseRevision.revision),
        )
        .join(BackgroundJob, BackgroundJob.job_id == Task.job_id)
        .where(Task.run_id == batch.run_id, CaseRevision.project_id == batch.project_id)
        .order_by(Task.case_id)
    )
    items = []
    recall = []
    choices = []
    verified = []
    for task, raw, state in rows:
        gold = Gold.model_validate(raw)
        item = result(task, gold, state)
        item.sources = locations.get(task.turn_id, [])
        items.append(item)
        if item.status in {"queued", "running"}:
            continue
        if gold.references:
            recall.append(item.recall or 0)
        if gold.clarifications:
            choices.append(bool(item.clarification_ok))
        if task.execution_ids and item.status != "querying":
            verified.append(bool(item.result_ok))
    return EvalReport(
        **_summary(batch, [i.status for i in items]).model_dump(),
        items=items,
        recall=_metric(recall),
        clarification=_metric(choices),
        consistency=_metric(verified),
    )


def _summary(batch, statuses):
    scope = batch.snapshot
    return EvalSummary(
        run_id=batch.run_id,
        project_id=batch.project_id,
        created_at=_as_utc(batch.created_at),
        **{
            k: scope[k]
            for k in ("release_id", "backend", "data_version", "agent_runner", "model_id", "k")
        },
        total=len(statuses),
        failed=sum(status == "failed" for status in statuses),
        unfinished=sum(status in {"queued", "running", "querying"} for status in statuses),
        unauthorized=sum(status in {"unauthorized", "pending_confirmation"} for status in statuses),
    )


def summaries(db, batches):
    # Keep both the gold and the SQL out of the history query.
    grouped = {batch.run_id: [] for batch in batches}
    if grouped:
        rows = db.execute(
            select(
                Task.run_id,
                Task.status,
                BackgroundJob.state,
                Task.report["query"]["expires_at"].as_string(),
            )
            .join(BackgroundJob, BackgroundJob.job_id == Task.job_id)
            .where(Task.run_id.in_(grouped))
        )
        for rid, status, state, expiry in rows:
            grouped[rid].append(_status(status, state, expiry)[0])
    return [_summary(batch, grouped[batch.run_id]) for batch in batches]
