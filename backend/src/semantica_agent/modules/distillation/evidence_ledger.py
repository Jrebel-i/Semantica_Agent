"""S16 frozen runs, one row per location, independently checked rule links."""

from collections import Counter
from datetime import datetime
from uuid import uuid4

from sqlalchemy import (
    JSON,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    select,
)
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.errors import AppError
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.usecases import _utc_now

STATES = (
    "CONFLICTED",
    "FAILED",
    "PENDING",
    "EXTRACTED",
    "VERIFIED",
    "MERGED",
    "QUARANTINED",
    "EXCLUDED",
)


EXPLICIT_LINK_PROTOCOLS = frozenset({"verify-v2", "verify-v3"})


class Run(Base):
    __tablename__ = "distillation_synthesis_runs"
    __table_args__ = (
        Index("ix_synthesis_task", "project_id", "task_id"),
        Index("ix_synthesis_proposal", "project_id", "proposal_id"),
    )
    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    task_id: Mapped[str] = mapped_column(String(128))
    user_id: Mapped[str] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(32))
    target: Mapped[str] = mapped_column(String(256))
    frozen: Mapped[dict] = mapped_column(JSON)
    config: Mapped[dict] = mapped_column(JSON, default=dict)
    continuation_count: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    version: Mapped[int] = mapped_column(default=1)
    phase: Mapped[str] = mapped_column(String(32), default="discovered")
    usage: Mapped[dict] = mapped_column(JSON, default=dict)
    blocker: Mapped[str | None] = mapped_column(String(256))
    blocker_kind: Mapped[str | None] = mapped_column(String(32), default=None)
    blocker_code: Mapped[str | None] = mapped_column(String(64), default=None)
    blocker_details: Mapped[dict | None] = mapped_column(JSON, default=None)
    proposal_id: Mapped[str | None] = mapped_column(String(40))
    revision: Mapped[int | None]
    previous_id: Mapped[str | None] = mapped_column(String(32))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


class Evidence(Base):
    __tablename__ = "distillation_synthesis_evidence"
    __table_args__ = (Index("ix_synthesis_state", "run_id", "status", "fingerprint"),)
    run_id: Mapped[str] = mapped_column(
        ForeignKey("distillation_synthesis_runs.run_id"), primary_key=True
    )
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    anchor: Mapped[dict] = mapped_column(JSON)
    mentions: Mapped[list] = mapped_column(JSON)
    rules: Mapped[list] = mapped_column(JSON)
    status: Mapped[str] = mapped_column(String(24))
    required: Mapped[bool]
    reason: Mapped[str] = mapped_column(String(512))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


class Decision(Base):
    __tablename__ = "distillation_evidence_decisions"
    __table_args__ = (
        ForeignKeyConstraint(
            ["run_id", "fingerprint"],
            [
                "distillation_synthesis_evidence.run_id",
                "distillation_synthesis_evidence.fingerprint",
            ],
        ),
    )
    run_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    version: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(24))
    reason: Mapped[str] = mapped_column(String(512))
    rules: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_utc_now)


def invalid():
    return AppError.conflict("SYNTHESIS_UNRESOLVED", "来源、规则或执行版本尚未核实")


def create(db, *, user_id, task_id, frozen, target, source):
    if not target.strip() or len(target) > 256 or not task_id or len(task_id) > 128:
        raise invalid()
    run = Run(
        run_id=uuid4().hex,
        project_id=frozen["project_id"],
        task_id=task_id,
        user_id=user_id,
        frozen=frozen,
        target=target.strip(),
        source=source,
    )
    db.add(run)
    db.flush()
    return run


def _is_provenance_skip_link(link) -> bool:
    from .evidence_identity import Rule, parse_statement
    from .native_plan import is_pure_provenance_metadata

    try:
        rule = parse_statement(link.get("rule"))
    except (KeyError, TypeError, ValueError):
        return False
    return isinstance(rule, Rule) and is_pure_provenance_metadata(rule, rule.assertion)


