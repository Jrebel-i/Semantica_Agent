"""A browser login grants exactly one version. SA tokens cannot grant approval."""

from datetime import datetime

from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import safe_request_id
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.models import Rollback
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import AuthSession
from semantica_agent.modules.iam.usecases import _as_utc, _record_audit, _utc_now
from semantica_agent.modules.mcp.models import McpSession
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.workspace.models import McpServiceAccount

from . import execution, plans
from .summary import PlanSummary, public_summary

router = APIRouter(prefix="/api/v1/chat", tags=["chat"])


class CliPlan(BaseModel):
    plan_id: str
    physical_request_id: str | None = None
    project_id: str
    sa_id: str
    sa_name: str
    created_at: datetime
    sql: str
    plan_summary: PlanSummary
    confirmed: bool


class CliPlans(BaseModel):
    items: list[CliPlan]


def rollback_marker(db, pid):
    return db.scalar(
        select(Rollback.rollback_id)
        .where(Rollback.project_id == pid)
        .order_by(Rollback.created_at.desc(), Rollback.rollback_id.desc())
        .limit(1)
    )


def eligible(db, plan):
    plans.require_active(db, plan)
    ctx = db.get(McpSession, plan.mcp_session)
    sa = db.get(McpServiceAccount, ctx.sa_id)
    meta = plan.cli_request
    v = plan.validation
    if (
        not ctx.initialized
        or sa.scope != "knowledge_and_query"
        or not meta
        or not v
        or not v.get("dependency_digest")
        or meta["sa_id"] != ctx.sa_id
        or meta["version"] != v["version"]
        or plan.slot != digest("mcp:" + ctx.session_hash)
        or meta["rollback"] != rollback_marker(db, plan.project_id)
        or v["expires_at"] <= _utc_now().timestamp()
        or v["sha256"] != digest(v["sql"])
    ):
        raise plans.stale()
    if v.get("request_type") == "physical_check":
        intent = plans.targets.purpose(db, plan)
        if not intent or any(v.get(k) != value for k, value in intent.items()):
            raise plans.stale()
    elif (
        v.get("request_type") != "business_metric"
        or not v.get("target_refs")
        or not ctx.active_clarification
    ):
        raise plans.stale()
    return sa


def grant_digest(plan):
    import json

    return digest(
        json.dumps(
            [
                plan.slot,
                plan.project_id,
                plan.user_id,
                plan.validation,
                plan.cli_request["input_digest"],
                plan.cli_request["sa_id"],
            ],
            sort_keys=True,
            ensure_ascii=False,
        )
    )


def check_grant(db, plan, row=None):
    eligible(db, plan)
    meta = plan.cli_request
    if not meta.get("credential") or meta.get("approval") != grant_digest(plan):
        raise AppError(
            status_code=409, code="QUERY_CONFIRMATION_REQUIRED", message="请本人在工作台确认该计划"
        )
    if row and (
        row.slot,
        row.version,
        row.user_id,
        row.project_id,
        row.validation,
        row.credential_digest,
    ) != (
        plan.slot,
        meta["version"],
        plan.user_id,
        plan.project_id,
        plan.validation,
        meta["credential"],
    ):
        raise plans.stale()


def _view(plan, sa):
    meta = plan.cli_request
    return CliPlan(
        plan_id=meta["version"],
        physical_request_id=meta.get("request_id"),
        project_id=plan.project_id,
        sa_id=sa.sa_id,
        sa_name=sa.name_suffix,
        created_at=meta["created_at"],
        sql=plan.validation["sql"],
        plan_summary=public_summary(plan.validation),
        confirmed=meta.get("approval") == grant_digest(plan),
    )


def _owner(request, pid):
    from semantica_agent.modules.chat.router import _actor, resolve_project_scope

    actor = _actor(request)
    if resolve_project_scope(request, pid) != pid:
        raise plans.stale()
    require_permission(actor, "ask:chat", project_id=pid)
    return actor


