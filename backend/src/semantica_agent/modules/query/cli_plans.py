"""A browser login grants exactly one version. SA tokens cannot grant approval."""

from datetime import datetime

from fastapi import APIRouter, Request
from pydantic import BaseModel
from sqlalchemy import and_, or_, select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import reply, resolve_project_scope, safe_request_id
from semantica_agent.db.engine import create_session_factory, database_session
from semantica_agent.modules.builds.models import Rollback
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.dependencies import require_actor
from semantica_agent.modules.iam.models import AuthSession, IamUser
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


def eligible(db, plan, *, now=None):
    plans.require_active(db, plan, now=now)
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
        or v["expires_at"] <= (now or _utc_now()).timestamp()
        or v["sha256"] != digest(v["sql"])
    ):
        raise plans.stale()
    if v.get("request_type") == "physical_check" or meta.get("kind") == plans.targets.KIND:
        intent = plans.targets.purpose(db, plan, now=now)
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
        raise AppError.conflict("QUERY_CONFIRMATION_REQUIRED", "请本人在工作台确认该计划")
    if row and (
        row.slot != plan.slot
        or row.version != meta["version"]
        or row.user_id != plan.user_id
        or row.project_id != plan.project_id
        or row.validation != plan.validation
        or row.credential_digest != meta["credential"]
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
    actor = require_actor(request, project_id=pid)
    if resolve_project_scope(request, pid) != pid:
        raise plans.stale()
    require_permission(actor, "ask:chat", project_id=pid)
    return actor


def require_login(db, session_id, uid, *, lock=False, now=None):
    login = db.get(AuthSession, session_id, with_for_update=lock)
    if (
        not login
        or login.user_id != uid
        or login.revoked_at
        or _as_utc(login.expires_at) <= (now or _utc_now())
    ):
        raise plans.stale()


def lock_owner(db, actor, plan):
    if db.get_bind().dialect.name == "sqlite":
        db.connection().exec_driver_sql("BEGIN IMMEDIATE")
    db.get(Project, plan.project_id, with_for_update=True)
    user = db.get(IamUser, actor.user.user_id, with_for_update=True, populate_existing=True)
    if not user or user.status != "active":
        raise plans.stale()
    require_login(db, actor.session_id, actor.user.user_id, lock=True)
    ctx = db.get(McpSession, plan.mcp_session, with_for_update=True)
    if not ctx or not db.get(McpServiceAccount, ctx.sa_id, with_for_update=True):
        raise plans.stale()
    live = db.get(plans.QueryPlan, plan.slot, with_for_update=True, populate_existing=True)
    if (
        not live
        or live.revision != plan.revision
        or live.user_id != actor.user.user_id
        or live.project_id != plan.project_id
        or live.mcp_session != ctx.session_hash
    ):
        raise plans.stale()
    return live


def owner_slots(uid, pid):
    p = plans.QueryPlan
    return select(p).where(
        p.user_id == uid,
        p.project_id == pid,
        p.cli_request.is_not(None),
        p.mcp_session.is_not(None),
    )


def task_deadlines(db, settings, actor, pid, now):
    """Filter in SQL first, then check frozen dependencies against one live release."""
    from . import cli_business, cli_physical

    p = plans.QueryPlan
    m, v = p.cli_request, p.validation
    ts = int(now.timestamp())
    current = plans.current_id(db, pid)
    if not current:
        return
    candidates = owner_slots(actor.user.user_id, pid).where(
        p.release_id == current,
        m["approval"].as_string().is_(None),
        or_(m["login_id"].as_string().is_(None), m["login_id"].as_string() == actor.session_id),
        or_(
            and_(v.is_not(None), v["expires_at"].as_integer() > ts),
            and_(
                v.is_(None),
                m["kind"].as_string() == cli_business.KIND,
                m["status"].as_string() == "pending",
                m["expires_at"].as_integer() > ts,
            ),
            and_(
                v.is_(None),
                m["request_id"].as_string().is_not(None),
                m["physical"]["expires_at"].as_integer() > ts,
            ),
        ),
    )
    eligible_items = []
    for plan in db.scalars(candidates):
        meta = plan.cli_request
        try:
            if plan.validation:
                eligible(db, plan, now=now)
                kind, proof = "query_plan", plan.validation
            elif meta.get("kind") == cli_business.KIND:
                cli_business.check_pending(db, plan, now=now)
                kind, proof = "metric_purpose", meta
            else:
                cli_physical._card(db, plan, now=now)
                kind, proof = "physical_request", meta["physical"]
        except (AppError, KeyError, ValueError):
            continue
        eligible_items.append((plan, meta, kind, proof))
    if not eligible_items:
        return
    shared_scope = None
    shared_failed = False
    tables = set().union(*(plans.frozen_tables(plan) for plan, _, _, _ in eligible_items))
    extra_refs = set().union(
        *(
            set(plan.selected_refs) | set(proof.get("refs", ()))
            for plan, _, _, proof in eligible_items
        )
    )
    dependencies = {}
    for plan, meta, kind, proof in eligible_items:
        try:
            if shared_scope is None and not shared_failed:
                try:
                    shared_scope = plans.submission_scope(
                        db, settings, plan, tables=tables, extra_refs=extra_refs
                    )
                except AppError:
                    shared_failed = True
            scope = (
                shared_scope
                if shared_scope is not None
                else plans.submission_scope(db, settings, plan)
            )
            if meta.get("kind") == cli_business.KIND:
                cli_business.verify_proofs(meta, scope)
            if "refs" in proof:
                refs = frozenset(proof["refs"]) | frozenset(plan.selected_refs)
                cache_key = (scope.live_schema.schema_digest, refs)
                if cache_key not in dependencies:
                    dependencies[cache_key] = plans.targets.dependencies(
                        scope.manifest, refs, **scope.validation_args()
                    )
                if dependencies[cache_key] != proof["dependency_digest"]:
                    continue
            else:
                # Older physical cards predate the stored set of verified origins.
                result, _ = plans.validate(
                    scope.manifest,
                    proof["sql"],
                    proof["dialect"],
                    set(),
                    physical_scope=proof["scope"],
                    **scope.validation_args(),
                )
                if not result["valid"] or result["dependency_digest"] != proof["dependency_digest"]:
                    continue
        except (AppError, KeyError, ValueError):
            continue
        yield kind, proof["expires_at"]


def _validated(uid, pid):
    return owner_slots(uid, pid).where(plans.QueryPlan.validation.is_not(None))


def audit_decision(db, request, live, sa_id, action, target_id):
    _record_audit(
        db,
        action=action,
        outcome="authorized",
        actor_user_id=live.user_id,
        session_id=sa_id,
        request_id=safe_request_id(request),
        category="query",
        project_id=live.project_id,
        target_id=target_id,
        release_id=live.release_id,
        reason_code=live.project_id,
        now=_utc_now(),
    )


@router.get("/plans")
def listing(request: Request, project_id: str) -> ApiEnvelope[CliPlans]:
    actor = _owner(request, project_id)
    uid = actor.user.user_id
    items = []
    state = request.app.state
    marker = None
    with database_session(state.engine) as db:
        for plan in db.scalars(_validated(uid, project_id)):
            try:
                if plan.cli_request.get("login_id", actor.session_id) != actor.session_id:
                    continue
                sa = eligible(db, plan)
                if plan.cli_request.get("approval"):
                    if not marker:
                        _, marker = execution.personal(state.engine, state.settings, uid)
                    if marker != plan.cli_request["credential"]:
                        continue
                plans.verify_scope(plan, plans.submission_scope(db, state.settings, plan))
                items.append(_view(plan, sa))
            except AppError:
                continue
    return reply(request, CliPlans(items=sorted(items, key=lambda i: i.created_at, reverse=True)))


@router.post("/plans/{plan_id}/confirm")
def confirm(
    request: Request, project_id: str, plan_id: str, payload: execution.Confirmation
) -> ApiEnvelope[CliPlan]:
    actor = _owner(request, project_id)
    uid = actor.user.user_id
    state = request.app.state
    factory = create_session_factory(state.engine)
    with factory() as db:
        query = _validated(uid, project_id).where(
            plans.QueryPlan.validation["version"].as_string() == plan_id
        )
        matches = list(db.scalars(query.limit(2)))
        if (
            len(matches) != 1
            or payload.version != plan_id
            or matches[0].validation.get("version") != plan_id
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
            return reply(request, _view(live, sa))
        live.cli_request = dict(live.cli_request, credential=marker, approval=grant_digest(live))
        audit_decision(db, request, live, sa.sa_id, "cli_query_confirm", plan_id)
        result = _view(live, sa)
    return reply(request, result)
