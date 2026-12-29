"""An owner declaration occupies the session slot but grants no execution rights."""

import json
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import reply
from semantica_agent.db.engine import create_session_factory, database_session
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.iam.models import IamRole, IamUser
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.mcp.models import McpSession
from semantica_agent.modules.projects.models import ProjectMember
from semantica_agent.modules.workspace.models import McpServiceAccount

from . import cli_plans, plans
from .summary import PhysicalScope

router = APIRouter(prefix="/api/v1/chat/physical-requests", tags=["chat"])


class PhysicalRequest(BaseModel):
    request_id: str
    project_id: str
    sa_id: str
    sa_name: str
    release_id: str
    sql: str
    sql_sha256: str
    dialect: Literal["Doris", "Presto"]
    scope: list[PhysicalScope]
    expires_at: int


class PhysicalRequests(BaseModel):
    items: list[PhysicalRequest]


class PurposeDecision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    sha256: str = Field(pattern="^[0-9a-f]{64}$")


def _unknown(ctx, plan):
    decision = ctx.decision or {}
    return (
        ctx.initialized
        and ctx.searched_release == plan.release_id
        and not ctx.active_clarification
        and not plan.selected_refs
        and decision.get("turn_id")
        and decision.get("can_generate_sql")
        and not any(
            decision.get(k)
            for k in ("business_context", "options", "selected_refs", "blocked", "gap_id")
        )
    )


def _binding(db, ctx, plan, meta):
    # Re-granting access must not revive an old declaration. Ignore unrelated members.
    user = db.get(IamUser, plan.user_id)
    member = db.get(ProjectMember, (plan.project_id, plan.user_id))
    roles = {user.role_id}
    if member:
        roles.add(member.role_id)
    versions = [(role, db.get(IamRole, role).version) for role in sorted(roles)]
    return digest(
        json.dumps(
            [
                plan.user_id,
                plan.project_id,
                plan.release_id,
                plan.mcp_session,
                ctx.sa_id,
                ctx.decision["turn_id"],
                user.updated_at.isoformat(),
                member.updated_at.isoformat() if member else None,
                versions,
                cli_plans.rollback_marker(db, plan.project_id),
                meta["input_digest"],
                meta["physical"],
            ],
            sort_keys=True,
        )
    )


def issue(db, ctx, plan, result, *, scope, refs, meta):
    sa = db.get(McpServiceAccount, ctx.sa_id)
    if not _unknown(ctx, plan) or not sa or sa.scope != "knowledge_and_query":
        return
    sql = result["normalized_sql"]
    meta["physical"] = dict(
        nonce=uuid4().hex,
        sql=sql,
        sql_sha256=digest(sql),
        dialect=result["dialect"],
        scope=scope,
        expires_at=int(_utc_now().timestamp()) + 900,
        dependency_digest=result["dependency_digest"],
        refs=refs,
    )
    meta["request_id"] = _binding(db, ctx, plan, meta)
    plan.cli_request = meta
    result.update(
        physical_request_id=meta["request_id"],
        reason="请本人在工作台澄清独立物理核查目的，再另行确认实际计划。",
    )


def _check(db, ctx, plan, *, now=None):
    meta = plan.cli_request
    if meta.get("kind") == plans.targets.KIND or not meta.get("physical"):
        raise plans.stale()
    card = meta["physical"]
    sa = db.get(McpServiceAccount, ctx.sa_id)
    if (
        not _unknown(ctx, plan)
        or plan.slot != digest("mcp:" + ctx.session_hash)
        or not sa
        or sa.scope != "knowledge_and_query"
        or meta["sa_id"] != ctx.sa_id
        or card["expires_at"] <= (now or _utc_now()).timestamp()
        or digest(card["sql"]) != card["sql_sha256"]
        or meta["request_id"] != _binding(db, ctx, plan, meta)
    ):
        raise plans.stale()
    return sa


