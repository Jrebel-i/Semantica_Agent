"""Allowlisted, bounded projection of evidence issued in one authenticated search."""

import hashlib
import json
import re

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.release_projection import is_deprecated_quarantine
from semantica_agent.modules.builds.views import read_for_search
from semantica_agent.modules.distillation import feedback
from semantica_agent.modules.distillation.evolution_models import (
    CliEvolutionClue,
    ProjectEvolutionPolicy,
)
from semantica_agent.modules.iam.usecases import _as_utc, _utc_now
from semantica_agent.modules.projects import pg_scope
from semantica_agent.modules.workspace.models import McpServiceAccount

from . import rate_limit
from .models import CliClarification, McpSession


def bind_owner(db, pid, uid):
    return pg_scope.authorize_cli_clue_owner_scope(db, project_id=pid, actor_user_id=uid)


def _ref(value):
    if isinstance(value, str) and re.fullmatch(
        r"(?:metric|concept|binding|segment|scenario|knowledge|rule|dataset|field):[\w.-]+",
        value,
    ):
        try:
            return feedback.checked(value, 160, identifier="ref")
        except AppError:
            pass
    return None


def enabled(db, actor):
    if actor.allow_knowledge_contributions is not True:
        return False
    with pg_scope.evolution_read_scope(
        db, project_id=actor.project_id, actor_user_id=actor.owner_user_id, permission="ask:chat"
    ):
        return (
            db.scalar(
                select(ProjectEvolutionPolicy.allow_mcp_knowledge_contributions).filter_by(
                    project_id=actor.project_id
                )
            )
            is True
        )


def upload_enabled(db, actor):
    if not actor.allow_interaction_upload:
        return False
    with pg_scope.evolution_read_scope(
        db, project_id=actor.project_id, actor_user_id=actor.owner_user_id, permission="ask:chat"
    ):
        return (
            db.scalar(
                select(ProjectEvolutionPolicy.allow_interaction_upload).filter_by(
                    project_id=actor.project_id
                )
            )
            is True
        )


def upload_interaction(db, ctx, actor, args, trace_id):
    from semantica_agent.modules.distillation.interaction_traces import submit_external_trace

    # Keep the policy and session locked until commit. The trace writer checks the
    # live account again under its own row lock before accepting any turn body.
    denied = AppError.forbidden("MCP_UPLOAD_DISABLED", "未授权本轮回传")
    if not actor.allow_interaction_upload:
        raise denied
    with bind_owner(db, ctx.project_id, ctx.user_id):
        if (
            db.scalar(
                select(ProjectEvolutionPolicy.allow_interaction_upload)
                .filter_by(project_id=ctx.project_id)
                .with_for_update(read=True)
            )
            is not True
        ):
            raise denied
        current = db.scalar(
            select(McpSession)
            .filter_by(
                session_hash=ctx.session_hash,
                sa_id=actor.sa_id,
                user_id=actor.owner_user_id,
                project_id=actor.project_id,
                revision=ctx.revision,
                initialized=True,
            )
            .execution_options(populate_existing=True)
            .with_for_update(read=True)
        )
        if not current:
            raise AppError.conflict("MCP_SESSION_CHANGED", "请核对当前会话")
        return submit_external_trace(db, current, args, trace_id=trace_id)