def require_login(db, session_id, uid, *, lock=False):
    login = db.get(AuthSession, session_id, with_for_update=lock)
    if (
        not login
        or login.user_id != uid
        or login.revoked_at
        or _as_utc(login.expires_at) <= _utc_now()
    ):
        raise plans.stale()


def lock_owner(db, actor, plan):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    db.get(Project, plan.project_id, with_for_update=True)
    require_login(db, actor.session_id, actor.user.user_id, lock=True)
    ctx = db.get(McpSession, plan.mcp_session, with_for_update=True)
    if not ctx or not db.get(McpServiceAccount, ctx.sa_id, with_for_update=True):
        raise plans.stale()
    live = db.get(plans.QueryPlan, plan.slot, with_for_update=True)
    if (
        not live
        or live.revision != plan.revision
        or live.user_id != actor.user.user_id
        or live.project_id != plan.project_id
        or live.mcp_session != ctx.session_hash
    ):
        raise plans.stale()
    return live


def _owned(db, uid, pid):
    p = plans.QueryPlan
    return db.scalars(
        select(p).where(
            p.user_id == uid,
            p.project_id == pid,
            p.cli_request.is_not(None),
            p.validation.is_not(None),
            p.mcp_session.is_not(None),
        )
    )


@router.get("/plans")
def listing(request: Request, project_id: str) -> ApiEnvelope[CliPlans]:
    from semantica_agent.modules.chat.router import _reply

    actor = _owner(request, project_id)
    uid = actor.user.user_id
    items = []
    state = request.app.state
    scopes = {}
    marker = None
    with create_session_factory(state.engine)() as db:
        for plan in _owned(db, uid, project_id):
            try:
                if plan.cli_request.get("login_id", actor.session_id) != actor.session_id:
                    continue
                sa = eligible(db, plan)
                if plan.cli_request.get("approval"):
                    if not marker:
                        _, marker = execution.personal(state.engine, state.settings, uid)
                    if marker != plan.cli_request["credential"]:
                        continue
                if plan.release_id not in scopes:
                    scopes[plan.release_id] = plans.submission_scope(db, state.settings, plan)
                plans.verify_scope(plan, scopes[plan.release_id])
                items.append(_view(plan, sa))
            except AppError:
                continue
    return _reply(request, CliPlans(items=sorted(items, key=lambda i: i.created_at, reverse=True)))


@router.post("/plans/{plan_id}/confirm")
def confirm(
    request: Request, project_id: str, plan_id: str, payload: execution.Confirmation
) -> ApiEnvelope[CliPlan]:
    from semantica_agent.modules.chat.router import _reply

    actor = _owner(request, project_id)
    uid = actor.user.user_id
    state = request.app.state
    factory = create_session_factory(state.engine)
    with factory() as db:
        matches = [p for p in _owned(db, uid, project_id) if p.validation["version"] == plan_id]
        if (
            len(matches) != 1
            or payload.version != plan_id
            or payload.sha256 != matches[0].validation["sha256"]
        ):
            raise plans.stale()
        plan = matches[0]
        eligible(db, plan)
        db.expunge(plan)
    plans.recheck(state, plan)
    _, marker = execution.personal(state.engine, state.settings, uid)
    with factory.begin() as db:
        live = lock_owner(db, actor, plan)
        if live.cli_request.get("login_id", actor.session_id) != actor.session_id:
            raise plans.stale()
        sa = eligible(db, live)
        plans.verify_submission(db, state.settings, live)
        if live.cli_request.get("approval"):
            if live.cli_request.get("credential") != marker or live.cli_request[
                "approval"
            ] != grant_digest(live):
                raise plans.stale()
            return _reply(request, _view(live, sa))
        live.cli_request = dict(live.cli_request, credential=marker, approval=grant_digest(live))
        _record_audit(
            db,
            action="cli_query_confirm",
            outcome="authorized",
            actor_user_id=uid,
            session_id=sa.sa_id,
            request_id=safe_request_id(request),
            category="query",
            project_id=project_id,
            target_id=plan_id,
            release_id=live.release_id,
            reason_code=project_id,
            now=_utc_now(),
        )
        result = _view(live, sa)
    return _reply(request, result)
