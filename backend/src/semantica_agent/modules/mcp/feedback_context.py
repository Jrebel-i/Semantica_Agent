"""Allowlisted, bounded projection of evidence issued in one authenticated search."""

import hashlib
import json
import re

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import feedback
from semantica_agent.modules.distillation.evolution_models import (
    CliEvolutionClue,
    ProjectEvolutionPolicy,
)
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.projects import pg_scope

from . import rate_limit
from .models import CliClarification


def bind_owner(db, pid, uid):
    return pg_scope.authorize_cli_clue_owner_scope(db, project_id=pid, actor_user_id=uid)


def _ref(value):
    if isinstance(value, str) and re.fullmatch(
        r"(?:metric|concept|binding|segment|scenario|knowledge|rule|dataset|field):[\w.-]{1,145}",
        value,
    ):
        try:
            return feedback.checked(value, 160, identifier="ref")
        except AppError:
            pass
    return None


def project_evidence(result, decision):
    refs = sorted(
        {ref for hit in result.get("c_zone_hits", []) if (ref := _ref(hit.get("entity_ref")))}
    )
    selected = decision.selected_refs or []
    target = None
    if (
        not decision.options
        and not result.get("ambiguity_candidates")
        and len(selected) == 1
        and selected[0] in refs
    ):
        target = selected[0]
    return dict(
        refs=refs[:16],
        target_entity_ref=target,
        document_count=min(len(result.get("a_zone_chunks", [])), 100),
    )


def selected_ref(card):
    option = next((o for o in card.options if o["key"] == card.selected_option_key), None)
    return _ref(option["evidence_ref"]) if option else None


def target_for(db, ctx):
    if ctx.active_clarification:
        card = db.get(CliClarification, ctx.active_clarification)
        if card and card.session_hash == ctx.session_hash:
            return selected_ref(card)
        return None
    return _ref((ctx.decision or {}).get("feedback_context", {}).get("target_entity_ref"))


def capture(db, ctx, card):
    with bind_owner(db, ctx.project_id, ctx.user_id):
        policy = db.get(ProjectEvolutionPolicy, ctx.project_id)
        if getattr(policy, "allow_cli_evolution_clues", True) is False:
            raise AppError.forbidden("CLI_CONTRIBUTIONS_DISABLED", "项目已关闭 CLI 贡献")
        _capture(db, ctx, card)


def _capture(db, ctx, card):
    clue_id = hashlib.sha256(f"{card.clarification_id}:{card.revision}".encode()).hexdigest()
    if db.get(CliEvolutionClue, clue_id):
        return
    decision = ctx.decision or {}
    key = card.selected_option_key
    projection = decision.get("feedback_context", {})
    db.add(
        CliEvolutionClue(
            clue_id=clue_id,
            project_id=ctx.project_id,
            user_id=ctx.user_id,
            mcp_session_hash=ctx.session_hash,
            turn_id=decision.get("turn_id"),
            release_id=ctx.release_id,
            question_redacted="本人已确认检索口径",
            selected_option_key=key
            if re.fullmatch("[0-9]{1,4}", key)
            else hashlib.sha256(key.encode()).hexdigest(),
            selected_ref=selected_ref(card),
            context_json=json.dumps(projection),
            created_at=_utc_now(),
            consent_version=1,
        )
    )


def report(db, ctx, args):
    target = target_for(db, ctx)
    with bind_owner(db, ctx.project_id, ctx.user_id) as project:
        reason = rate_limit.admit(db, ctx, target, args)
    row, receipt = feedback.register(
        db,
        project=project,
        uid=ctx.user_id,
        channel="gaps",
        ref=ctx.session_hash,
        release=ctx.release_id,
        backend=ctx.backend,
        question=args["user_question"],
        target=target or "",
        missing=args["missing_concepts"],
        searched=[args["searched_scope"]],
        tables=args.get("candidate_b_tables", []),
    )
    rate_limit.defer(db, row, receipt, reason)
    return receipt_data(row.item_id, receipt.auto_draft_triggered, row.status)


def receipt_data(key, triggered=False, status="open"):
    return dict(
        gap_id=key,
        channel="gaps",
        status=status,
        auto_draft_triggered=triggered,
        user_facing_notice=(
            f"已登记至知识缺口队列 {key}，待知识维护者审校。请新建 MCP 会话继续后续问题。"
        ),
    )
