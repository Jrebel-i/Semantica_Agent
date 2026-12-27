"""Read-only S12 projections of frozen tasks. Never fetch answers or query results."""

import json
from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from statistics import fmean
from typing import Literal

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import reply
from semantica_agent.db.engine import read_snapshot
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.builds.policy import verified_release
from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.iam.usecases import _as_utc
from semantica_agent.modules.jobs.models import BackgroundJob

from . import sanitize
from .cases import CaseRevision
from .gold import Gold
from .router import _uid
from .runs import KIND, Batch, Task, effective_status, gold_digest, missing, unavailable
from .tickets import authorize

router = APIRouter(prefix="/api/v1/evaluations/{project_id}/runs", tags=["evaluation"])
Category = Literal[
    "retrieval_missing",
    "sql_validation_failed",
    "execution_failed",
    "result_mismatch",
    "clarification_blocked",
    "timeout_or_system_error",
]
ACTIONS = {
    "retrieval_missing": "核对本版发布范围、引用和检索排名。",
    "sql_validation_failed": "核对只读语法、字段映射和分区条件。",
    "execution_failed": "核对取数授权和执行任务状态。",
    "result_mismatch": "对照审定口径、比较规则和数据版本复核。",
    "clarification_blocked": "核对歧义选项和澄清条件。",
    "timeout_or_system_error": "检查任务超时和服务状态后重试。",
}


class Failure(BaseModel):
    case_id: str
    question: str
    failure_category: Category
    score: float
    release_id: str
    referenced_entities: list[str]
    suggested_next_action: str


class Diagnostics(BaseModel):
    run_id: str
    release_id: str
    total: int
    passed: int
    failed: int
    errors: int
    unauthorized: int
    unfinished: int
    failure_buckets: dict[Category, int]
    affected_refs: dict[str, int]
    items: list[Failure]


class CompareRuns(BaseModel):
    model_config = ConfigDict(extra="forbid")
    baseline_eval_run_id: str = Field(min_length=1, max_length=32)
    candidate_eval_run_id: str = Field(min_length=1, max_length=32)


class RunMetrics(BaseModel):
    run_id: str
    release_id: str
    completed_at: datetime
    unauthorized: int
    pass_rate: float | None
    avg_score: float | None


class Delta(BaseModel):
    matched_total: int
    improved: int
    regressed: int
    unchanged_pass: int
    unchanged_fail: int
    case_drifted: int
    baseline_only: int
    candidate_only: int
    pass_rate_delta: float | None
    avg_score_delta: float | None


class Difference(BaseModel):
    case_id: str
    status: Literal[
        "unauthorized",
        "improved",
        "regressed",
        "unchanged_pass",
        "unchanged_fail",
        "case_drifted",
        "baseline_only",
        "candidate_only",
    ]
    baseline_passed: bool | None
    candidate_passed: bool | None
    baseline_score: float | None
    candidate_score: float | None
    baseline_failure_category: Category | None
    candidate_failure_category: Category | None


class ComparisonReport(BaseModel):
    baseline_run: RunMetrics
    candidate_run: RunMetrics
    summary: Delta
    items: list[Difference]


@dataclass(frozen=True)
class Outcome:
    revision: int
    digest: str
    gold: Gold
    score: float | None
    category: Category | None
    error: bool
    completed_at: datetime

    @property
    def passed(self):
        return self.category is None if self.score is not None else None


def _error(task, code):
    code = code or ""
    if "TIMEOUT" in code or "INTERRUPTED" in code:
        return "timeout_or_system_error"
    if code == "EVIDENCE_INSUFFICIENT":
        return "retrieval_missing"
    if "CLARIF" in code or task.report.get("clarification_ok") is False:
        return "clarification_blocked"
    if task.execution_ids or code in {
        "EVAL_QUERY_FAILED",
        "EXECUTION_FAILED",
        "QUERY_EXECUTION_FAILED",
    }:
        return "execution_failed"
    if (
        "SQL" in code
        or code.startswith(("QUERY_PLAN", "VALIDATION"))
        or code in {"EVAL_MAPPING_UNAVAILABLE", "EVAL_JOIN_FANOUT", "QUERY_TARGET_INVALID"}
    ):
        return "sql_validation_failed"
    if code == "EVAL_EXPECTED_REJECTION_MISSING":
        return "result_mismatch"
    return "timeout_or_system_error"


