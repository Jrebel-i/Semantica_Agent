"""Run fixed aggregate calculations for one verified, personally owned result."""

from decimal import Decimal, localcontext
from uuid import uuid4

from fastapi import APIRouter, Request
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.operations.models import AgentRunner
from semantica_agent.modules.operations.runners import _is_runner_selectable, active_build
from semantica_agent.modules.query import execution, result_store
from semantica_agent.modules.query.execution import Execution, QueryAnalysis, QueryPlan
from semantica_agent.modules.query.result_export import quarantine

from . import analysis_pod
from .producer import cancel_runtime
from .router import _actor, _owned, _reply, resolve_project_scope

router = APIRouter(prefix="/api/v1/chat/queries", tags=["chat"])


def _authorized(db, key, pid, actor):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    sid = db.scalar(
        select(QueryPlan.chat_session)
        .join(Execution, Execution.slot == QueryPlan.slot)
        .where(
            Execution.query_exec_id == key,
            Execution.user_id == actor.user.user_id,
            QueryPlan.user_id == actor.user.user_id,
            Execution.project_id == QueryPlan.project_id,
        )
    )
    if not sid:
        raise AppError(status_code=404, code="QUERY_NOT_FOUND", message="未找到本人执行结果")
    chat, _ = _owned(db, actor, sid, pid, write=True)
    if chat.lifecycle != "active":
        raise AppError(status_code=409, code="CHAT_ARCHIVED", message="请先恢复会话")
    row = db.get(Execution, key, with_for_update=True)
    if not row or row.project_id != chat.project_id:
        raise result_store.invalid()
    plan = execution._owned_plan(db, row.user_id, row.slot, row.project_id)
    if plan.chat_session != sid:
        raise result_store.invalid()
    if row.result_expires_at and _as_utc(row.result_expires_at) <= _utc_now():
        raise AppError(status_code=410, code="QUERY_RESULT_EXPIRED", message="结果已过期")
    if (
        row.status != "completed"
        or not row.result_expires_at
        or not row.result_manifest
        or row.result_manifest["rows"] != row.row_count
    ):
        raise result_store.invalid()
    return row


def _image(db, state):
    runner = db.get(AgentRunner, "pi")
    if not runner or not _is_runner_selectable(runner) or not state.settings.chat_sandbox:
        return None
    return state.settings.chat_sandbox.resolve("pi", active_build(runner))


def _consistent(c):
    from .analyze_result import _mean

    with localcontext(prec=224):
        total = Decimal(c.sum)
        return Decimal(c.min) * c.count <= total <= Decimal(c.max) * c.count and Decimal(
            c.mean
        ) == _mean(total, c.count)


def _validate(result, header, manifest):
    if (
        not isinstance(result, dict)
        or set(result) != set(header) | {"columns"}
        or type(result["total_rows"]) is not int
        or any(result[k] != v for k, v in header.items())
    ):
        raise ValueError
    stats = QueryAnalysis(
        query_exec_id=header["query_exec_id"],
        total_rows=header["total_rows"],
        status="completed",
        columns=result["columns"],
        error_code=None,
    )
    if [c.name for c in stats.columns] != manifest["columns"]:
        raise ValueError
    for c in stats.columns:
        if c.count + c.nulls != stats.total_rows:
            raise ValueError
        values = [c.sum, c.min, c.max, c.mean]
        if all(value is None for value in values):
            continue
        if not c.count or any(value is None for value in values) or not _consistent(c):
            raise ValueError
    return stats


def interrupt(db, sid):
    rows = db.scalars(
        select(Execution)
        .join(QueryPlan)
        .where(QueryPlan.chat_session == sid, Execution.analysis.is_not(None))
        .with_for_update()
    )
    attempts = []
    for row in rows:
        if row.analysis["status"] == "running":
            attempts.append(row.analysis["attempt"])
            row.analysis = dict(row.analysis, status="failed", error_code="ANALYSIS_INTERRUPTED")
    return attempts


@router.post("/{query_exec_id}/analyze")
def analyze(
    request: Request, query_exec_id: str, project_id: str | None = None
) -> ApiEnvelope[QueryAnalysis]:
    state = request.app.state
    factory = create_session_factory(state.engine)
    pid = resolve_project_scope(request, project_id)
    key = query_exec_id
    actor = _actor(request)
    previous = None
    with factory.begin() as db:
        row = _authorized(db, key, pid, actor)
        manifest = row.result_manifest
        if row.analysis:
            try:
                current = execution.verified_analysis(state.settings, row)
            except (AppError, OSError, ValueError) as exc:
                raise result_store.invalid() from exc
            if current.status in ("completed", "running"):
                return _reply(request, current)
            if row.analysis["status"] == "running":
                previous = row.analysis["attempt"]
        image = _image(db, state)
        attempt = "analysis_" + uuid4().hex
        stats = QueryAnalysis(
            query_exec_id=key,
            total_rows=row.row_count,
            status="running",
            columns=[],
            error_code=None,
        )
        row.analysis = dict(stats.model_dump(), attempt=attempt, started=_utc_now().timestamp())
        execution.audit(db, row, "analysis", "authorized")
    cancel_runtime(state, previous)

    def check(db, actor):
        row = _authorized(db, key, pid, actor)
        if (
            not row.analysis
            or row.analysis["attempt"] != attempt
            or row.analysis["status"] != "running"
            or row.result_manifest != manifest
            or execution.analysis_view(row).status != "running"
        ):
            raise AppError(status_code=409, code="ANALYSIS_INTERRUPTED", message="分析已中断")
        return row

    def authorize():
        current = _actor(request)
        with factory.begin() as db:
            check(db, current)
            return image if image and _image(db, state) == image else None

    header = dict(query_exec_id=key, sha256=manifest["parquet"], total_rows=stats.total_rows)
    try:
        try:
            try:
                stream = result_store.verified_file(state.settings, key, manifest, "parquet")
            except (AppError, FileNotFoundError, ValueError) as exc:
                quarantine(factory, key, manifest)
                raise result_store.invalid() from exc
            with stream:
                result = analysis_pod.run(state.chat_sandbox, attempt, header, stream, authorize)
                stats = _validate(result, header, manifest)
        except AppError:
            raise
        except Exception:
            stats = stats.model_copy(
                update=dict(status="failed", error_code="ANALYSIS_UNAVAILABLE")
            )
        actor = _actor(request)
        with factory.begin() as db:
            row = check(db, actor)
            if not image or image != _image(db, state):
                stats = stats.model_copy(
                    update=dict(status="failed", columns=[], error_code="ANALYSIS_UNAVAILABLE")
                )
            row.analysis = dict(stats.model_dump(), attempt=attempt)
            execution.audit(db, row, "analysis", stats.status)
    except AppError:
        with factory.begin() as db:
            row = db.get(Execution, key, with_for_update=True)
            if (
                row
                and row.analysis
                and row.analysis["attempt"] == attempt
                and row.analysis["status"] == "running"
            ):
                row.analysis = dict(
                    row.analysis, status="failed", error_code="ANALYSIS_INTERRUPTED"
                )
                execution.audit(db, row, "analysis", "failed")
        raise
    return _reply(request, stats)