def declared(db, ctx, plan, *, now=None):
    meta = plan.cli_request or {}
    if not meta.get("physical") or not meta.get("login_id"):
        return None
    _check(db, ctx, plan, now=now)
    cli_plans.require_login(db, meta["login_id"], plan.user_id, now=now)
    card = meta["physical"]
    v = plan.validation
    if v and (
        v["sql"] != card["sql"]
        or v["sha256"] != card["sql_sha256"]
        or v["dialect"] != card["dialect"]
        or v["expires_at"] > card["expires_at"]
        or v["dependency_digest"] != card["dependency_digest"]
    ):
        raise plans.stale()
    return card["scope"], [meta["request_id"], meta["login_id"]]


def _pending(uid, pid):
    p = plans.QueryPlan
    return cli_plans.owner_slots(uid, pid).where(
        p.validation.is_(None), p.cli_request["request_id"].as_string().is_not(None)
    )


def _card(db, plan, *, now=None):
    plans.require_active(db, plan, now=now)
    meta = plan.cli_request
    if plan.validation or meta.get("login_id"):
        raise plans.stale()
    sa = _check(db, db.get(McpSession, plan.mcp_session), plan, now=now)
    return PhysicalRequest(
        request_id=meta["request_id"],
        project_id=plan.project_id,
        release_id=plan.release_id,
        sa_id=sa.sa_id,
        sa_name=sa.name_suffix,
        **meta["physical"],
    )


@router.get("")
def pending(request: Request, project_id: str) -> ApiEnvelope[PhysicalRequests]:
    actor = cli_plans._owner(request, project_id)
    items = []
    with database_session(request.app.state.engine) as db:
        for plan in db.scalars(_pending(actor.user.user_id, project_id)):
            try:
                card = _card(db, plan)
                scope = plans.submission_scope(db, request.app.state.settings, plan)
                result, _ = plans.validate(
                    scope.manifest,
                    card.sql,
                    card.dialect,
                    set(),
                    physical_scope=plan.cli_request["physical"]["scope"],
                    **scope.validation_args(),
                )
                if (
                    result["valid"]
                    and result["dependency_digest"]
                    == plan.cli_request["physical"]["dependency_digest"]
                ):
                    items.append(card)
            except AppError:
                continue
    return reply(request, PhysicalRequests(items=items))


@router.post("/{request_id}/{action}")
def resolve_purpose(
    request: Request,
    project_id: str,
    request_id: str,
    action: Literal["declare", "cancel"],
    payload: PurposeDecision,
) -> ApiEnvelope[cli_plans.CliPlan | None]:
    state = request.app.state
    actor = cli_plans._owner(request, project_id)
    uid = actor.user.user_id
    factory = create_session_factory(state.engine)
    with factory() as db:
        plan = db.scalar(
            _pending(uid, project_id).where(
                plans.QueryPlan.cli_request["request_id"].as_string() == request_id
            )
        )
        if not plan or (card := _card(db, plan)).sql_sha256 != payload.sha256:
            raise plans.stale()
        db.expunge(plan)
    if action == "declare":
        plan.cli_request = dict(plan.cli_request, login_id=actor.session_id)
        result = plans.evaluate(state, plan, card.sql, card.dialect)
        if not plan.validation:
            raise AppError.conflict(
                "QUERY_TARGET_INVALID", " · ".join(result["errors"]) or "无法核验物理范围"
            )
        plan.validation["expires_at"] = min(plan.validation["expires_at"], card.expires_at)
    response = None
    with factory.begin() as db:
        live = cli_plans.lock_owner(db, actor, plan)
        if _card(db, live) != card:
            raise plans.stale()
        if action == "cancel":
            live.cli_request = None
        else:
            live.validation = plan.validation
            live.cli_request = dict(
                live.cli_request, login_id=actor.session_id, version=live.validation["version"]
            )
            sa = cli_plans.eligible(db, live)
            plans.verify_submission(db, state.settings, live)
            response = cli_plans._view(live, sa)
        cli_plans.audit_decision(
            db, request, live, card.sa_id, "cli_physical_" + action, request_id
        )
    return reply(request, response)