def _is_explanatory_topic_link(link) -> bool:
    from .evidence_identity import Rule, parse_statement
    from .migration_topics import is_explanatory_note_rule

    if not (
        link.get("target_ref")
        and link.get("paragraph")
        and link.get("paragraph_sha256")
        and link.get("topic_owners")
    ):
        return False
    try:
        rule = parse_statement(link.get("rule"))
    except (KeyError, TypeError, ValueError):
        return False
    return isinstance(rule, Rule) and is_explanatory_note_rule(rule)


def coverage(db, run_id, *, before_routing=False):
    db.flush()
    counts = Counter(dict.fromkeys(STATES, 0))
    raw = 0
    distinct = set()
    destinations = Counter()
    required_statements = 0
    recovery = None
    run = db.get(Run, run_id)
    partial = bool(run and run.config.get("partial_quarantine_enabled") is True)
    quarantined_statements = 0
    substantive_merged = False
    missing_routes = False
    blocked = False
    rows = db.execute(
        select(Evidence.status, Evidence.mentions, Evidence.rules, Evidence.required)
        .where(Evidence.run_id == run_id)
        .execution_options(yield_per=128)
    )
    for status, mentions, rules, required in rows:
        counts[status] += 1
        raw += len(mentions)
        distinct.update(r["fingerprint"] for r in rules)
        assigned = {mid for link in rules for mid in link.get("mention_ids", [])}
        if status == "QUARANTINED":
            if not partial or not required or rules or not mentions:
                blocked = True
            if required:
                quarantined_statements += len(mentions)
                required_statements += len(mentions)
            continue
        if status != "EXCLUDED" and (
            status != "MERGED" or not rules or any(r["status"] != "MERGED" for r in rules)
        ):
            blocked = True
        if required:
            required_statements += len(rules) + sum(
                m.get("mention_id") not in assigned for m in mentions
            )
        if status == "MERGED":
            if (
                not required
                or not mentions
                or any(m.get("mention_id") not in assigned for m in mentions)
            ):
                blocked = True
            for link in rules:
                destination = link.get("destination")
                if (
                    not destination
                    or (
                        destination not in ("skip", "review_blocker")
                        and not link.get("target_ref")
                        and run
                        and run.proposal_id
                    )
                    or (
                        (link.get("target_ref") or "").startswith(("rule:", "metric:", "scenario:"))
                        and destination != "unassigned"
                        and not link.get("asset_identity")
                    )
                ):
                    missing_routes = True
                kind = link.get("rule", {}).get("statement_type")
                if not kind:
                    blocked = True
                    continue
                is_provenance_skip = (
                    kind == "definition"
                    and destination == "skip"
                    and not link.get("target_ref")
                    and not link.get("mapping_refs")
                    and not link.get("topic_owners")
                    and _is_provenance_skip_link(link)
                )
                substantive_merged |= required and kind != "skip" and not is_provenance_skip
                allowed = {
                    "process": {"process", "topic", "reuse"},
                    "scenario": {"scenario", "reuse"},
                    "reference": {"reference"},
                    "skip": {"skip"},
                    "formula": {
                        "metric_candidate",
                        "metric",
                        "pending_metrics",
                        "unassigned",
                        "reuse",
                    },
                }.get(
                    kind,
                    {"rule", "reuse", "concept"} if kind == "definition" else {"rule", "reuse"},
                )
                allowed.add("review_blocker")
                if kind in ("filter", "definition", "boundary"):
                    allowed.add("metric")
                if is_provenance_skip:
                    allowed.add("skip")
                if kind == "boundary" and destination == "topic" and _is_explanatory_topic_link(
                    link
                ):
                    allowed.add("topic")
                variant = link.get("unbound_variant")
                if (
                    isinstance(variant, dict)
                    and variant.get("definition")
                    and link.get("unbound_identity")
                ):
                    allowed.add("pending_metrics")

                if link.get("destination") not in allowed or not link.get("reason"):
                    blocked = True
                elif link.get("target_ref") or destination in ("skip", "review_blocker"):
                    destinations[link["destination"]] += 1
        if required and status == "EXCLUDED":
            blocked = True
    if missing_routes and run and not before_routing:
        from .models import DistillationProposal

        # A linked manual preview can use the same extraction ledger without creating assets.
        linked = db.get(DistillationProposal, run.proposal_id) if run.proposal_id else None
        if not linked or linked.source != "manual":
            recovery = "历史迁移缺少去向，请重新分析并采纳预览。旧格式或基准失效时请重建任务"
            blocked = True
    if counts["QUARANTINED"] and not substantive_merged:
        blocked = True
    if not before_routing:
        routed = destinations.total() + (quarantined_statements if partial else 0)
        if (
            required_statements != routed
            and run
            and (counts["QUARANTINED"] or run.frozen.get("project_type") == "warehouse")
        ):
            blocked = True
    total = counts.total()
    n = total - counts["EXCLUDED"]
    merged = counts["MERGED"]
    verified = merged + counts["VERIFIED"]
    return dict(
        recovery=recovery,
        required_statements=required_statements,
        routed_statements=destinations.total(),
        quarantined_count=counts["QUARANTINED"],
        quarantined_statements=quarantined_statements,
        destinations=dict(destinations),
        raw_mentions=raw,
        unique_sources=total,
        unique_rules=len(distinct),
        excluded=counts["EXCLUDED"],
        denominator=n,
        verified=verified,
        merged=merged,
        verification_rate=verified / n if n else None,
        merge_rate=merged / n if n else None,
        by_status=dict(counts),
        blocked=blocked or not n,
    )


