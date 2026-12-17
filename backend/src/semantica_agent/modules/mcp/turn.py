"""A live chat grant provides evidence and validation, never personal approval."""

from dataclasses import dataclass

from semantica_agent.core.request_context import extract_bearer_token
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.chat import grants
from semantica_agent.modules.chat.models import ChatRun, ChatSession
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.query import plans

HEADER = "X-Semantica-Run-Id"


@dataclass(frozen=True)
class TurnActor:
    run_id: str
    grant_hash: str
    owner_user_id: str
    project_id: str
    project_type: str
    release_id: str
    backend: str


def authorize(request, pid, scope):
    ids = request.headers.getlist(HEADER)
    if len(ids) != 1 or not 1 <= len(ids[0]) <= 32:
        raise grants._denied()
    with create_session_factory(request.app.state.engine)() as db:
        run, actor = grants._authorize(db, extract_bearer_token(request), "mcp", pid, ids[0])
        if run.is_evaluation or not run.release_id or not run.backend:
            raise grants._denied()
        if scope == "knowledge_and_query":
            require_permission(actor, "knowledge:assets", project_id=pid)
        return TurnActor(
            run.run_id,
            run.mcp_hash,
            run.user_id,
            pid,
            db.get(Project, pid).project_type,
            run.release_id,
            run.backend,
        )


def check(db, request, ctx):
    # Match stop, archive and deletion before taking the run lock.
    db.get(Project, ctx.project_id, with_for_update=True)
    run = db.get(ChatRun, ctx.run_id, with_for_update=True, populate_existing=True)
    if not run or run.mcp_hash != ctx.grant_hash or run.is_evaluation:
        raise grants._denied()
    return grants.verify(db, extract_bearer_token(request), "mcp", ctx.project_id, ctx.run_id)


def read_usage(db, run):
    from sqlalchemy import select

    from . import evidence
    from .models import TurnSession

    issued = db.scalar(select(TurnSession.evidence).where(TurnSession.run_id == run.run_id))
    return evidence.usage(issued or {})


def record_search(db, run, ctx):
    """Share gateway-issued C grants and usage with the live Web MCP connection."""
    from secrets import token_hex

    from sqlalchemy import select

    from . import evidence
    from .models import TurnSession

    grants = {k: v for k, v in ctx.evidence.items() if v["zone"] == "C"}
    if not grants:
        return
    # Caller holds the run lock, as does initialize. The runner may connect either first or last.
    session = db.scalar(
        select(TurnSession).where(TurnSession.run_id == run.run_id).with_for_update()
    )
    if not session:
        session = TurnSession(
            session_hash=token_hex(32),
            run_id=run.run_id,
            project_id=run.project_id,
            grant_hash=run.mcp_hash,
            user_id=run.user_id,
            release_id=run.release_id,
            backend=run.backend,
            initialized=False,
            protocol="pending",
            evidence={},
        )
        db.add(session)
    if session.grant_hash != run.mcp_hash:
        session.grant_hash = run.mcp_hash
        session.session_hash = token_hex(32)
        session.protocol = "pending"
        session.initialized = False
        session.decision = None
        session.searched_release = None
        session.evidence = {k: v for k, v in session.evidence.items() if k == evidence.USAGE}
    combined = {**session.evidence, **grants}
    # Recheck under the run lock in case MCP consumed more while the gateway read.
    evidence.charge(combined, evidence.usage(ctx.evidence))
    session.evidence = combined


def validation(state, ctx, args):
    with create_session_factory(state.engine)() as db:
        run = db.get(ChatRun, ctx.run_id)
        decision = ctx.decision or {}
        if (
            not run
            or decision.get("gap_id")
            or decision.get("blocked")
            or decision.get("query_hash") != digest(run.content.strip())
        ):
            raise plans.stale()
        if run.clarification:
            from semantica_agent.modules.chat.clarifications import selected

            choice = selected(run.clarification)
            if not choice["can_generate_sql"] or choice not in decision.get("options", []):
                raise plans.stale()
            refs = choice["selected_refs"]
        else:
            refs = plans._cli_refs(db, ctx)
        plan = plans.message_plan(
            db.get(ChatSession, run.session_id), run.message_id, ctx.release_id, refs
        )
        plans.require_active(db, plan)
    return plans.evaluate(state, plan, args["sql"], args["dialect"], ctx), plan


def clarify(request, db, ctx, args):
    from semantica_agent.modules.chat import choices, clarifications

    from .clarifications import _options, invalid

    if not (ctx.decision or {}).get("turn_id"):
        raise invalid()
    options = _options(request.app.state, ctx, args["options"])
    run = check(db, request, ctx)
    active = db.get(type(ctx), ctx.session_hash, populate_existing=True, with_for_update=True)
    if (
        not active
        or run.clarification
        or not ctx.decision.get("options")
        or ctx.decision.get("gap_id")
        or ctx.decision.get("query_hash") != digest(run.content.strip())
        or (run.context_manifest or {}).get("attachments")
        or any(option not in ctx.decision["options"] for option in options)
    ):
        raise invalid()
    decision = choices.Decision(options=options, question=ctx.decision["question"])
    refs = [
        dict(
            zone="A" if o["evidence_ref"].startswith("quick_base/") else "C", ref=o["evidence_ref"]
        )
        for o in options
    ]
    clarifications._claim(db, run)
    clarifications.pause(db, run, decision, refs, (), request.app.state.settings)
    return dict(
        clarification_id=run.run_id,
        question=decision.question,
        revision=0,
        selected_option_key=None,
        options=[
            {
                k: v
                for k, v in o.items()
                if k in {"key", "title", "description", "evidence_ref", "badge"}
            }
            for o in options
        ],
    )


def finish_gap(db, run, receipt):
    from semantica_agent.modules.chat import clarifications, journal

    clarifications._claim(db, run)
    journal.append(db, run, "gap.reported", gap_id=receipt["gap_id"], reason="本轮已登记知识缺口")
    journal.append(db, run, "run.completed")
