"""Server-owned validation slots. A validation is never a grant to execute a query."""

import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import JSON, ForeignKey, String
from sqlalchemy.orm import Mapped, Session, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.builds.usecases import current_id
from semantica_agent.modules.builds.views import read_release
from semantica_agent.modules.chat.models import ChatSession
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now, resolve_job_actor
from semantica_agent.modules.mcp.models import McpSession
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.workspace.models import McpServiceAccount

from .validation import validate


class QueryPlan(Base):
    __tablename__ = "query_plans"
    slot: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    release_id: Mapped[str] = mapped_column(String(32))
    mcp_session: Mapped[str | None] = mapped_column(
        ForeignKey("mcp_sessions.session_hash", ondelete="CASCADE"), unique=True
    )
    chat_session: Mapped[str | None] = mapped_column(
        ForeignKey("chat_sessions.session_id", ondelete="CASCADE")
    )
    message_id: Mapped[str | None] = mapped_column(String(64))
    selected_refs: Mapped[list] = mapped_column(JSON)
    validation: Mapped[dict | None] = mapped_column(JSON(none_as_null=True))
    revision: Mapped[int] = mapped_column(default=1)
    __mapper_args__ = {"version_id_col": revision}


def stale():
    return AppError(
        status_code=409, code="QUERY_PLAN_STALE", message="计划已过期或依据已变化，请重新校验"
    )


def web_slot(sid, mid):
    return digest(json.dumps(["chat", sid, mid]))


def message_plan(chat, message_id, release_id, selected_refs):
    """Called by the message producer, never populated from user-supplied review data."""
    return QueryPlan(
        slot=web_slot(chat.session_id, message_id),
        user_id=chat.owner_user_id,
        project_id=chat.project_id,
        release_id=release_id,
        chat_session=chat.session_id,
        message_id=message_id,
        selected_refs=sorted(selected_refs),
    )


def require_active(db, plan):
    actor = resolve_job_actor(db, user_id=plan.user_id, job_id=plan.slot)
    require_permission(actor, "ask:chat", project_id=plan.project_id)
    project = db.get(Project, plan.project_id)
    if (
        not project
        or project.status != "active"
        or project.project_type != "warehouse"
        or current_id(db, plan.project_id) != plan.release_id
    ):
        raise stale()
    if plan.mcp_session:
        ctx = db.get(McpSession, plan.mcp_session)
        sa = db.get(McpServiceAccount, ctx.sa_id) if ctx else None
        if (
            not sa
            or sa.revoked_at
            or _as_utc(sa.expires_at) <= _utc_now()
            or (sa.owner_user_id, sa.project_id) != (plan.user_id, plan.project_id)
            or (ctx.user_id, ctx.project_id, ctx.release_id)
            != (plan.user_id, plan.project_id, plan.release_id)
        ):
            raise stale()
    else:
        chat = db.get(ChatSession, plan.chat_session)
        if (
            not chat
            or chat.lifecycle != "active"
            or (chat.owner_user_id, chat.project_id) != (plan.user_id, plan.project_id)
        ):
            raise stale()


def evaluate(state, plan, sql, dialect, context=None):
    release = read_release(
        state.engine,
        state.settings,
        plan.project_id,
        user_id=plan.user_id,
        release_id=plan.release_id,
    )
    if context is not None:
        from semantica_agent.modules.mcp.evidence import bind

        bind(context, release)
    result, refs = validate(release.manifest, sql, dialect, set(plan.selected_refs))
    plan.validation = None
    if result["valid"]:
        normalized = result["normalized_sql"]
        plan.validation = dict(
            version=uuid4().hex,
            dialect=dialect,
            sql=normalized,
            sha256=digest(normalized),
            release_id=release.release_id,
            manifest=release.manifest_digest,
            mapping_commit=release.manifest["c_commit"],
            batch=release.manifest["b_version"],
            selected_refs=plan.selected_refs,
            refs=refs,
            preview_limit=20,
            expires_at=int((_utc_now() + timedelta(minutes=15)).timestamp()),
        )
    return result


def cli_validation(state, context, args):
    slot = digest("mcp:" + context.session_hash)
    with Session(state.engine, expire_on_commit=False) as db, db.begin():
        version = context.release_id or current_id(db, context.project_id)
        if not version:
            raise stale()
        plan = db.get(QueryPlan, slot, with_for_update=True)
        if plan:
            if (plan.user_id, plan.project_id, plan.mcp_session) != (
                context.user_id,
                context.project_id,
                context.session_hash,
            ):
                raise stale()
            plan.validation = None
            plan.revision += 1
        else:
            plan = QueryPlan(
                slot=slot,
                user_id=context.user_id,
                project_id=context.project_id,
                release_id=version,
                mcp_session=context.session_hash,
                selected_refs=[],
            )
    if (plan.user_id, plan.project_id, plan.release_id) != (
        context.user_id,
        context.project_id,
        version,
    ):
        raise stale()
    result = evaluate(state, plan, args["sql"], args["dialect"], context)
    return result, plan


def _current_plan(state, plan):
    with Session(state.engine) as db:
        live = db.get(QueryPlan, plan.slot)
        if (
            not live
            or not live.validation
            or live.validation != plan.validation
            or live.revision != plan.revision
        ):
            raise stale()
        require_active(db, live)
        db.expunge(live)
    old = live.validation
    if old["expires_at"] <= _utc_now().timestamp():
        raise stale()
    return live


def recheck(state, plan):
    """Read current grants and slot twice. Execution must also atomically claim this version."""
    live = _current_plan(state, plan)
    old = live.validation
    result = evaluate(state, live, old["sql"], old["dialect"])
    if not live.validation or any(
        v != live.validation[k] for k, v in old.items() if k not in {"version", "expires_at"}
    ):
        raise stale()
    _current_plan(state, plan)
    return result