def _record(db, run, item, user_id, *, attempt_digest=None):
    item.updated_at = _utc_now()
    db.add(
        Decision(
            run_id=run.run_id,
            fingerprint=item.fingerprint,
            version=run.version,
            status=item.status,
            reason=item.reason
            if not attempt_digest
            else f"{item.reason} · attempt_digest={attempt_digest}",
            rules=item.rules,
            user_id=user_id,
        )
    )


def require_new_verification_policy(settings):
    if (
        settings
        and settings.app_env == "test"
        and settings.stage2_verification_protocol == "legacy"
        and "stage2_verification_protocol" not in settings.model_fields_set
    ):
        return
    if settings is None or settings.stage2_verification_protocol != "semantic_v2":
        raise AppError.precondition_failed("MODEL_POLICY_INVALID", "新任务须启用独立语义核验")


def gather(engine, settings, *, user_id, frozen, target):
    return gather_many(engine, settings, user_id=user_id, frozen=frozen, targets=[target])[target]


def mention_context(mention):
    """Project the same frozen context for extraction and subsequent ledger matching."""
    context = {
        key: mention.get(key)
        for key in (
            "mention_id",
            "triage_category",
            "mention_role",
            "business_domain",
            "applicable_scope",
            "effective_from",
            "effective_to",
            "statement_type",
        )
    }
    for key in ("object", "grain", "unit", "precision", "physical_candidates"):
        if key in mention:
            context[key] = mention[key]
    return context


def gather_many(engine, settings, *, user_id, frozen, targets):
    """Read each source document once across all concepts in this task."""
    from semantica_agent.modules.operations.model_policy import resolve_model_policy

    from .evidence_identity import classify, evidence_fingerprint
    from .evidence_sources import iter_sources

    require_new_verification_policy(settings)
    resolve_model_policy(engine, settings, stage2=True)
    names = {t.strip().casefold(): t for t in targets}
    groups = {t: {} for t in targets}
    for mention, anchor, text in iter_sources(
        engine,
        settings,
        user_id=user_id,
        frozen=frozen,
        target=targets,
        semantic_annotations=settings is None or settings.stage2_verification_protocol == "legacy",
    ):
        gathered = groups[names[mention["normalized_term"].strip().casefold()]]
        key = evidence_fingerprint(anchor, text)
        source_kind = mention.get("_source_kind")
        if settings is not None and settings.stage2_verification_protocol == "semantic_v2":
            status, reason = "PENDING", "核对原文与陈述去向"
        else:
            status, reason = classify(
                mention,
                text,
                source_kind=source_kind,
                table_header=mention.get("_table_header"),
                section_title=mention.get("_section_title"),
                next_line=mention.get("_next_line"),
                variant_title=mention.get("_variant_title"),
                source_titles=mention.get("_source_titles"),
            )
        if (
            status == "EXCLUDED"
            and source_kind
            not in (
                "NAVIGATION_PREVIEW",
                "PROVENANCE",
                "OBSERVED_DISTRIBUTION",
                "FIELD_SOURCE",
                "OVERVIEW_BOILERPLATE",
                "VARIANT_BOILERPLATE",
            )
            and mention.get("triage_category") in ("SCENARIO_CONTEXT", "SKIP_DISTILL")
        ):
            status, reason = "PENDING", "核对背景或跳过依据"
            if not mention.get("statement_type"):
                mention = dict(
                    mention,
                    statement_type="skip"
                    if mention["triage_category"] == "SKIP_DISTILL"
                    else "process",
                )
        item = gathered.setdefault(
            key,
            Evidence(
                fingerprint=key,
                anchor=anchor,
                status=status,
                reason=reason,
                required=status != "EXCLUDED",
                mentions=[],
                rules=[],
            ),
        )
        if item.status != status:
            item.status, item.reason, item.required = "CONFLICTED", "同一出处的提及分类不一致", True
        item.mentions.append(
            dict(mention_context(mention), source_authority=mention.get("source_authority"))
        )
    return groups


