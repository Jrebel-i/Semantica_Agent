"""Personal query confirmation. The only external submitter is the leased worker."""

from datetime import datetime
from typing import Annotated, Literal
from uuid import uuid4

import sqlalchemy as sa
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, BigInteger, DateTime, ForeignKey, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import current_request_id
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory, database_session
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.chat.models import ChatRun
from semantica_agent.modules.credentials.usecases import (
    PURPOSE_USER_DTB_DEV_KEY,
    resolve_credential_secret,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _record_audit, _utc_now
from semantica_agent.modules.jobs.usecases import SubmitJobInput, submit_job_in_session

from .plans import (
    QueryPlan,
    evaluation_run,
    recheck,
    require_active,
    stale,
    verify_submission,
    web_plan,
    web_slot,
)
from .summary import public_summary
from .targets import turn_scope
from .web import ValidationResult

IN_PROGRESS = ("queued", "submitting", "polling")


class ResultCleanup(Base):
    """Survives session deletion. Never holds SQL, rows, or a user-provided path."""

    __tablename__ = "query_result_cleanup"
    token: Mapped[str] = mapped_column(String(32), primary_key=True)
    query_exec_id: Mapped[str] = mapped_column(String(32))
    due: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


def schedule_removal(db, key, manifest):
    db.add(ResultCleanup(token=manifest["token"], query_exec_id=key, due=_utc_now()))


class Execution(Base):
    __tablename__ = "query_executions"
    __table_args__ = (
        Index("ix_execution_expiry", "result_expires_at"),
        Index("ix_execution_slot", "slot", "created_at"),
    )
    query_exec_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    slot: Mapped[str] = mapped_column(ForeignKey("query_plans.slot", ondelete="CASCADE"))
    version: Mapped[str] = mapped_column(String(32), unique=True)
    user_id: Mapped[str] = mapped_column(String(64))
    project_id: Mapped[str] = mapped_column(String(64))
    origin_request_id: Mapped[str | None] = mapped_column(String(64))
    release_id: Mapped[str | None] = mapped_column(String(64))
    job_id: Mapped[str] = mapped_column(String(64), unique=True)
    credential_digest: Mapped[str] = mapped_column(String(64))
    validation: Mapped[dict] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(16))
    query_key: Mapped[str | None] = mapped_column(String(128))
    error_code: Mapped[str | None] = mapped_column(String(64))
    analysis: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    result_manifest: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    result_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    row_count: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: str = Field(pattern=r"^[0-9a-f]{32}$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ResultPreview(BaseModel):
    columns: list[str]
    preview: list[dict[str, str | None]]
    expires_at: datetime


NumberText = Annotated[str, Field(pattern=r"^-?[0-9]+(?:\.[0-9]+)?$", max_length=512)]


class Aggregate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: str
    count: int = Field(ge=0)
    nulls: int = Field(ge=0)
    sum: NumberText | None
    min: NumberText | None
    max: NumberText | None
    mean: NumberText | None


class QueryAnalysis(BaseModel):
    query_exec_id: str
    total_rows: int
    status: Literal["running", "failed", "completed"]
    columns: list[Aggregate]
    error_code: str | None


def analysis_view(row):
    if not row.analysis:
        return None
    data = QueryAnalysis.model_validate(row.analysis)
    if data.status == "running" and _utc_now().timestamp() - row.analysis["started"] >= 600:
        return data.model_copy(update=dict(status="failed", error_code="ANALYSIS_INTERRUPTED"))
    return data


class QueryExecution(BaseModel):
    request_type: Literal["business_metric", "physical_check", "unknown"] = "unknown"
    target_names: list[str] = []
    analysis: QueryAnalysis | None = None
    result: ResultPreview | None = None
    query_exec_id: str
    version: str
    status: Literal["queued", "submitting", "polling", "completed", "failed", "unknown"]
    error_code: str | None
    created_at: datetime
    row_count: int | None
    elapsed_ms: int
    sql: str
    dialect: str


class Queries(BaseModel):
    plan: ValidationResult | None
    executions: list[QueryExecution]


def personal(engine, settings, uid):
    credential = resolve_credential_secret(
        engine, settings, owner_type="user", owner_id=uid, purpose=PURPOSE_USER_DTB_DEV_KEY
    )
    return credential.secret, digest(credential.credential_id + ":" + credential.secret)


def audit(db, row, stage, outcome):
    _record_audit(
        db,
        action="query_" + stage,
        actor_user_id=row.user_id,
        session_id=row.query_exec_id,
        outcome=outcome,
        category="query",
        project_id=row.project_id,
        target_id=row.query_exec_id,
        release_id=row.release_id,
        request_id=(
            row.origin_request_id
            if stage in {"submit", "complete", "fail", "download"}
            else current_request_id.get()
        )
        or row.origin_request_id
        or row.query_exec_id,
        now=_utc_now(),
        reason_code=row.project_id,
    )
    db.flush()


def verified_analysis(settings, row):
    from . import result_store

    current = analysis_view(row)
    if current and current.status == "completed":
        with result_store.verified_file(
            settings, row.query_exec_id, row.result_manifest, "parquet"
        ):
            pass
    return current


def _view(settings, row):
    created = _as_utc(row.created_at)
    preview = None
    if (
        row.status == "completed"
        and row.result_manifest
        and row.result_expires_at
        and _as_utc(row.result_expires_at) > _utc_now()
    ):
        preview = ResultPreview(
            columns=row.result_manifest["columns"],
            preview=row.result_manifest["preview"][:20],
            expires_at=_as_utc(row.result_expires_at),
        )
    try:
        analysis = verified_analysis(settings, row) if preview else None
    except (AppError, OSError, ValueError):
        analysis = preview = None
    return QueryExecution(
        result=preview,
        analysis=analysis,
        query_exec_id=row.query_exec_id,
        version=row.version,
        status=row.status,
        error_code=row.error_code,
        created_at=created,
        row_count=row.row_count,
        elapsed_ms=max(0, int((_as_utc(row.updated_at) - created).total_seconds() * 1000)),
        request_type=row.validation.get("request_type", "unknown"),
        target_names=row.validation.get("target_names", []),
        sql=row.validation["sql"],
        dialect=row.validation["dialect"],
    )


def _owned_plan(db, uid, slot, pid=None, *, lock=False):
    plan = web_plan(db, uid, slot, pid, lock=lock)
    run_id = db.scalar(
        sa.select(ChatRun.run_id).where(
            *turn_scope(plan), ChatRun.is_evaluation.is_(False), ChatRun.status == "completed"
        )
    )
    if run_id is None:
        raise stale()
    return plan


def evaluation_target(settings, uid):
    if (
        not settings
        or not settings.evaluation_data_version
        or settings.evaluation_user_id != uid
        or settings.evaluation_gateway_url != settings.dtb_gateway_base_url
        or settings.evaluation_gateway_env != settings.dtb_gateway_env
    ):
        return None
    return digest(f"{uid}|{settings.dtb_gateway_base_url}|{settings.dtb_gateway_env}")


def require_evaluation(db, settings, plan):
    run = evaluation_run(db, plan)
    version = getattr(settings, "evaluation_data_version", None)
    if (
        not version
        or not (target := evaluation_target(settings, run.user_id))
        or (run.context_manifest or {}).get("evaluation_target") != target
        or not version.strip()
        or (run.context_manifest or {}).get("evaluation_data_version") != version
        or run.status != "completed"
        or not plan.validation
        or plan.validation["dialect"] != run.dialect
        or plan.validation["release_id"] != run.release_id
        or plan.validation["sha256"] != digest(plan.validation["sql"])
        or plan.validation["selected_refs"] != plan.selected_refs
    ):
        raise stale()
    return run


def active_plan(db, row, settings=None, *, polling=False):
    from semantica_agent.modules.projects.models import Project

    db.get(Project, row.project_id, with_for_update=True)
    plan = db.get(QueryPlan, row.slot, with_for_update=True)
    if plan and plan.mcp_session:
        from .cli_plans import check_grant

        check_grant(db, plan, row)
    elif plan and (plan.chat_session or "").startswith("eval_"):
        run = require_evaluation(db, settings, plan)
        if (row.user_id, row.project_id, row.release_id) != (
            run.user_id,
            run.project_id,
            run.release_id,
        ):
            raise stale()
    else:
        plan = _owned_plan(db, row.user_id, row.slot, row.project_id, lock=True)
    require_active(db, plan)
    if (
        not plan.validation
        or plan.validation != row.validation
        or plan.validation["version"] != row.version
        or (not polling and plan.validation["expires_at"] <= _utc_now().timestamp())
    ):
        raise stale()
    return plan


# Reuse the statement shapes only. Every read binds the live owner and message slot.
_OWNED = sa.select(Execution).where(
    Execution.slot == sa.bindparam("slot"),
    Execution.project_id == sa.bindparam("pid"),
    Execution.user_id == sa.bindparam("uid"),
)
_HISTORY = _OWNED.order_by(Execution.created_at.desc())
_IDS = _OWNED.with_only_columns(Execution.query_exec_id).correlate(None)
_REPLAY = _IDS.where(Execution.version == sa.bindparam("version")).scalar_subquery()
_PENDING = (
    _IDS.where(Execution.status.in_(("unknown", *IN_PROGRESS)))
    .order_by(Execution.created_at.desc())
    .limit(1)
    .scalar_subquery()
)
_PRIOR = _OWNED.where(Execution.query_exec_id == sa.func.coalesce(_REPLAY, _PENDING))


def _scope(plan):
    return dict(slot=plan.slot, pid=plan.project_id, uid=plan.user_id)


def history(state, actor, sid, mid, pid):
    with database_session(state.engine) as db:
        plan = _owned_plan(db, actor.user.user_id, web_slot(sid, mid), pid)
        require_permission(actor, "ask:chat", project_id=plan.project_id)
        rows = db.scalars(_HISTORY, _scope(plan))
        result = Queries(plan=None, executions=[_view(state.settings, r) for r in rows])
        v = plan.validation
        if v and "checks" in v and v.get("dependency_digest"):
            result.plan = ValidationResult(
                valid=True,
                checks=v["checks"],
                errors=[],
                normalized_sql=v["sql"],
                dialect=v["dialect"],
                plan_summary=public_summary(v),
            )
        return result


def _prior(settings, db, plan, payload):
    # One snapshot, one row. A version is unique and takes priority over any blocker.
    row = db.scalar(_PRIOR, dict(_scope(plan), version=payload.version))
    if row and row.version == payload.version:
        if row.validation != plan.validation or row.validation["sha256"] != payload.sha256:
            raise stale()
        return _view(settings, row)
    if row and row.status == "unknown":
        raise AppError.conflict("QUERY_SUBMIT_UNKNOWN", "提交结果未知，禁止重复取数")
    if row:
        raise AppError.conflict("QUERY_IN_PROGRESS", "已有查询正在处理")
    if (
        not plan.validation
        or "checks" not in plan.validation
        or (plan.validation["version"], plan.validation["sha256"])
        != (payload.version, payload.sha256)
    ):
        raise stale()
    return None


def confirm(state, actor, sid, mid, pid, payload):
    factory = create_session_factory(state.engine)
    uid = actor.user.user_id
    slot = web_slot(sid, mid)
    with factory() as db:
        plan = _owned_plan(db, uid, slot, pid)
        require_permission(actor, "ask:chat", project_id=plan.project_id)
        _prior(state.settings, db, plan, payload)
        db.expunge(plan)
    recheck(state, plan)
    _, marker = personal(state.engine, state.settings, uid)
    with factory.begin() as db:
        if db.get_bind().dialect.name == "sqlite":
            db.execute(
                sa.update(QueryPlan)
                .where(QueryPlan.slot == slot)
                .values(revision=QueryPlan.revision)
            )
        from semantica_agent.modules.projects.models import Project

        db.get(Project, plan.project_id, with_for_update=True)
        live = _owned_plan(db, uid, slot, pid, lock=True)
        if live.revision != plan.revision or live.validation != plan.validation:
            raise stale()
        require_active(db, live)
        verify_submission(db, state.settings, live)
        if prior := _prior(state.settings, db, live, payload):
            return prior
        return _view(state.settings, enqueue(db, live, marker))


def enqueue(db, plan, marker, *, evaluation_settings=None):
    uid = plan.user_id
    now = _utc_now()
    row = Execution(
        query_exec_id=uuid4().hex,
        slot=plan.slot,
        user_id=uid,
        project_id=plan.project_id,
        version=plan.validation["version"],
        validation=plan.validation,
        origin_request_id=current_request_id.get(),
        release_id=plan.release_id,
        status="queued",
        credential_digest=marker,
        created_at=now,
        updated_at=now,
    )
    active_plan(db, row, evaluation_settings)
    job = submit_job_in_session(
        db,
        SubmitJobInput(
            project_id=row.project_id,
            kind="query.execute",
            dedupe_key=row.version,
            payload={"query_exec_id": row.query_exec_id},
        ),
        user_id=uid,
    )
    row.job_id = job.job_id
    db.add(row)
    if plan.chat_session and not evaluation_settings:
        from ..distillation.interaction_traces import record_web_execution

        record_web_execution(db, plan, row)
    audit(db, row, "confirm", "authorized")
    return row


def check_session_deletion(db, sid, *, cli=False):
    """Serialize against confirmation before cascading the session's plan slots."""
    bound = QueryPlan.mcp_session if cli else QueryPlan.chat_session
    if db.get_bind().dialect.name == "sqlite":
        db.execute(sa.update(QueryPlan).where(bound == sid).values(revision=QueryPlan.revision))
    slots = list(
        db.scalars(
            sa.select(QueryPlan.slot).where(bound == sid).order_by(QueryPlan.slot).with_for_update()
        )
    )
    if slots and db.scalar(
        sa.select(Execution.query_exec_id)
        .where(Execution.slot.in_(slots), Execution.status.in_(IN_PROGRESS))
        .limit(1)
    ):
        raise AppError.conflict("QUERY_IN_PROGRESS", "取数仍在处理中，请稍后再删除会话")
    files = db.execute(
        sa.select(Execution.query_exec_id, Execution.result_manifest).where(
            Execution.slot.in_(slots), Execution.result_manifest.is_not(None)
        )
    ).all()
    for key, manifest in files:
        schedule_removal(db, key, manifest)
    return [manifest["token"] for _, manifest in files]
