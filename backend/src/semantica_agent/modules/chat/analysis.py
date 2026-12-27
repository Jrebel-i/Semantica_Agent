"""Run fixed aggregate calculations for one verified, personally owned result."""

from decimal import Decimal, localcontext
from uuid import uuid4

from fastapi import APIRouter, Request
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import reply
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.dependencies import require_actor
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.query import execution, result_store
from semantica_agent.modules.query.execution import Execution, QueryAnalysis, QueryPlan
from semantica_agent.modules.query.result_export import quarantine

from .producer import cancel_runtime
from .router import _owned, resolve_project_scope
from .sandbox import current_build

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
        raise AppError.not_found("QUERY_NOT_FOUND", "未找到本人执行结果")
    chat, _ = _owned(db, actor, sid, pid, write=True)
    chat.require_active()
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
    _, image = current_build(db, state.settings.chat_sandbox, "pi")
    return image


def _consistent(c):
    from .analyze_result import _mean

    # Both extrema must occur. Reserve one value for each opposite endpoint,
    # keeping enough digits to align their scales and multiply by the count.
    with localcontext(prec=len(c.min) + len(c.max) + len(str(c.count)) + 1):
        low, high, total = Decimal(c.min), Decimal(c.max), Decimal(c.sum)
        remaining = c.count - 1
        return (
            low <= high
            and low * remaining + high <= total <= high * remaining + low
            and Decimal(c.mean) == _mean(total, c.count)
        )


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
    actor = require_actor(request, project_id=pid)
    previous = None
    with factory.begin() as db:
        row = _authorized(db, key, pid, actor)
        pid = row.project_id
        manifest = row.result_manifest
        if row.analysis:
            try:
                current = execution.verified_analysis(state.settings, row)
            except (AppError, OSError, ValueError) as exc:
                raise result_store.invalid() from exc
            if current.status in ("completed", "running"):
                return reply(request, current)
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
            raise AppError.conflict("ANALYSIS_INTERRUPTED", "分析已中断")
        return row

    def authorize():
        current = require_actor(request, project_id=pid)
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
                request_header = header.copy()
                if "numeric_text" in manifest:
                    names = manifest["numeric_text"]
                    string_fields = {
                        name
                        for name, kind in zip(manifest["columns"], manifest["types"], strict=True)
                        if kind == "string"
                    }
                    if (
                        not isinstance(names, list)
                        or not names
                        or len(set(names) & string_fields) != len(names)
                    ):
                        raise result_store.invalid()
                    request_header["numeric_text"] = names
                result = state.chat_sandbox.run_analysis(attempt, request_header, stream, authorize)
                stats = _validate(result, header, manifest)
        except AppError:
            raise
        except Exception:
            stats = stats.model_copy(
                update=dict(status="failed", error_code="ANALYSIS_UNAVAILABLE")
            )
        actor = require_actor(request, project_id=pid)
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
    return reply(request, stats)