def discover(engine, settings, *, user_id, frozen, target, task_id, source="migration"):
    gathered = gather(engine, settings, user_id=user_id, frozen=frozen, target=target)
    with create_session_factory(engine).begin() as db:
        return record_discovery(
            db,
            settings,
            gathered,
            user_id=user_id,
            task_id=task_id,
            frozen=frozen,
            target=target,
            source=source,
        )


def pinned_policy_config(policy, settings):
    if not settings or policy.stage2_protocol != "semantic_v2":
        return {}
    names = [policy.primary_model, *policy.verifier_models]
    return dict(
        pinned_policy_digest=policy.policy_digest,
        pinned_models=[
            dict(role=role, model=name, budget=settings.platform_model_budgets[name].version)
            for role, name in zip(("primary", "verifier_1", "verifier_2"), names, strict=True)
        ],
    )


def pin_stage2_policy(db, settings):
    if not settings or settings.stage2_verification_protocol != "semantic_v2":
        return {}
    from semantica_agent.modules.operations.model_policy import read_policy_snapshot

    policy = read_policy_snapshot(db, settings, lock_read=True, stage2=True)
    return pinned_policy_config(policy, settings)


def record_discovery(
    db, settings, gathered, *, user_id, task_id, frozen, target, source, pinned=None
):
    """Attach verified evidence in the same transaction as any downstream outbox entry."""
    from .evidence_sources import reauthorize

    require_new_verification_policy(settings)
    reauthorize(db, user_id=user_id, settings=settings, frozen=frozen)
    return attach_discovery(
        db,
        gathered,
        user_id=user_id,
        task_id=task_id,
        frozen=frozen,
        target=target,
        source=source,
        settings=settings,
        pinned=pinned,
    )


def attach_discovery(
    db, gathered, *, user_id, task_id, frozen, target, source, settings=None, pinned=None
):
    """Caller holds the project lock and has reauthorized this frozen release."""
    run = create(db, user_id=user_id, task_id=task_id, frozen=frozen, target=target, source=source)
    run.config = dict(pinned or {})
    if settings is not None and settings.stage2_partial_quarantine_enabled:
        run.config["partial_quarantine_enabled"] = True
    for item in gathered.values():
        item.run_id = run.run_id
        db.add(item)
    db.flush()
    for item in gathered.values():
        _record(db, run, item, user_id)
    if not any(i.required for i in gathered.values()):
        run.blocker = "无适用证据"
    return run


def require_reviewed(db, proposal, user_id, settings=None):
    """Both individual and batch decisions pass through this fence."""
    from semantica_agent.modules.iam.usecases import resolve_job_actor

    from .evidence_sources import reauthorize
    from .evolution import clustering
    from .models import DistillationRevision
    from .regeneration_sources import verified_inputs

    actor = resolve_job_actor(db, user_id=user_id, job_id="review", project_id=proposal.project_id)
    channels = {proposal.source}
    if clustering.can_manage(actor, proposal.project_id):
        rev = db.scalar(
            select(DistillationRevision).filter_by(
                project_id=proposal.project_id,
                proposal_id=proposal.proposal_id,
                revision=proposal.current_revision,
            )
        )
        sources, _ = verified_inputs(db, proposal, rev, user_id, require_current=False)
        channels.update(source["source_channel"] for source in sources)
    runs = reviewed_runs(db, proposal, lock=True)
    for run in runs:
        reauthorize(db, user_id=user_id, settings=settings, frozen=run.frozen)
        if channels & {"b_zone_alignment", "conversation", "coldstart", "correction", "gaps"}:
            from .regeneration_sources import verify_link

            verify_link(db, proposal, run.frozen, user_id, refreshed=bool(run.previous_id))
    if runs and proposal.source != "manual":
        from .synthesis_draft import check_routes

        check_routes(db, proposal, runs, actor_user_id=user_id)


