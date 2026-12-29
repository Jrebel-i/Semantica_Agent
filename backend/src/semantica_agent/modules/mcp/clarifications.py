"""One live clarification per authenticated CLI session. Only the web owner can choose."""

import json
import re
from uuid import uuid4

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.orm.exc import StaleDataError

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    reply,
    resolve_project_scope,
)
from semantica_agent.db.engine import create_session_factory, database_session
from semantica_agent.modules.builds.pg_retention import pin_release
from semantica_agent.modules.builds.policy import digest
from semantica_agent.modules.builds.views import read_for_search
from semantica_agent.modules.distillation.feedback import checked
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.dependencies import require_actor
from semantica_agent.modules.iam.usecases import (
    _utc_now,
    resolve_job_actor,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.query.plans import invalidate_cli
from semantica_agent.modules.workspace.models import McpServiceAccount

from . import evidence
from .models import CliClarification, McpSession

router = APIRouter(prefix="/api/v1/chat/clarifications", tags=["chat"])


class CliOption(BaseModel):
    key: str
    title: str
    description: str
    evidence_ref: str
    badge: str | None = None


class CliCard(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    clarification_id: str
    question: str
    options: list[CliOption]
    selected_option_key: str | None
    revision: int


class CliResolution(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    selected_option_key: str = Field(min_length=1, max_length=160)
    share_evolution_clue: bool = False
    expected_revision: int = Field(ge=0)


def invalid():
    return AppError.invalid("INVALID_CLARIFICATION", "请核对口径和检索出处")


def stale():
    return AppError.conflict("CLARIFICATION_CHANGED", "口径已变化，请刷新后重试")


def _line(state, ctx, ref):
    match = re.fullmatch(r"(.+)#L([1-9][0-9]{0,6})(?:-L([1-9][0-9]{0,6}))?", ref)
    if not match:
        raise invalid()
    path = match[1]
    start, end = int(match[2]), int(match[3] or match[2])
    if not 0 <= end - start < 10:
        raise invalid()
    for item in ctx.decision["anchors"]:
        if item["zone"] != "A" or item["file_path"] != path:
            continue
        first, last = item["line_range"][1:].split("-L")
        if int(first) <= start <= end <= int(last):
            text = evidence.read(
                state,
                ctx,
                dict(zone="A", path=path, anchor=item["anchor"], start_line=start, end_line=end),
            )
            if text.strip() and len(text) <= 1024:
                return text
    raise invalid()


def remember(state, ctx, result, kind, query):
    from semantica_agent.modules.chat.choices import assess

    from .feedback_context import project_evidence

    decision = assess(state, ctx, result, kind, query)
    previous = ctx.decision or {}
    if previous.get("gap_id"):
        drift = ""
        if kind == "warehouse" and hasattr(ctx, "_choice_search"):
            drift = evidence.project_metrics(
                state, ctx._choice_search[0], result["c_zone_hits"], decision.selected_refs
            )
        return "本次已登记缺口，不能继续编写 SQL。" + drift
    # Issued document access is session-wide. A new card can use only this search's anchors.
    anchors = sorted(
        (
            dict(file_path=c["file_path"], anchor=c["anchor"], line_range=c["line_range"], zone="A")
            for c in result["a_zone_chunks"]
        ),
        key=lambda row: (row["anchor"], row["line_range"]),
    )
    zones = ctx._choice_search[1] if hasattr(ctx, "_choice_search") else ()
    current = dict(
        # A later table search cannot turn a known business request into a physical one.
        business_context=bool(
            previous.get("business_context")
            or previous.get("selected_refs")
            or previous.get("options")
            or previous.get("blocked")
        )
        or bool(decision.selected_refs or decision.options or decision.reason),
        feedback_context=project_evidence(result, decision, zones, query),
        query_hash=digest(query.strip()),
        anchors=anchors,
        options=decision.options,
        selected_refs=decision.selected_refs or [],
        can_generate_sql=decision.can_generate_sql and not decision.reason,
        question=decision.question,
        blocked=bool(decision.reason),
        reason=decision.reason or decision.execution_notice,
    )
    # A -> B -> A must require a new confirmation even when A's evidence is identical.
    # A live finding can change between searches without replacing the owner's choice.
    transient = {"turn_id", "resolved_key", "physical_drift"}
    if current != {k: v for k, v in previous.items() if k not in transient}:
        ctx.active_clarification = None
        current["turn_id"] = uuid4().hex
    else:
        current["turn_id"] = previous["turn_id"]
    selected = decision.selected_refs
    resolved = None
    resolved_key = previous.get("resolved_key")
    if ctx.active_clarification and not resolved_key:
        with create_session_factory(state.engine)() as db:
            resolved_key = db.scalar(
                select(CliClarification.selected_option_key).where(
                    CliClarification.clarification_id == ctx.active_clarification,
                    CliClarification.session_hash == ctx.session_hash,
                )
            )
    if ctx.active_clarification and resolved_key:
        resolved = next((o for o in decision.options if o["key"] == resolved_key), None)
        if resolved:
            current["resolved_key"] = resolved["key"]
            selected = resolved["selected_refs"]
    drift = ""
    if kind == "warehouse" and hasattr(ctx, "_choice_search"):
        hits = result["c_zone_hits"]
        if resolved:
            hits = [hit for hit in hits if hit["entity_ref"] in selected]
        review = evidence.inspect_live_dependencies(
            state, ctx._choice_search[0], selected, hits=hits
        )
        if review:
            current["physical_drift"] = review
            drift = review["notice"]
    ctx.decision = current
    if decision.options and not resolved:
        ids = [{"key": o["key"], "evidence_ref": o["evidence_ref"]} for o in decision.options]
        return (
            drift
            + "请以这些 key 和 evidence_ref 调用 request_clarification，等待本人选择。"
            + json.dumps(ids, ensure_ascii=False)
        )
    return (decision.reason or decision.execution_notice or "") + drift


def _verify_sources(state, ctx, options):
    release = read_for_search(
        state.engine,
        state.settings,
        ctx.project_id,
        ctx.user_id,
        ctx.release_id,
        permission="ask:chat",
    )
    evidence.bind(ctx, release)
    view = release.manifest
    refs = set()
    for item in options:
        ref = item["evidence_ref"]
        if ref.startswith(("concept:", "metric:", "segment:", "binding:")):
            refs.add(ref)
            continue
        path, sep, _ = ref.rpartition("#")
        if not sep or not release.a_recall_enabled:
            raise invalid()
        if not any(
            c["zone"] == "A"
            and c["id"] in ctx.evidence
            and ctx.evidence[c["id"]]["file_path"] == path
            and c["source"] == ctx.evidence[c["id"]]["anchor"]
            for c in view["chunks"]
        ):
            raise invalid()
    if not refs:
        return release
    nodes = {node["id"]: node for node in view["graph"] if node["zone"] == "C"}
    if (
        not refs <= nodes.keys()
        or not refs <= ctx.evidence.keys()
        or refs.intersection(view["quarantine"])
    ):
        raise invalid()
    for item in options:
        if item["can_generate_sql"] and any(
            ref not in nodes or not nodes[ref].get("sql_eligible") or ref in view["quarantine"]
            for ref in item["selected_refs"]
        ):
            raise invalid()
    return release


def _card(card, drift):
    result = CliCard.model_validate(card)
    if drift:
        for option in result.options:
            if option.key == result.selected_option_key:
                option.description += "\n" + drift["notice"]
    return result


def _review_option(state, release, options, key):
    option = next((o for o in options if o["key"] == key), None)
    if (
        option
        and option["selected_refs"]
        and release.manifest["policy"]["project_type"] == "warehouse"
    ):
        return evidence.inspect_live_dependencies(state, release, option["selected_refs"])
    return None


def _options(state, ctx, submitted):
    return _verified_options(state, ctx, submitted)[0]


def _verified_options(state, ctx, submitted):
    issued = (ctx.decision or {}).get("options", [])
    options = []
    for item in submitted:
        if (
            item.keys() - CliOption.model_fields.keys()
            or not item["title"].strip()
            or not item["description"].strip()
        ):
            raise invalid()
        key, ref = item["key"], item["evidence_ref"]
        if not key.isprintable() or not 1 <= len(key) <= 160 or key != key.strip():
            raise invalid()
        if issued:
            match = next((o for o in issued if (o["key"], o["evidence_ref"]) == (key, ref)), None)
            if not match:
                raise invalid()
            options.append(match)
            continue
        if checked(key, 160) != key:
            raise invalid()
        text = _line(state, ctx, ref)
        options.append(
            dict(
                key=key,
                title=ref,
                description=text,
                evidence_ref=ref,
                selected_refs=[],
                can_generate_sql=False,
            )
        )
    if issued and len(issued) != len(options):
        raise invalid()
    if len({o["key"] for o in options}) != len(options) or (
        not issued and len({o["description"] for o in options}) != len(options)
    ):
        raise invalid()
    return options, _verify_sources(state, ctx, options)


def _live(uid, pid):
    return (
        select(McpSession)
        .join(McpServiceAccount, McpServiceAccount.sa_id == McpSession.sa_id)
        .join(Project, Project.project_id == McpSession.project_id)
        .where(
            McpSession.user_id == uid,
            McpSession.project_id == pid,
            McpSession.initialized.is_(True),
            McpSession.searched_release == McpSession.release_id,
            Project.status == "active",
            McpServiceAccount.owner_user_id == uid,
            McpServiceAccount.project_id == pid,
            McpServiceAccount.revoked_at.is_(None),
            McpServiceAccount.expires_at > _utc_now(),
        )
    )


def _authorize(db, ctx):
    actor = resolve_job_actor(db, user_id=ctx.user_id, job_id="cli_clarification")
    permissions = require_permission(actor, "ask:chat", project_id=ctx.project_id)
    sa = db.get(McpServiceAccount, ctx.sa_id)
    required = json.loads(sa.required_permissions_json)
    if "ask:chat" not in required or not set(required) <= set(permissions):
        raise stale()
    if ctx.backend != "postgresql":
        raise stale()
    if ctx.release_id:
        pin_release(db, ctx.user_id, ctx.project_id, ctx.release_id, permission="ask:chat")


def _serialize_writes(db, sid):
    # SQLite ignores FOR UPDATE. Reserve the write transaction before reading a duplicate.
    if db.get_bind().dialect.name == "sqlite":
        db.execute(
            update(McpSession)
            .where(McpSession.session_hash == sid)
            .values(revision=McpSession.revision)
            .execution_options(synchronize_session=False)
        )


def submit(state, db, context, args):
    if not context.release_id or context.searched_release != context.release_id:
        raise invalid()
    if not (context.decision or {}).get("turn_id"):
        raise stale()
    revision = context.revision
    turn_id = context.decision["turn_id"]
    question = checked(args["question"])
    options, release = _verified_options(state, context, args["options"])
    resolved_key = context.decision.get("resolved_key")
    drift = _review_option(state, release, options, resolved_key)
    fingerprint = digest(
        json.dumps(
            [
                context.session_hash,
                turn_id,
                question,
                sorted((o["key"], o["evidence_ref"]) for o in options),
            ]
        )
    )
    _serialize_writes(db, context.session_hash)
    ctx = db.scalar(
        _live(context.user_id, context.project_id)
        .where(McpSession.session_hash == context.session_hash)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if not ctx or (ctx.decision or {}).get("turn_id") != turn_id:
        raise stale()
    _authorize(db, ctx)
    card = db.scalar(select(CliClarification).where(CliClarification.fingerprint == fingerprint))
    if card and (
        ctx.active_clarification != card.clarification_id or card.session_hash != ctx.session_hash
    ):
        raise stale()
    if not card:
        if ctx.revision != revision:
            raise stale()
        invalidate_cli(db, ctx)
        if (
            ctx.active_clarification
            and not db.get(CliClarification, ctx.active_clarification).selected_option_key
        ):
            raise stale()
        card = CliClarification(
            clarification_id=uuid4().hex,
            session_hash=ctx.session_hash,
            fingerprint=fingerprint,
            question=(ctx.decision or {}).get("question") or question,
            options=options,
        )
        ctx.active_clarification = card.clarification_id
        if resolved_key:
            ctx.decision = {
                k: v for k, v in ctx.decision.items() if k not in ("resolved_key", "physical_drift")
            }
        db.flush()
        db.add(card)
        db.flush()
    if card.selected_option_key and card.selected_option_key != resolved_key:
        drift = _review_option(state, release, options, card.selected_option_key)
        if (ctx.decision or {}).get("options"):
            decision = dict(ctx.decision, resolved_key=card.selected_option_key)
            decision.pop("physical_drift", None)
            if drift:
                decision["physical_drift"] = drift
            ctx.decision = decision
    return _card(card, drift).model_dump()


def _owner(request, project_id):
    pid = resolve_project_scope(request, project_id)
    if not pid:
        raise invalid()
    actor = require_actor(request, project_id=pid)
    require_permission(actor, "ask:chat", project_id=pid)
    return (
        _live(actor.user.user_id, pid)
        .join(
            CliClarification, CliClarification.clarification_id == McpSession.active_clarification
        )
        .where(CliClarification.session_hash == McpSession.session_hash)
        .add_columns(CliClarification)
    )


def _reply(request, response, data):
    response.headers["Cache-Control"] = "no-store"
    return reply(request, data)


@router.get("")
def cards(request: Request, response: Response, project_id: str) -> ApiEnvelope[list[CliCard]]:
    query = _owner(request, project_id)
    with database_session(request.app.state.engine) as db:
        rows = []
        for ctx, card in db.execute(query.order_by(CliClarification.clarification_id)):
            _authorize(db, ctx)
            try:
                release = _verify_sources(request.app.state, ctx, card.options)
            except AppError as exc:
                if exc.code == "INVALID_CLARIFICATION":
                    continue
                raise
            drift = _review_option(
                request.app.state, release, card.options, card.selected_option_key
            )
            rows.append(_card(card, drift))
        return _reply(request, response, rows)


@router.post("/{clarification_id}/resolve")
def resolve(
    request: Request,
    response: Response,
    project_id: str,
    clarification_id: str,
    payload: CliResolution,
) -> ApiEnvelope[CliCard]:
    query = _owner(request, project_id).where(CliClarification.clarification_id == clarification_id)
    factory = create_session_factory(request.app.state.engine)
    # Resolve current source visibility before taking a write lock. A closed session,
    # superseded card, revoked SA or lost permission is checked again below.
    with factory() as db:
        snapshot = db.execute(query).one_or_none()
        if not snapshot:
            raise AppError.not_found("CLARIFICATION_NOT_FOUND", "澄清单不存在或已过期")
        ctx, card = snapshot
        release = _verify_sources(request.app.state, ctx, card.options)
        key = payload.selected_option_key
        drift = _review_option(request.app.state, release, card.options, key)
    try:
        with factory.begin() as db:
            db.get(Project, snapshot[0].project_id, with_for_update=True, populate_existing=True)
            _serialize_writes(db, snapshot[0].session_hash)
            row = db.execute(query.with_for_update()).one_or_none()
            if not row:
                raise AppError.not_found("CLARIFICATION_NOT_FOUND", "澄清单不存在或已过期")
            ctx, card = row
            _authorize(db, ctx)
            if not any(o["key"] == key for o in card.options):
                raise invalid()
            if card.selected_option_key == key:
                if payload.expected_revision not in (card.revision, card.revision - 1):
                    raise stale()
            else:
                if card.revision != payload.expected_revision:
                    raise stale()
                invalidate_cli(db, ctx)
                card.selected_option_key = key
                card.revision += 1
                ctx.revision += 1
            if ctx.decision.get("options"):
                decision = dict(ctx.decision, resolved_key=key)
                decision.pop("physical_drift", None)
                if drift:
                    decision["physical_drift"] = drift
                ctx.decision = decision
            if payload.share_evolution_clue:
                from .feedback_context import capture

                capture(db, ctx, card)
            return _reply(request, response, _card(card, drift))
    except StaleDataError as exc:
        raise stale() from exc
