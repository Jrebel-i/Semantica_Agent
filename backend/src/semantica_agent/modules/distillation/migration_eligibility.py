"""Project-scoped, read-only eligibility for all runs of each displayed proposal."""

import json
from collections import defaultdict

from sqlalchemy import select

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.models import Build
from semantica_agent.modules.documents.snapshots import snapshot_catalog
from semantica_agent.modules.projects.pg_scope import _runtime_evolution_binding

from .evidence_ledger import Decision
from .evolution_models import EvolutionRevisionSource, EvolutionSignal
from .evolution_policy import _manual_marker, _verified_history
from .feedback import PREFIXES, Feedback, Mention
from .models import DistillationProposal, DistillationRevision

_UNREADABLE = (AppError, ValueError, KeyError, TypeError, AttributeError, RecursionError)


def _revision_blockers(proposal, revision, paths, reasons):
    from .usecases import (
        _review_counts,
        _review_requirements,
        reviewed_files,
        verify_review_evidence,
    )

    if proposal.source != "migration":
        reasons.append("提案来源不是文档迁移")
    if proposal.current_revision > 1:
        reasons.append("提案已经人工修订")
    if not revision or not revision.base_c_commit or not revision.evidence_sha256:
        reasons.append("缺少可核验的当前修订")
        return set()
    impact = verify_review_evidence(revision)
    files, bases = reviewed_files(revision)
    changes = {item["ref"] for item in impact.get("changed_keys", [])}
    if not files or impact.get("review_only_blocker"):
        reasons.append("提案仅供审校，存在只审阻断")
    if impact.get("evidence_only"):
        reasons.append("仅证据变化，需人工审批")
    if impact.get("unassigned_metric") or impact.get("unassigned"):
        reasons.append("存在待归属指标")
    if not changes or impact.get("retirements") or any(f["operation"] == "delete" for f in files):
        reasons.append("缺少新增或更新内容，或包含删除、停用操作")
    if _manual_marker(impact) or impact.get("is_user_correction_claim"):
        reasons.append("提案含人工纠错或补充信号")
    fields = _review_requirements(revision, proposal)
    if (
        any(
            fields[k]
            for k in ("pending_items", "conflicts", "ambiguous_candidates", "clarifications")
        )
        or revision.decision_rationale
        or _review_counts(proposal, fields)[0]
    ):
        reasons.append("存在未决冲突、待澄清项或人工裁决")
    if paths is None:
        reasons.append("无法核验其他活跃提案的文件路径")
    elif any(paths[path] - {proposal.proposal_id} for path in bases):
        reasons.append("与其他活跃提案存在重叠文件")
    return changes


def _manual_signals(db, project_id, revisions, changes, grouped):
    """Index the same frozen and outstanding feedback as evolution_policy by proposal."""
    _runtime_evolution_binding(db, project_id, require_active=False)
    by_ref, by_target, by_item = defaultdict(set), defaultdict(set), defaultdict(set)
    flagged = set()
    for pid, rev in revisions.items():
        for ref in changes[pid]:
            by_ref[ref].add(pid)
        for run in grouped[pid]:
            by_target[run.target.strip().casefold()].add(pid)
        for item in json.loads(rev.evidence_refs_json):
            by_item[item].add(pid)
    for source, signal in db.execute(
        select(EvolutionRevisionSource, EvolutionSignal)
        .outerjoin(EvolutionSignal, EvolutionSignal.signal_id == EvolutionRevisionSource.signal_id)
        .where(
            EvolutionRevisionSource.project_id == project_id,
            EvolutionRevisionSource.proposal_id.in_(revisions),
        )
    ):
        pid = source.proposal_id
        if source.source_type not in ("zone_a", "zone_b", "zone_c"):
            flagged.add(pid)
        if source.source_type in PREFIXES:
            by_item[source.source_id].add(pid)
        if signal:
            payload = json.loads(signal.payload_json)
            if signal.project_id != project_id or _manual_marker(payload):
                flagged.add(pid)
            for item in (signal.source_ref, payload.get("item_id")):
                if item:
                    by_item[item].add(pid)
    for channel, details in db.execute(
        select(Feedback.channel, Feedback.details).where(
            Feedback.project_id == project_id,
            Feedback.status.not_in(("closed", "rejected")),
            Feedback.channel.in_(("gaps", "correction")),
        )
    ):
        if channel == "correction":
            flagged.update(by_ref.get(details.get("target_entity_ref"), ()))
        elif details.get("source_kind") == "mcp_supplement":
            for term in details["missing_concepts"]:
                flagged.update(by_target.get(term.strip().casefold(), ()))
    for item, details, mention in db.execute(
        select(Feedback.item_id, Feedback.details, Mention)
        .outerjoin(Mention)
        .where(
            Feedback.project_id == project_id,
            Feedback.details["proposal_id"].as_string().in_(revisions)
            | Feedback.item_id.in_(by_item)
            | Mention.receipt_id.in_(by_item)
            | Mention.fingerprint.in_(by_item),
        )
    ):
        if _manual_marker(details) or (
            mention
            and (
                _manual_marker(mention.fields or {})
                or (mention.source_ref or "").startswith(("mcp_corr:", "mcp_supp:"))
            )
        ):
            flagged.add(details.get("proposal_id"))
            flagged.update(by_item.get(item, ()))
            if mention:
                for key in (mention.receipt_id, mention.fingerprint):
                    flagged.update(by_item.get(key, ()))
    return flagged