def project_evidence(result, decision, zones, query):
    refs = sorted(
        {ref for hit in result.get("c_zone_hits", []) if (ref := _ref(hit.get("entity_ref")))}
    )
    correctable_refs = [ref for ref in refs if ref.startswith(("concept:", "metric:"))]
    selected = decision.selected_refs or []
    target = None
    if (
        not decision.options
        and not result.get("ambiguity_candidates")
        and len(selected) == 1
        and selected[0] in refs
    ):
        target = selected[0]
    query_digest = hashlib.sha256(query.strip().encode()).hexdigest()[:16]
    return dict(
        refs=refs[:20],
        correctable_refs=correctable_refs,
        zones=list(zones),
        searched_scope=[
            feedback.checked(
                f"检索范围 {'、'.join(zones)}，检索词摘要 {query_digest}，C 区命中 {len(refs)} 项"
            )
        ],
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
        source_kind="mcp_gap",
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


def _check_target_evidence(db, ctx, projection, target):
    if not target.startswith(("concept:", "metric:")):
        raise AppError.invalid("FEEDBACK_TARGET_UNSUPPORTED", "不支持该资产类型")
    invalid = AppError.invalid("FEEDBACK_TARGET_NOT_VERIFIED", "请重新检索纠错目标")
    if ctx.active_clarification:
        card = db.get(CliClarification, ctx.active_clarification)
        if not card or card.session_hash != ctx.session_hash:
            raise invalid
        if not card.selected_option_key:
            raise AppError.conflict("CLARIFICATION_REQUIRED", "请先完成澄清")
        if selected_ref(card) != target:
            raise invalid
    elif (ctx.decision or {}).get("options"):
        raise AppError.conflict("CLARIFICATION_REQUIRED", "请先完成澄清")
    grant = (ctx.evidence or {}).get(target, {})
    eligible = projection.get("correctable_refs")
    if eligible is None:
        eligible = projection.get("refs", [])
    if (
        target not in eligible
        or grant.get("release_id") != ctx.release_id
        or grant.get("zone") != "C"
    ):
        raise invalid
    return grant


def _latest_b_version(db, project_id):
    from semantica_agent.modules.warehouse.models import DtbPullBatch

    return db.scalar(
        select(DtbPullBatch.batch_id)
        .where(
            DtbPullBatch.project_id == project_id,
            DtbPullBatch.status == "succeeded",
            DtbPullBatch.snapshot_status == "imported",
        )
        .order_by(DtbPullBatch.created_at.desc(), DtbPullBatch.batch_id.desc())
        .limit(1)
    )


def preflight_target(state, db, ctx, target):
    from semantica_agent.modules.projects.models import Project

    decision = ctx.decision or {}
    if not decision.get("turn_id") or decision.get("gap_id"):
        raise AppError.conflict("MCP_SESSION_CHANGED", "请新建会话后检索")
    projection = decision.get("feedback_context", {})
    grant = _check_target_evidence(db, ctx, projection, target)
    project_id, user_id, release_id = ctx.project_id, ctx.user_id, ctx.release_id
    manifest_digest = grant.get("manifest")
    # Capture pre-read versions before releasing the connection so any concurrent
    # C-zone commit or B-zone import during or after preflight fails closed under lock.
    git_head = db.scalar(select(Project.git_head).filter_by(project_id=project_id))
    latest_b_version = _latest_b_version(db, project_id)
    # Release the caller's read transaction before read_for_search opens its own DB sessions.
    db.rollback()
    release = read_for_search(
        state.engine,
        state.settings,
        project_id,
        user_id,
        release_id,
        permission="ask:chat",
    )
    view = release.manifest
    if (
        release.release_id != release_id
        or release.project_id != project_id
        or manifest_digest != release.manifest_digest
        or is_deprecated_quarantine(view["quarantine"].get(target, ()))
        or not any(n["zone"] == "C" and n["id"] == target for n in view["graph"])
    ):
        raise AppError.invalid("FEEDBACK_TARGET_NOT_VERIFIED", "请重新检索纠错目标")
    return dict(
        target=target,
        release_id=release.release_id,
        manifest_digest=release.manifest_digest,
        manifest=view,
        a_recall_enabled=release.a_recall_enabled,
        git_head=git_head,
        latest_b_version=latest_b_version,
    )


def _reverify_target_locked(db, settings, project, ctx, target, verified_target):
    """Recheck runtime visibility under lock (no Git reads, writes, or extra DB sessions)."""
    from semantica_agent.modules.builds.graph_utils import manifest_dependencies, walk_graph
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.usecases import check_scope
    from semantica_agent.modules.builds.views import live_source_restrictions
    from semantica_agent.modules.builds.visibility import effective_recall

    invalid = AppError.invalid("FEEDBACK_TARGET_NOT_VERIFIED", "请重新检索纠错目标")
    pid = ctx.project_id
    inputs = verified_target["manifest"]
    published_digest = db.scalar(
        select(Build.published_digest).filter_by(
            project_id=pid, release_id=ctx.release_id, stage="published"
        )
    )
    if published_digest != verified_target["manifest_digest"]:
        raise invalid
    if project.git_head != verified_target["git_head"]:
        raise invalid
    live_recall = effective_recall(db, inputs, ctx.release_id)
    if live_recall != verified_target["a_recall_enabled"]:
        raise invalid
    if inputs.get("b_version"):
        try:
            check_scope(db, settings, pid, inputs)
        except AppError as exc:
            raise invalid from exc
        if _latest_b_version(db, pid) != verified_target["latest_b_version"]:
            raise invalid
    # Preflight verified snapshot bytes. Under lock recheck DB approvals, withdrawals
    # and CLI consent without reopening the document files.
    withdrawn, restricted = live_source_restrictions(
        db, pid, inputs, online_recall=False, actor_user_id=ctx.user_id, permission="ask:chat"
    )
    if target in restricted:
        raise invalid
    if withdrawn:
        edges, _ = manifest_dependencies(inputs)
        if target in walk_graph(edges, withdrawn):
            raise invalid


def contribute(db, ctx, actor, args, *, settings=None, project=None, verified_target=None):
    from semantica_agent.modules.query.plans import invalidate_cli

    # The gateway may have waited for a concurrent search or policy change.
    sa = db.get(
        McpServiceAccount, ctx.sa_id, with_for_update={"read": True}, populate_existing=True
    )
    if (
        not sa
        or sa.project_id != ctx.project_id
        or sa.owner_user_id != ctx.user_id
        or sa.revoked_at
        or _as_utc(sa.expires_at) <= _utc_now()
        or sa.allow_knowledge_contributions is not True
        or not enabled(db, actor)
    ):
        raise AppError.forbidden("MCP_CONTRIBUTIONS_DISABLED", "当前未授权贡献")
    decision = ctx.decision or {}
    turn_id = decision.get("turn_id")
    if not turn_id or decision.get("gap_id"):
        raise AppError.conflict("MCP_SESSION_CHANGED", "请新建会话后检索")
    projection = decision.get("feedback_context", {})
    source = hashlib.sha256(f"{ctx.session_hash}:{turn_id}".encode()).hexdigest()[:32]
    target = args.get("target_entity_ref")
    if target:
        grant = _check_target_evidence(db, ctx, projection, target)
        if (
            not verified_target
            or verified_target["target"] != target
            or verified_target["release_id"] != ctx.release_id
            or verified_target["manifest_digest"] != grant.get("manifest")
            or project is None
        ):
            raise AppError.invalid("FEEDBACK_TARGET_NOT_VERIFIED", "请重新检索纠错目标")
        _reverify_target_locked(db, settings, project, ctx, target, verified_target)
        source_kind = "mcp_correction"
        question = args.get("question")
        fields = dict(channel="correction", ref="mcp_corr:" + source, target=target)
    else:
        if "C" not in projection.get("zones", []) or not projection.get("searched_scope"):
            raise AppError.invalid("SEARCH_REQUIRED", "请先检索 C 区")
        source_kind = "mcp_supplement"
        concept = feedback.checked(args["concept_name"], 120)
        question = args.get("question", f"主动补充知识：{concept}")
        fields = dict(
            channel="gaps",
            ref="mcp_supp:" + source,
            missing=[concept],
            searched=projection["searched_scope"],
            contribution_kind=args["contribution_kind"],
        )
    with bind_owner(db, ctx.project_id, ctx.user_id) as project:
        reason = rate_limit.admit(db, ctx, target, args, contribution=True)
    row, receipt = feedback.register(
        db,
        project=project,
        uid=ctx.user_id,
        release=ctx.release_id,
        backend=ctx.backend,
        source_kind=source_kind,
        question=question,
        reason=args["reason"],
        expected=args["expected_definition"],
        tables=args.get("candidate_b_tables", []),
        domain_key=args.get("domain_key"),
        scope_context=args.get("scope_context"),
        effective_from=args.get("effective_from"),
        effective_to=args.get("effective_to"),
        validate_all_tables=True,
        **fields,
    )
    rate_limit.defer(db, row, receipt, reason)
    invalidated = False
    if receipt.registration_kind != "replayed":
        # Fence an in-flight validation that started before this registration.
        ctx.revision += 1
        invalidated = invalidate_cli(db, ctx, pending_only=True)
    notice = "建议已登记，须经人工审校，不会立即生效。"
    if invalidated:
        notice += "查询计划已失效，请重新校验并由本人确认。"
    if row.status == "BUDGET_EXHAUSTED":
        notice += "今日调查额度已用尽。"
    return dict(
        **receipt.model_dump(),
        source_kind=source_kind,
        status=row.status,
        requires_manual_review=True,
        release_id=ctx.release_id,
        query_plan_invalidated=invalidated,
        user_facing_notice=notice,
    )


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
