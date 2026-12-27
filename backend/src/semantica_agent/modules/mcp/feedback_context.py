"""Allowlisted, bounded projection of evidence issued in one authenticated search."""

import hashlib
import json
import re

from sqlalchemy import select

from semantica_agent.core.errors import AppError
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
from .models import CliClarification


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
        or target in view["quarantine"]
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
    from semantica_agent.modules.builds.diff import _walk
    from semantica_agent.modules.builds.impacts import (
        LOCAL_CAUSES,
        _group,
        applies,
        dependencies,
        entries,
    )
    from semantica_agent.modules.builds.models import Build
    from semantica_agent.modules.builds.usecases import check_scope
    from semantica_agent.modules.builds.views import revoked_clue_refs
    from semantica_agent.modules.builds.visibility import effective_recall, withdrawals
    from semantica_agent.modules.distillation.models import (
        DistillationDecision,
        DistillationProposal,
        DistillationRevision,
    )
    from semantica_agent.modules.distillation.usecases import verify_review_evidence
    from semantica_agent.modules.warehouse.grain import active_grain_blocks
    from semantica_agent.modules.warehouse.publication import latest_success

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
    edges, _ = dependencies(inputs)
    # 1. Pure-DB RuntimeDisable check (read-only, never invokes _record_damage).
    by_ref = None
    for key, item in entries(db, inputs).items():
        pending = inputs.get("pending_disables", {}).get(key)
        if pending and item["cause_code"] in LOCAL_CAUSES:
            item = dict(item, definition_sha256=pending)
        if inputs.get("recovery_proofs", {}).get(key):
            continue
        if by_ref is None and item["cause_code"] == "evidence_damaged":
            by_ref = _group(inputs.get("evidence_manifest", ()), "entity_ref")
        if not applies(inputs, item, by_ref):
            continue
        root = item["ref"]
        targets = {root} if item["cause_code"] == "grain_proof" else _walk(edges, [root])
        if item["cause_code"] == "unknown" and item.get("confirmed_at"):
            model = inputs["evidence"].get(root, {}).get("payload", {}).get("model")
            targets |= _walk(
                edges,
                [
                    r
                    for r, n in inputs["evidence"].items()
                    if r.startswith("metric:") and (not model or n["payload"].get("model") == model)
                ],
            )
        if target in targets:
            raise invalid
    # 2. Pure-DB approval status & Zone A document withdrawal check (zero disk reads).
    records = inputs.get("evidence_manifest", [])
    if records:
        revoked_docs = withdrawals(db, pid, inputs.get("documents", {}))
        proposal_ids = {r["proposal_id"] for r in records}
        approved = {}
        for rev in db.scalars(
            select(DistillationRevision)
            .join(
                DistillationDecision,
                (DistillationDecision.project_id == DistillationRevision.project_id)
                & (DistillationDecision.proposal_id == DistillationRevision.proposal_id)
                & (DistillationDecision.revision == DistillationRevision.revision),
            )
            .join(
                DistillationProposal,
                (DistillationProposal.project_id == DistillationRevision.project_id)
                & (DistillationProposal.proposal_id == DistillationRevision.proposal_id),
            )
            .where(
                DistillationProposal.status == "approved",
                DistillationProposal.approved_revision == DistillationRevision.revision,
                DistillationProposal.approved_by_user_id == DistillationDecision.reviewer_user_id,
                DistillationRevision.project_id == pid,
                DistillationRevision.proposal_id.in_(proposal_ids),
                DistillationDecision.action == "approve",
                DistillationDecision.evidence_sha256 == DistillationRevision.evidence_sha256,
                DistillationDecision.manifest_sha256 == DistillationRevision.manifest_sha256,
            )
        ):
            try:
                verify_review_evidence(rev)
            except AppError:
                continue
            approved[rev.proposal_id] = (rev.revision, rev.evidence_sha256)
        blocked_sources = set()
        for row in records:
            ref = row["entity_ref"]
            if type(row.get("revision")) is not int or approved.get(row["proposal_id"]) != (
                row["revision"],
                row["evidence_sha256"],
            ):
                blocked_sources.add(ref)
                continue
            if any(doc in revoked_docs for doc, _ in row.get("anchors", [])):
                blocked_sources.add(ref)
        if blocked_sources and target in _walk(edges, blocked_sources):
            raise invalid
    # 3. Pure-DB CLI consent revocation check (uses rollback-only PG savepoint).
    revoked_clues = revoked_clue_refs(db, inputs, ctx.user_id, "ask:chat")
    if revoked_clues and target in _walk(edges, revoked_clues):
        raise invalid
    # 4. Pure-DB grain declaration check (isolated in rollback-only PG savepoint).
    if inputs.get("grain_proofs"):
        savepoint = (
            db.connection().begin_nested() if db.get_bind().dialect.name == "postgresql" else None
        )
        try:
            try:
                pg_scope.authorize_grain_scope(
                    db, project_id=pid, actor_user_id=ctx.user_id, permission="ask:chat"
                )
                grain_blocks = active_grain_blocks(db, pid, inputs)
            except AppError as exc:
                if exc.status_code not in (401, 403):
                    raise
                grain_blocks = active_grain_blocks(db, pid, inputs, authorized=False)
        finally:
            if savepoint is not None:
                savepoint.rollback()
        if target in grain_blocks:
            raise invalid
    # 5. Join proof DB revocation, validity window, and active pointer check.
    join_proofs = inputs.get("join_proofs", {})
    if join_proofs:
        from datetime import datetime

        from semantica_agent.modules.semantics.join_proofs import _read as read_join_pointer

        latest_batch = latest_success(db, pid, summary=True)
        root = db.get_bind().get_execution_options().get("zone_a_root")
        folder = root / "join_quality" / pid if root else None
        now = _utc_now()
        revoked_digests = set(
            db.scalars(
                select(DistillationDecision.evidence_sha256).where(
                    DistillationDecision.project_id == pid,
                    DistillationDecision.action == "revoke_join",
                    DistillationDecision.evidence_sha256.in_(
                        {p["report_sha256"] for p in join_proofs.values()}
                    ),
                )
            )
        )
        blocked_joins = set()
        for ref, proof in join_proofs.items():
            scope = proof["scope"]
            digest_hex = proof["report_sha256"]
            name = ref.removeprefix("join:")
            valid_window = False
            try:
                start = datetime.fromisoformat(proof["verified_at"])
                end = datetime.fromisoformat(proof["expires_at"])
                valid_window = bool(start.tzinfo and end.tzinfo and start <= now < end)
            except (KeyError, TypeError, ValueError, OverflowError):
                valid_window = False
            pointer_ok = False
            if (
                folder
                and re.fullmatch(r"[a-zA-Z0-9_-]+", pid)
                and re.fullmatch(r"[a-z][a-z0-9_]*__[a-z][a-z0-9_]*", name)
                and re.fullmatch(r"[0-9a-f]{64}", digest_hex)
                and not folder.parent.is_symlink()
                and not folder.is_symlink()
            ):
                try:
                    pointer_ok = (
                        read_join_pointer(folder / (name + ".active"), 128).strip()
                        == digest_hex.encode()
                    )
                except (OSError, ValueError):
                    pointer_ok = False
            if (
                not latest_batch
                or latest_batch.snapshot_status != "imported"
                or latest_batch.batch_id != scope["batch_id"]
                or latest_batch.manifest_sha256 != scope["source_sha256"]
                or scope["project_id"] != pid
                or scope["batch_id"] != inputs["b_version"]
                or scope["ref"] != ref
                or scope["source_sha256"] != inputs["manifest_sha256"]
                or digest_hex in revoked_digests
                or not valid_window
                or not pointer_ok
            ):
                blocked_joins.add(ref)
        if blocked_joins and target in _walk(edges, blocked_joins):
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