def _check_histories(db, project_id, grouped, evidence, reasons, candidates, checksums):
    by_run = {r.run_id: pid for pid in candidates for r in grouped[pid]}
    decisions = defaultdict(list)
    for row in db.execute(
        select(Decision.run_id, Decision.fingerprint, Decision.status, Decision.rules)
        .where(Decision.run_id.in_(by_run))
        .order_by(Decision.version)
    ):
        decisions[by_run[row.run_id]].append(row)
    releases = set(
        db.execute(
            select(Build.release_id, Build.a_version, Build.published_digest).where(
                Build.project_id == project_id,
                Build.stage == "published",
                Build.release_id.in_(
                    {r.frozen.get("release_id") for pid in candidates for r in grouped[pid]}
                ),
            )
        )
    )
    catalogs = {}
    for pid in candidates:
        ids = {r.run_id for r in grouped[pid]}
        rows = [
            (rid, e.fingerprint, e.status, e.required, e.rules)
            for rid in ids
            for e in evidence[rid]
        ]
        try:
            if not _verified_history(ids, decisions[pid], rows):
                reasons[pid].append("核验与合并决策记录不一致")
            for run in grouped[pid]:
                frozen = run.frozen
                ref = frozen["a_snapshot_ref"]
                if (
                    frozen["project_id"] != project_id
                    or not frozen["manifest_digest"]
                    or (frozen["release_id"], ref, frozen["manifest_digest"]) not in releases
                ):
                    raise ValueError
                if ref not in catalogs:
                    catalogs[ref] = snapshot_catalog(db, project_id, ref)
                for entry in evidence[run.run_id]:
                    if entry.status == "MERGED":
                        doc, version = entry.anchor["doc_id"], entry.anchor["version_id"]
                        if catalogs[ref][doc] != (version, checksums[doc, version]):
                            raise ValueError
        except _UNREADABLE:
            reasons[pid].append("无法核实冻结发布与来源记录")


def evaluate_proposals(db, project_id, runs, evidence, summaries, settings, checksums):
    from .usecases import _uncommitted_paths

    grouped = defaultdict(list)
    for run in runs.values():
        if run.proposal_id:
            grouped[run.proposal_id].append(run)
    if not grouped:
        return
    p, r = DistillationProposal, DistillationRevision
    paths = defaultdict(set)
    try:
        for pid, files in _uncommitted_paths(db, project_id):
            for path in files:
                paths[path].add(pid)
    except _UNREADABLE:
        paths = None
    current = {
        proposal.proposal_id: (proposal, rev)
        for proposal, rev in db.execute(
            select(p, r)
            .outerjoin(
                r,
                (r.project_id == p.project_id)
                & (r.proposal_id == p.proposal_id)
                & (r.revision == p.current_revision),
            )
            .where(p.project_id == project_id, p.proposal_id.in_(grouped))
        )
    }
    reasons = defaultdict(list)
    candidates, changes = {}, {}
    for pid, members in grouped.items():
        proposal, rev = current.get(pid, (None, None))
        if proposal and proposal.status not in ("pending", "pending_review"):
            for run in members:
                summary = summaries[run.run_id]
                summary.auto_approval_eligible = None
                summary.auto_approval_blockers = ["提案已终结，无法核实当时的平台审批策略"]
            continue
        blockers = reasons[pid]
        for run in members:
            blockers.extend(summaries[run.run_id].auto_approval_blockers)
            if run.source != "migration" or (
                proposal and run.revision != proposal.current_revision
            ):
                blockers.append("关联执行来源或修订不一致")
        if settings and settings.distillation_require_manual_approval:
            blockers.append("平台当前要求全人工审批")
        if not proposal:
            blockers.append("缺少关联提案")
            continue
        try:
            changes[pid] = _revision_blockers(proposal, rev, paths, blockers)
        except _UNREADABLE:
            blockers.append("提案文件或审校证据损坏")
        if not blockers:
            candidates[pid] = rev
    if candidates:
        _check_histories(db, project_id, grouped, evidence, reasons, candidates, checksums)
        try:
            flagged = _manual_signals(db, project_id, candidates, changes, grouped)
        except _UNREADABLE:
            flagged = candidates
        for pid in candidates:
            if pid in flagged:
                reasons[pid].append("存在人工纠错、补充或无法核实的信号")
    for pid, blockers in reasons.items():
        for run in grouped[pid]:
            summary = summaries[run.run_id]
            summary.auto_approval_blockers = list(dict.fromkeys(blockers))
            summary.auto_approval_eligible = False if blockers else (True if settings else None)