def reviewed_runs(db, proposal, *, lock=False):
    from .synthesis_preview import SynthesisPreview, current_runs

    runs = current_runs(db, proposal, lock=lock)
    if proposal.source == "migration" and not runs:
        raise invalid()
    for run in runs:
        last = db.scalar(
            select(SynthesisPreview)
            .where(SynthesisPreview.run_id == run.run_id)
            .order_by(SynthesisPreview.sequence.desc())
            .limit(1)
        )
        stats = coverage(db, run.run_id)
        if stats["recovery"]:
            raise AppError.conflict("SYNTHESIS_REANALYSIS_REQUIRED", stats["recovery"])
        if (
            run.revision != proposal.current_revision
            or run.phase != "merged"
            or (last is not None and last.adopted_revision is None)
            or run.blocker
            or stats["blocked"]
            or (
                proposal.source != "manual"
                and (
                    run.source != proposal.source
                    or stats["routed_statements"]
                    + (
                        stats["quarantined_statements"]
                        if run.config.get("partial_quarantine_enabled")
                        else 0
                    )
                    != stats["required_statements"]
                )
            )
        ):
            raise invalid()
    return runs


def synthesis_blocked(db, proposal):
    try:
        reviewed_runs(db, proposal)
    except AppError:
        return True
    return False


def change(db, run, updates, *, user_id, expected_version, settings=None):
    """Apply a complete extraction or advance known rule links under the owning run lock."""
    from .evidence_sources import reauthorize

    locked = db.info.get("synthesis_locked") == (db.get_transaction(), run.run_id)
    live = db.get(Run, run.run_id, with_for_update=not locked, populate_existing=True)
    if (
        not live
        or live.version != expected_version
        or (live.proposal_id and live.phase != "queued")
        or not updates
    ):
        raise invalid()
    reauthorize(db, user_id=user_id, settings=settings, frozen=live.frozen)
    touched = {}
    additions = set()
    for fingerprint, links in updates.items():
        item = db.get(Evidence, (live.run_id, fingerprint))
        if not item or not item.required or item.status in ("CONFLICTED", "MERGED", "QUARANTINED"):
            raise invalid()
        prior = {r["fingerprint"] for r in item.rules}
        item.rules = _advance(
            live.target,
            item,
            links,
            explicit=live.config.get("protocol") in EXPLICIT_LINK_PROTOCOLS,
        )
        additions.update(r["fingerprint"] for r in item.rules if r["fingerprint"] not in prior)
        item.status = min((r["status"] for r in item.rules), key=STATES.index)
        item.reason = next(r["reason"] for r in item.rules if r["status"] == item.status)
        if item.status not in ("CONFLICTED", "FAILED") and _missing_mentions(item):
            item.status, item.reason = "PENDING", "尚有同一出处的提及未关联规则"
        touched[fingerprint] = item
    db.flush()
    if additions and live.config.get("protocol") not in EXPLICIT_LINK_PROTOCOLS:
        _check_conflicts(db, live, touched, additions)
    live.version += 1
    live.updated_at = _utc_now()
    for item in touched.values():
        _record(db, live, item, user_id)
    db.flush()