def _outcome(task, gold, updated, status, code):
    # Each applicable dimension has equal weight. A partial recall earns partial credit.
    report = task.report
    checks = []
    if gold.references:
        checks.append(("retrieval_missing", report.get("recall") or 0))
    if gold.clarifications:
        checks.append(("clarification_blocked", int(report.get("clarification_ok") is True)))
    if gold.expected_answer:
        checks.append(("result_mismatch", int(report.get("answer_ok") is True)))
    if gold.gold_sql:
        checks.append(("result_mismatch", int(report.get("result_ok") is True)))
    if not checks or any(not 0 <= value <= 1 for _, value in checks):
        raise unavailable()
    error = status == "failed"
    if status == "unauthorized":
        score, category = None, None
    elif error:
        score, category = 0, _error(task, code)
    else:
        score = fmean(v for _, v in checks)
        category = next((k for k, v in checks if v < 1), None)
    return Outcome(
        task.revision,
        report.get("gold_digest", gold_digest(gold)),
        gold,
        score,
        category,
        error,
        _as_utc(updated),
    )


def _load(db, pid, uid, rid):
    batch = db.get(Batch, rid)
    if not batch or (batch.project_id, batch.user_id) != (pid, uid):
        raise missing()
    release = batch.snapshot.get("release_id")
    if not release or verified_release(
        db, pid, release, Build.storage_backend
    ).storage_backend != batch.snapshot.get("backend"):
        raise unavailable()
    # Outer joins prevent a missing or foreign job/revision from shrinking the denominator.
    query = (
        select(
            Task,
            CaseRevision.gold,
            BackgroundJob.updated_at,
            BackgroundJob.state,
            BackgroundJob.input_version,
            BackgroundJob.payload_json,
            ChatRun.run_id.label("turn"),
            (
                (ChatRun.project_id == pid)
                & (ChatRun.user_id == uid)
                & (ChatRun.release_id == release)
                & (ChatRun.backend == batch.snapshot["backend"])
                & ChatRun.is_evaluation.is_(True)
            ).label("matches_batch"),
        )
        .outerjoin(ChatRun, ChatRun.run_id == Task.turn_id)
        .outerjoin(
            CaseRevision,
            (Task.case_id == CaseRevision.case_id)
            & (Task.revision == CaseRevision.revision)
            & (CaseRevision.project_id == pid),
        )
        .outerjoin(
            BackgroundJob,
            (Task.job_id == BackgroundJob.job_id)
            & (BackgroundJob.project_id == pid)
            & (BackgroundJob.user_id == uid)
            & (BackgroundJob.kind == KIND),
        )
        .where(Task.run_id == rid)
        .order_by(Task.case_id)
    )
    items = {}
    incomplete = AppError.conflict("EVAL_NOT_COMPLETED", "评测轮次尚未完成")
    expected_backend = batch.snapshot["backend"]
    expected_version = f"{release}:{expected_backend}"
    for (
        task,
        raw,
        updated,
        state,
        job_input_version,
        job_payload_json,
        turn,
        matches_batch,
    ) in db.execute(query):
        if raw is None or updated is None:
            raise unavailable()
        try:
            job_payload = json.loads(job_payload_json or "{}")
        except (TypeError, ValueError):
            raise unavailable() from None
        if (
            not isinstance(job_payload, dict)
            or job_input_version != expected_version
            or job_payload.get("run_id") != rid
            or job_payload.get("case_id") != task.case_id
            or job_payload.get("release_id") != release
            or job_payload.get("backend") != expected_backend
        ):
            raise unavailable()
        status, code = effective_status(task, state)
        if status not in {"completed", "failed", "unauthorized"} or state not in {
            "succeeded",
            "failed",
            "needs_reconcile",
        }:
            raise incomplete
        if turn is None:
            # The worker may fail before _begin creates a turn. Never infer a score
            # or an authorization outcome from a missing turn.
            if status != "failed" or not isinstance(code, str) or not code.strip():
                raise unavailable()
        elif not matches_batch:
            raise unavailable()
        items[task.case_id] = _outcome(task, Gold.model_validate(raw), updated, status, code)
    if not items:
        raise incomplete
    return release, items


def _safe(value):
    try:
        return sanitize.question(value)
    except AppError:
        return "[已脱敏]"


def _safe_ref(ref):
    # Stable entity IDs can legitimately exceed the free-text token limit.
    from semantica_agent.modules.distillation.feedback import checked

    entity, _, anchor = ref.partition("#")
    if anchor and not (
        entity.startswith("knowledge:") and anchor.startswith("p") and anchor[1:].isdecimal()
    ):
        return _safe(ref)
    try:
        checked(entity, 200, identifier="ref")
    except AppError:
        return _safe(ref)
    return ref if not sanitize._SECRET.search(ref) else "[已脱敏]"


@router.get("/{run_id}/diagnostics")
def diagnostics(
    request: Request, response: Response, project_id: str, run_id: str
) -> ApiEnvelope[Diagnostics]:
    response.headers["Cache-Control"] = "no-store"
    uid = _uid(request, project_id)
    with read_snapshot(request.app.state.engine) as db:
        authorize(db, uid, project_id, "eval:manage", write=False)
        release, results = _load(db, project_id, uid, run_id)
    buckets = dict.fromkeys(ACTIONS, 0)
    refs = Counter()
    failures = []
    errors = 0
    for key, row in results.items():
        if not row.category:
            continue
        errors += row.error
        buckets[row.category] += 1
        entities = sorted({_safe_ref(ref) for ref in row.gold.references} - {"[已脱敏]"})
        refs.update(entities)
        failures.append(
            Failure(
                case_id=key,
                question=_safe(row.gold.question),
                failure_category=row.category,
                score=row.score,
                release_id=release,
                referenced_entities=entities,
                suggested_next_action=ACTIONS[row.category],
            )
        )
    return reply(
        request,
        Diagnostics(
            run_id=run_id,
            release_id=release,
            total=len(results),
            passed=sum(row.passed is True for row in results.values()),
            unauthorized=sum(row.score is None for row in results.values()),
            failed=len(failures) - errors,
            errors=errors,
            unfinished=0,
            failure_buckets=buckets,
            affected_refs=refs,
            items=failures,
        ),
    )


def _metrics(rid, release, rows):
    valid = [r for r in rows if r.score is not None]
    return RunMetrics(
        run_id=rid,
        release_id=release,
        completed_at=max(r.completed_at for r in rows),
        unauthorized=len(rows) - len(valid),
        pass_rate=fmean(r.passed for r in valid) if valid else None,
        avg_score=fmean(r.score for r in valid) if valid else None,
    )


def _compare(left, right):
    counts = Counter()
    items = []
    matched = []
    for key in sorted(left.keys() | right.keys()):
        a, b = left.get(key), right.get(key)
        if not a:
            status = "candidate_only"
        elif not b:
            status = "baseline_only"
        elif (a.revision, a.digest, a.gold) != (b.revision, b.digest, b.gold):
            status = "case_drifted"
        elif a.score is None or b.score is None:
            status = "unauthorized"
        else:
            matched.append((a, b))
            if a.passed == b.passed:
                status = "unchanged_pass" if a.passed else "unchanged_fail"
            else:
                status = "improved" if b.passed else "regressed"
        counts[status] += 1
        items.append(
            Difference(
                case_id=key,
                status=status,
                baseline_passed=a and a.passed,
                candidate_passed=b and b.passed,
                baseline_score=a and a.score,
                candidate_score=b and b.score,
                baseline_failure_category=a and a.category,
                candidate_failure_category=b and b.category,
            )
        )
    summary = Delta(
        matched_total=len(matched),
        improved=counts["improved"],
        regressed=counts["regressed"],
        unchanged_pass=counts["unchanged_pass"],
        unchanged_fail=counts["unchanged_fail"],
        case_drifted=counts["case_drifted"],
        baseline_only=counts["baseline_only"],
        candidate_only=counts["candidate_only"],
        pass_rate_delta=fmean(b.passed - a.passed for a, b in matched) if matched else None,
        avg_score_delta=fmean(b.score - a.score for a, b in matched) if matched else None,
    )
    return summary, items


@router.post("/compare")
def compare(
    request: Request, response: Response, project_id: str, payload: CompareRuns
) -> ApiEnvelope[ComparisonReport]:
    response.headers["Cache-Control"] = "no-store"
    uid = _uid(request, project_id)
    base, candidate = payload.baseline_eval_run_id, payload.candidate_eval_run_id
    with read_snapshot(request.app.state.engine) as db:
        authorize(db, uid, project_id, "eval:manage", write=False)
        v1, left = _load(db, project_id, uid, base)
        if base == candidate:
            raise AppError.invalid("EVAL_SAME_RUN", "请选择不同的评测轮次")
        v2, right = _load(db, project_id, uid, candidate)
        if v1 == v2:
            raise AppError.invalid("EVAL_SAME_RELEASE", "请选择不同的发布版本")
    summary, items = _compare(left, right)
    return reply(
        request,
        ComparisonReport(
            baseline_run=_metrics(base, v1, left.values()),
            candidate_run=_metrics(candidate, v2, right.values()),
            summary=summary,
            items=items,
        ),
    )