def consolidate(db, run, representatives, user_id):
    from .evidence_identity import semantic_fingerprint

    replacements = {
        key: rule for key, rule in representatives.items() if semantic_fingerprint(rule) != key
    }
    if not replacements:
        return
    run.version += 1
    for row in db.scalars(select(Evidence).filter_by(run_id=run.run_id, status="MERGED")):
        if not any(link["fingerprint"] in replacements for link in row.rules):
            continue
        merged = {}
        for link in row.rules:
            key = link["fingerprint"]
            if key in replacements:
                rule = replacements[key]
                key = semantic_fingerprint(rule)
                link = dict(
                    link,
                    rule=rule.model_dump(),
                    fingerprint=key,
                    destination="metric_candidate" if rule.statement_type == "formula" else "rule",
                )
            if key in merged:
                prior = merged[key]
                evidence = []
                for entry in prior.get("physical_evidence", []) + link.get("physical_evidence", []):
                    if entry not in evidence:
                        evidence.append(entry)
                link = dict(
                    link,
                    mention_ids=sorted(set(link["mention_ids"]) | set(prior["mention_ids"])),
                    physical_evidence=evidence,
                )
            merged[key] = link
        row.rules = list(merged.values())
        _record(db, run, row, user_id)
    db.flush()


def _missing_mentions(item):
    assigned = {key for link in item.rules for key in link["mention_ids"]}
    return any(m.get("mention_id") not in assigned for m in item.mentions)


def _advance(target, item, links, *, explicit=False):
    from .evidence_identity import Narrative, parse_statement, semantic_fingerprint, statement_data

    if not links:
        raise invalid()
    by_id = {link["fingerprint"]: link for link in item.rules}
    allowed = {
        None: {"EXTRACTED"},
        "EXTRACTED": {"VERIFIED", "FAILED", "CONFLICTED"},
        "VERIFIED": {"MERGED", "FAILED", "CONFLICTED"},
        "FAILED": {"EXTRACTED"},
    }
    seen = set()
    for entry in links:
        rule = parse_statement(entry["rule"])
        key = semantic_fingerprint(rule)
        status = entry["status"]
        reason = entry["reason"].strip()
        old = by_id.get(key, {}).get("status")
        matching = [
            m.get("mention_id")
            for m in item.mentions
            if explicit
            or all(
                not m.get(k) or m[k].strip() == getattr(rule, k)
                for k in ("business_domain", "applicable_scope")
            )
        ]
        ids = entry.get(
            "mention_ids",
            by_id.get(key, {}).get("mention_ids", matching if len(matching) == 1 else []),
        )
        if (
            not ids
            or not isinstance(ids, list)
            or not set(ids) <= set(matching)
            or old
            and set(ids) != set(by_id[key]["mention_ids"])
        ):
            raise invalid()
        if (
            key in seen
            or rule.target != target
            or not 0 < len(reason) <= 512
            or status not in allowed.get(old, set())
        ):
            raise invalid()
        seen.add(key)
        by_id[key] = dict(
            fingerprint=key,
            mention_ids=ids,
            status=status,
            reason=reason,
            rule=statement_data(rule),
            **(
                {"physical_evidence": entry["physical_evidence"]}
                if "physical_evidence" in entry
                else {}
            ),
            destination=(
                rule.statement_type
                if isinstance(rule, Narrative)
                else "metric_candidate"
                if rule.statement_type == "formula"
                else "rule"
            ),
        )
    return list(by_id.values())


def _check_conflicts(db, run, touched, active):
    from .evidence_identity import Narrative, conflicts, parse_statement, subject

    # Compare distinct rules once. Every location keeps its own verification state.
    rules = {}
    sources = {}
    groups = {}
    for row in db.scalars(select(Evidence).filter_by(run_id=run.run_id, required=True)):
        for entry in row.rules:
            key = entry["fingerprint"]
            if key not in rules:
                candidate = parse_statement(entry["rule"])
                if isinstance(candidate, Narrative):
                    continue
                rules[key] = candidate
                groups.setdefault(subject(rules[key]), []).append(key)
            sources.setdefault(key, []).append(row)
    disputed = set()
    for key in active & rules.keys():
        for other in groups[subject(rules[key])]:
            if key != other and conflicts(rules[key], rules[other]):
                disputed.update((key, other))
    reason = "相同语境的规则在相交有效期内存在分歧"
    for key in disputed:
        for item in sources[key]:
            item.status = "CONFLICTED"
            item.reason = reason
            item.rules = [
                dict(r, status="CONFLICTED", reason=reason) if r["fingerprint"] in disputed else r
                for r in item.rules
            ]
            touched[item.fingerprint] = item
