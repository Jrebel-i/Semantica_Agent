"""Read-only migration projections. Callers authorize the frozen project before disclosure."""

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import groupby
from operator import attrgetter
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select, tuple_

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.checkpoints import STAGE1_PROTOCOL_V3
from semantica_agent.modules.documents.models import ZoneADocumentVersion, ZoneAMigrationTask
from semantica_agent.modules.documents.snapshots import _encode, verified_payload
from semantica_agent.modules.semantics.baselines import load_baseline_file_records
from semantica_agent.modules.semantics.mapping_types import MappingAsset, build_assets
from semantica_agent.modules.semantics.validator import load_zone_c
from semantica_agent.semantic_audit.contracts import SemanticAuditResponse
from semantica_agent.semantic_audit.grounding import has_sensitive_content

from .evidence_ledger import Evidence, Run
from .filter_facts import FilterFact, public_filter_text
from .mapping_evidence import CandidateRecallIndex, classify_binding_need
from .migration_verification import _check_target, _verified_batches
from .models import DistillationRevision
from .native_plan import _ref_contains_restricted
from .semantic_verify import PROTOCOL_V3
from .sql_variant_admission import _canonical_filter_list
from .synthesis_records import Operation, digest


class MigrationAssetSummary(BaseModel):
    ontology_created: int = 0
    ontology_reused: int = 0
    semantic_models_created: int = 0
    semantic_models_reused: int = 0
    mapping_files_created: int = 0
    mapping_files_reused: int = 0
    bindings_created: int = 0
    bindings_reused: int = 0
    topics_created: int = 0
    topics_reused: int = 0
    pending_metrics_count: int = 0
    evidence_blocked_count: int = 0
    conflict_blocked_count: int = 0
    complete: bool = True


class MigrationVerificationSummary(BaseModel):
    protocol: str | None = None
    rules_version: str | None = None
    primary_model: str | None = None
    verifier_1_model: str | None = None
    verifier_2_model: str | None = None
    stage1_status: Literal["verified_dual", "incomplete", "unknown"] = "unknown"
    stage2_status: Literal["verified_dual", "incomplete", "pending", "unknown"] = "unknown"
    verifier_1_passed: int = 0
    verifier_1_total: int = 0
    verifier_2_passed: int = 0
    verifier_2_total: int = 0
    auto_approval_eligible: bool | None = None
    auto_approval_blockers: list[str] = Field(default_factory=list)


class SynthesisMappingLink(BaseModel):
    binding_ref: str
    concept_display_name: str | None = None
    semantic_model: str | None = None
    logical_field: str | None = None
    role_alias: str | None = None
    filter_predicate: str | None = None
    source_table: str | None = None
    reused: bool


class SynthesisTopicLink(BaseModel):
    knowledge_ref: str
    title: str | None = None
    section_anchor: str | None = None
    write_reason: str | None = None
    owner_names: list[str] = Field(default_factory=list)
    standalone: bool


class SynthesisFilterFactView(BaseModel):
    fact_id: str
    kind: str
    purpose_label: str
    public_text: str
    structured_target: str | None = None
    topic_paragraph: str | None = None
    predicate: str | None = None
    issues: list[str] = Field(default_factory=list)
    source_lines: list[int] = Field(default_factory=list)


@dataclass
class AssetProjection:
    assets: dict[str, MappingAsset] = field(default_factory=dict)
    added: set[str] = field(default_factory=set)
    changed: set[str] = field(default_factory=set)
    complete: bool = True
    candidate_terms: set[str] = field(default_factory=set)


_INVALID = (AppError, ValueError, TypeError, KeyError, IndexError, AttributeError)


def _revision_assets(baseline, revision):
    from .usecases import reviewed_files, verify_review_evidence

    docs = {}
    changes = verify_review_evidence(revision)["changed_keys"]
    files, paths = reviewed_files(revision)
    for item in files:
        if item["operation"] != "delete":
            path = item["file_path"]
            docs[path] = load_zone_c(path, item["yaml_content"])
    assets = {ref: asset for ref, asset in baseline.items() if asset.file_path not in paths}
    assets.update(build_assets(docs, include_yaml=False))
    return AssetProjection(
        assets,
        {c["ref"] for c in changes if c["change"] == "added"},
        {c["ref"] for c in changes if c["change"] != "removed"},
    )


def _projections(db, project_id, keys):
    try:
        baseline = build_assets(
            {p: f.structured_doc for p, f in load_baseline_file_records(db, project_id).items()},
            include_yaml=False,
        )
        if (None, None) in keys:
            yield (None, None), AssetProjection(baseline)
    except _INVALID:
        return
    requested = {(pid, rev) for pid, rev in keys if pid and rev}
    if not requested:
        return
    rev = DistillationRevision
    for revision in db.scalars(
        select(rev)
        .where(rev.project_id == project_id, tuple_(rev.proposal_id, rev.revision).in_(requested))
        .execution_options(yield_per=16)
    ):
        try:
            yield (revision.proposal_id, revision.revision), _revision_assets(baseline, revision)
        except _INVALID:
            continue


def review_assets(db, run, entries, *, user_id, settings):
    key = run.proposal_id, run.revision
    projection = dict(_projections(db, run.project_id, {key})).get(
        key, AssetProjection(complete=False)
    )
    frozen = run.frozen
    if not projection.complete or frozen.get("project_type") != "warehouse":
        return projection
    # The ledger retains explicit physical proof, but discards recall-only hints.
    # Rebuild just the presence flag for this page against the same sealed release.
    terms = {
        link["rule"]["target"]
        for row in entries
        for link in row.rules
        if not link.get("mapping_refs")
        and link.get("rule", {}).get("target")
        and classify_binding_need(link["rule"]) != "not_required"
        and not any(
            m.get("physical_candidates")
            for m in row.mentions
            if m.get("mention_id") in link.get("mention_ids", [])
        )
    }
    if terms:
        from .frozen_sources import _read

        actual, view = _read(
            db.get_bind(),
            settings,
            run.project_id,
            user_id,
            frozen["release_id"],
            frozen["backend"],
            source_only=True,
        )
        if actual["manifest_digest"] != frozen["manifest_digest"] or not view.a_recall_enabled:
            raise AppError.conflict("A_EVIDENCE_STALE", "请重新核对来源")
        index = CandidateRecallIndex(
            view.manifest,
            project_id=run.project_id,
            release_id=frozen["release_id"],
            manifest_digest=frozen["manifest_digest"],
        )
        projection.candidate_terms = {
            t for t in terms if any(not c.get("exclusion_reason") for c in index.recall(t))
        }
    return projection


_GROUPS = {
    "rule": "ontology",
    "concept": "ontology",
    "scenario": "ontology",
    "dataset": "semantic_models",
    "metric": "semantic_models",
    "knowledge": "topics",
    "binding": "bindings",
    "mapping": "mapping_files",
    "pending_metric": "pending_metrics",
}


@dataclass
class _TaskAssets:
    summary: MigrationAssetSummary = field(default_factory=MigrationAssetSummary)
    refs: dict = field(default_factory=lambda: defaultdict(set))
    created: dict = field(default_factory=lambda: defaultdict(set))
    reused: dict = field(default_factory=lambda: defaultdict(set))

    def collect(self, key, links):
        refs = self.refs[key]
        for link in links:
            target = link.get("target_ref")
            if not link.get("destination") or link.get("status") != "MERGED":
                self.summary.complete = False
            if target:
                refs.add(target)
            elif link.get("destination") not in ("skip", "review_blocker"):
                self.summary.complete = False
            refs.update(link.get("mapping_refs", []))
            refs.update(link.get("topic_owners", []))
            refs.update(link.get("concept_identities", {}))
            if paragraph := link.get("paragraph"):
                refs.add(paragraph.split("#")[0])

    def count(self, key, projection):
        refs = self.refs[key]
        # An unchanged sibling in an updated file is not automatically a reuse.
        refs.update(r for r in projection.changed if not r.startswith("binding:"))
        for ref in list(refs):
            asset = projection.assets.get(ref)
            if not asset:
                self.summary.complete = False
                continue
            if asset.kind == "binding":
                refs.add(asset.payload["concept_ref"])
                refs.add(f"mapping:{asset.payload['ontology']}.{asset.payload['model']}")
            if asset.kind in ("binding", "metric") and asset.dataset:
                refs.add("dataset:" + asset.dataset)
            refs.update(item["ref"] for item in asset.payload.get("knowledge_refs", []))
        for ref in refs:
            asset = projection.assets.get(ref)
            if not asset:
                self.summary.complete = False
            elif group := _GROUPS.get(asset.kind):
                bucket = self.created if ref in projection.added else self.reused
                bucket[group].add(asset.file_path if group == "mapping_files" else ref)

    def result(self):
        for group in set(_GROUPS.values()):
            new, old = self.created[group], self.reused[group]
            if group == "pending_metrics":
                self.summary.pending_metrics_count = len(new | old)
            else:
                setattr(self.summary, group + "_created", len(new))
                setattr(self.summary, group + "_reused", len(old - new))
        return self.summary


def task_asset_summaries(db, project_id, task_ids):
    """Read all targets in the requested tasks, independent of run/evidence pagination."""
    tasks = {key: _TaskAssets() for key in task_ids}
    if not tasks:
        return {}
    scope = (Run.project_id == project_id, Run.task_id.in_(tasks))
    by_revision = defaultdict(set)
    missing = {}
    for run in db.execute(
        select(
            Run.run_id, Run.task_id, Run.proposal_id, Run.revision, Run.phase, Run.blocker_kind
        ).where(*scope)
    ):
        key = run.proposal_id, run.revision
        task = tasks[run.task_id]
        if run.proposal_id or run.phase == "merged":
            by_revision[key].add(run.task_id)
            missing[run.run_id] = task
        if run.phase == "blocked":
            if run.blocker_kind == "conflict":
                task.summary.conflict_blocked_count += 1
            elif run.blocker_kind in ("evidence", "dependency"):
                task.summary.evidence_blocked_count += 1
    query = (
        select(
            Run.run_id,
            Run.task_id,
            Run.proposal_id,
            Run.revision,
            Run.phase,
            Evidence.mentions,
            Evidence.rules,
            Evidence.status,
            Evidence.anchor["project_id"].as_string().label("pid"),
        )
        .join(Evidence, Evidence.run_id == Run.run_id)
        .where(*scope, Evidence.required)
    )
    for row in db.execute(query.execution_options(yield_per=256)):
        task = tasks[row.task_id]
        if (
            row.pid != project_id
            or (row.phase == "merged" and row.status != "MERGED")
            or (row.status == "MERGED" and (not row.rules or not row.mentions))
        ):
            task.summary.complete = False
            continue
        if row.status == "MERGED":
            missing.pop(row.run_id, None)
            try:
                assigned = {mid for link in row.rules for mid in link.get("mention_ids", [])}
                if any(m.get("mention_id") not in assigned for m in row.mentions):
                    task.summary.complete = False
                task.collect((row.proposal_id, row.revision), row.rules)
            except _INVALID:
                task.summary.complete = False
    for task in missing.values():
        task.summary.complete = False
    if by_revision:
        for key, projection in _projections(db, project_id, by_revision):
            for tid in by_revision.pop(key):
                tasks[tid].count(key, projection)
        for ids in by_revision.values():
            for tid in ids:
                tasks[tid].summary.complete = False
    return {key: task.result() for key, task in tasks.items()}


def _snapshot_status(raw, snapshot):
    try:
        audited = json.loads(raw)
        audit = audited["semantic_audit"]
        if (
            audit["protocol"] != STAGE1_PROTOCOL_V3
            or hashlib.sha256(_encode(audit)).hexdigest()
            != snapshot.get("semantic_audit_receipt_sha256")
            or not isinstance(audit["verifier_models"], list)
        ):
            return "unknown"
        models = [audit["primary_model"], *audit["verifier_models"]]
        coverage = audit["source_coverage"]
        keys = {item["source_id"] for item in coverage}
        votes = audit["verifier_verdicts"]
        if (
            not keys
            or len(keys) != len(coverage)
            or not all(isinstance(m, str) and m.strip() for m in models)
        ):
            return "unknown"
        if audit["quorum_required"] != 2 or len(models) != 3 or len(set(models)) != 3:
            return "incomplete"
        if set(votes) != {"verifier_1", "verifier_2"}:
            return "unknown"
        for rows in votes.values():
            if rows.keys() != keys or any(v["source_id"] != k for k, v in rows.items()):
                return "unknown"
            if any(v["verdict"] != "PASS" for v in rows.values()):
                return "incomplete"
        if audited["final_status"] != "migrating" or any(
            audited.get(k)
            for k in (
                "verification_diffs",
                "pending_verification_items",
                "business_questions",
                "partial_quarantine",
            )
        ):
            return "incomplete"
        return "verified_dual"
    except _INVALID:
        return "unknown"


def _snapshot_statuses(db, project_id, versions):
    if not versions:
        return {}
    v, t = ZoneADocumentVersion, ZoneAMigrationTask
    query = (
        select(
            v.doc_id,
            v.version_id,
            v.parser_version,
            v.snapshot_sha256,
            t.task_id,
            t.verification_payload_json,
        )
        .join(t, t.version_id == v.version_id)
        .where(
            v.project_id == project_id,
            t.project_id == project_id,
            t.doc_id == v.doc_id,
            v.version_id.in_(versions),
            v.snapshot_sha256 == t.candidate_manifest_sha256,
            v.snapshot_sha256 != "",
            t.stage == "import_confirmed",
            ~t.stale_ignored,
        )
    )
    statuses = {}
    for doc, version, parser, sha, task_id, raw in db.execute(
        query.execution_options(yield_per=32)
    ):
        key = doc, version, parser
        try:
            snapshot = verified_payload(db, project_id, doc, version, sha)
            if snapshot["task_id"] == task_id and snapshot["parser_version"] == parser:
                statuses[key] = _snapshot_status(raw, snapshot)
        except _INVALID:
            statuses[key] = "unknown"
    return statuses


def _identifier(value):
    if (
        isinstance(value, str)
        and re.fullmatch(r"[\w./:@+-]{1,128}", value)
        and not has_sensitive_content(value)
        and "://" not in value
    ):
        return value
    return None


def _frozen_plan(run):
    config = run.config if isinstance(run.config, dict) else {}
    models = config.get("models")
    names = (
        [_identifier(m.get("model")) if isinstance(m, dict) else None for m in models]
        if isinstance(models, list)
        else []
    )
    primary, first, second = (names + [None] * 3)[:3]
    summary = MigrationVerificationSummary(
        protocol=_identifier(config.get("protocol")),
        rules_version=_identifier(config.get("rules")),
        primary_model=primary,
        verifier_1_model=first,
        verifier_2_model=second,
    )
    return summary, len(names) == len(set(names)) == 3 and None not in names


def _receipt(run, rows, evidence, snapshots, manual, settings):
    summary, independent = _frozen_plan(run)
    verified = {}
    statuses = set()
    for entry in evidence:
        anchor = entry.anchor
        key = anchor.get("doc_id"), anchor.get("version_id"), anchor.get("parser_version")
        statuses.add(
            snapshots.get(key, "unknown")
            if anchor.get("project_id") == run.project_id
            else "unknown"
        )
        if entry.status in ("MERGED", "VERIFIED") and entry.rules:
            try:
                rules = {
                    (r["fingerprint"], tuple(sorted(r.get("mention_ids", []))))
                    for r in entry.rules
                    if r["status"] == entry.status
                }
            except _INVALID:
                continue
            if len(rules) == len(entry.rules):
                verified[entry.fingerprint] = rules
    if statuses and "unknown" not in statuses:
        summary.stage1_status = "incomplete" if "incomplete" in statuses else "verified_dual"
    if summary.protocol == PROTOCOL_V3:
        if rows:
            summary.stage2_status = "incomplete"
            if independent and len(verified) == len(evidence) and _check_target(rows, verified):
                summary.stage2_status = "verified_dual"
        elif run.phase in ("discovered", "running", "extracting", "verifying", "queued"):
            summary.stage2_status = "pending"
        _count_votes(summary, rows)
    _approval_status(summary, run, evidence, manual, settings)
    return summary


def _approval_status(summary, run, evidence, manual, settings):
    reasons = summary.auto_approval_blockers
    if settings and settings.distillation_require_manual_approval:
        reasons.append("平台当前要求全人工审批")
    if manual:
        reasons.append("存在人工补证或排除记录")
    if run.previous_id or (run.revision or 0) > 1:
        reasons.append("非首次迁移或提案已经修订")
    if run.blocker_kind in ("evidence", "conflict", "dependency") or any(
        e.status in ("CONFLICTED", "QUARANTINED") for e in evidence
    ):
        reasons.append("存在业务分歧或待补证阻断")
    elif run.phase != "merged" or run.blocker or not run.proposal_id:
        reasons.append("尚无可批准的合并提案")
    if "unknown" in (summary.stage1_status, summary.stage2_status):
        reasons.append("历史执行记录缺失，无法核实三模型回执")
    elif summary.stage1_status != "verified_dual" or summary.stage2_status != "verified_dual":
        reasons.append("缺少完整的两阶段三模型核验回执")
    summary.auto_approval_eligible = False if reasons else (True if settings else None)


def _count_votes(summary, rows):
    # A repair invalidates both prior votes for exactly its input sources.
    repaired = {
        key
        for row in rows
        if row.stage == "repair" and isinstance(row.inputs, list)
        for key in row.inputs
        if isinstance(key, str)
    }
    for slot in (1, 2):
        votes = {}
        for row in rows:
            if (
                row.stage != f"audit_{slot}"
                or row.role != f"verifier_{slot}"
                or row.protocol_version != PROTOCOL_V3
                or not isinstance(row.inputs, list)
                or row.group_digest != digest(row.inputs)
                or row.checksum != digest(row.result)
            ):
                continue
            try:
                for vote in SemanticAuditResponse.model_validate(row.result).verdicts:
                    if vote.source_id in row.inputs and row.repair_round == int(
                        vote.source_id in repaired
                    ):
                        votes[vote.source_id] = vote.verdict == "PASS"
            except _INVALID:
                continue
        setattr(summary, f"verifier_{slot}_passed", sum(votes.values()))
        setattr(summary, f"verifier_{slot}_total", len(votes))


def verification_summaries(db, runs, *, settings=None):
    runs = {r.run_id: r for r in runs if r.source == "migration"}
    if not runs:
        return {}
    project_id = next(iter(runs.values())).project_id
    if any(r.project_id != project_id for r in runs.values()):
        raise ValueError("执行不属于同一项目")
    manual = set(
        db.scalars(
            select(Operation.run_id).where(
                Operation.run_id.in_(runs),
                Operation.action.in_(("supplement", "exclude", "keep"))
                | Operation.result["manual_review"].as_boolean().is_(True),
            )
        )
    )
    evidence = defaultdict(list)
    versions = set()
    for row in db.execute(
        select(
            Evidence.run_id, Evidence.fingerprint, Evidence.anchor, Evidence.status, Evidence.rules
        ).where(Evidence.run_id.in_(runs), Evidence.required)
    ):
        evidence[row.run_id].append(row)
        versions.add(row.anchor.get("version_id"))
    snapshots = _snapshot_statuses(db, project_id, versions)
    result = {}
    for rid, rows in groupby(_verified_batches(db, list(runs)), attrgetter("run_id")):
        result[rid] = _receipt(
            runs[rid], list(rows), evidence[rid], snapshots, rid in manual, settings
        )
    for rid in runs.keys() - result.keys():
        result[rid] = _receipt(runs[rid], [], evidence[rid], snapshots, rid in manual, settings)
    return result


def run_verification_summary(db, run, *, settings=None):
    return verification_summaries(db, [run], settings=settings).get(run.run_id)


_PURPOSES = dict(
    required="必选过滤",
    default_freq="默认固定筛选",
    default_adjustable="可调整默认",
    default_unconfirmed="待确认默认",
    exploratory="可选业务筛选",
    example="示例说明",
    note_only="补充说明",
)


def _safe(value, restricted):
    if not isinstance(value, str) or not value or restricted is None:
        return None
    if (
        _ref_contains_restricted(value, restricted)
        or any(name and name.casefold() in value.casefold() for name in restricted)
        or re.search(
            r"\b(?:select|insert|delete|update|drop|alter|union|from|join)\b|;|--|/\*", value, re.I
        )
    ):
        return None
    return value


def _name(asset, restricted):
    if asset and asset.name != asset.ref and _safe(asset.ref, restricted):
        return _safe(asset.name, restricted)
    return None


def _mapping_details(refs, projection, restricted):
    assets = projection.assets
    for ref in dict.fromkeys(refs):
        binding = assets.get(ref)
        if not binding or binding.kind != "binding" or not _safe(ref, restricted):
            continue
        data = binding.payload
        dataset = assets.get("dataset:" + binding.dataset) if binding.dataset else None
        table = dataset.table_ref if dataset else None
        yield SynthesisMappingLink(
            binding_ref=ref,
            concept_display_name=_name(assets.get(data["concept_ref"]), restricted),
            semantic_model=_safe(data["model"], restricted),
            logical_field=_safe(", ".join(data["fields"]), restricted),
            role_alias=_safe(data.get("role_alias"), restricted),
            filter_predicate=_safe(data.get("filter_predicate"), restricted)
            if _safe(table, restricted)
            else None,
            source_table=_safe(table, restricted),
            reused=ref not in projection.added,
        )


def _mapping_status(link, projection, mentions, blocker_code):
    refs = link.get("mapping_refs") or []
    if refs:
        if not all(ref in projection.assets for ref in refs):
            return "unknown"
        return "bound" if projection.added.intersection(refs) else "reused"
    rule = link["rule"]
    ids = link.get("mention_ids", [])
    related = [m for m in mentions if m.get("mention_id") in ids]
    candidates = [
        c
        for item in [link, rule, *related]
        for c in item.get("recalled_candidates", [])
        if not c.get("exclusion_reason")
    ]
    explicit = any(item.get("physical_candidates") for item in [link, rule, *related])
    need = classify_binding_need(
        rule, has_explicit_mapping=explicit or bool(candidates), recall_candidates=candidates
    )
    if rule.get("statement_type") in ("process", "skip", "reference", "catalog", "directory"):
        return "not_required"
    if candidates or (not explicit and rule.get("target") in projection.candidate_terms):
        return "candidate_pending"
    if (
        need != "not_required"
        or blocker_code in ("MAPPING_UNPROVEN", "MAPPING_AMBIGUOUS")
        or link.get("destination") == "pending_metrics"
    ):
        return "missing_evidence"
    return "not_required"


def _topic_details(link, assets, restricted):
    if link.get("destination") not in ("topic", "reuse"):
        return None
    ref, _, anchor = (link.get("paragraph") or link.get("target_ref") or "").partition("#")
    topic = assets.get(ref)
    if not topic or topic.kind != "knowledge" or not _safe(ref, restricted):
        return None
    owners = [
        assets[r]
        for r in link.get("topic_owners", [])
        if r in assets
        and _safe(r, restricted)
        and any(item["ref"] == ref for item in assets[r].payload.get("knowledge_refs", []))
    ]
    anchors = {s["section_anchor"] for s in topic.payload["sections"]}
    return SynthesisTopicLink(
        knowledge_ref=ref,
        title=_name(topic, restricted),
        section_anchor=anchor if anchor in anchors else None,
        write_reason=_safe(link.get("reason"), restricted),
        owner_names=list(
            dict.fromkeys(name for owner in owners if (name := _name(owner, restricted)))
        ),
        standalone=not owners,
    )


def _filter_views(link, assets, restricted):
    raw = link.get("delivered_facts")
    if not isinstance(raw, list) or not raw:
        return
    target = assets.get(link.get("target_ref"))
    payload = target.payload if target else {}
    required = set(_canonical_filter_list(payload.get("required_filters", [])))
    paragraphs = {}
    owners = {
        r["ref"] for r in payload.get("knowledge_refs", []) if r.get("purpose") == "explanation"
    }
    for ref in owners:
        if ref not in assets or not _safe(ref, restricted):
            continue
        topic = assets[ref].payload
        lines = topic.get("markdown", "").splitlines()
        for section in topic.get("sections", []):
            text = "\n".join(lines[section["start_line"] - 1 : section["end_line"]])
            paragraphs[ref, text] = ref + "#" + section["section_anchor"]
    for item in raw:
        try:
            fact = FilterFact.model_validate(item)
            text = public_filter_text(fact)
        except _INVALID:
            continue
        issues = []
        predicate = fact.logical_predicate or fact.predicate
        compiled = set(_canonical_filter_list([predicate])) if predicate else set()
        structured = "required_filters" if compiled and compiled <= required else None
        paragraph = paragraphs.get((fact.knowledge_ref, text))
        if fact.missing_condition_label or (
            not fact.values
            and fact.operator not in ("IS NULL", "IS NOT NULL")
            and fact.kind != "note_only"
        ):
            issues.append("缺少取值")
        if fact.kind == "default_unconfirmed":
            issues.append("待确认强制性")
        if fact.knowledge_ref and fact.knowledge_ref not in owners:
            issues.append("未找到引用方")
        if (not fact.predicate and not fact.substantive_notes) or (
            fact.knowledge_ref
            and not paragraph
            and any(t in fact.notes for r, t in paragraphs if r == fact.knowledge_ref)
        ):
            issues.append("仅剩分类")
        elif fact.knowledge_ref and not paragraph:
            issues.append("未找到对应段落")
        if fact.executable and not structured:
            issues.append("未编入必选过滤")
        if structured and not fact.executable:
            issues.append("非必选条件进入必选过滤")
        # Match the actual paragraph before masking its field name for this reader.
        display_text = text
        if not _safe(fact.public_field or fact.field_name, restricted) and text:
            display_text = public_filter_text(fact.model_copy(update={"public_field": "该字段"}))
        yield SynthesisFilterFactView(
            fact_id=_safe(fact.fact_id, restricted) or digest(fact.fact_id),
            kind=fact.kind,
            purpose_label=_PURPOSES[fact.kind],
            public_text=_safe(display_text, restricted) or "",
            structured_target=structured,
            topic_paragraph=paragraph,
            predicate=_safe(predicate, restricted) if _safe(fact.predicate, restricted) else None,
            issues=issues,
            source_lines=sorted({span.start_line for span in fact.spans}),
        )


def enrich_rule_link(link, projection, *, restricted, mentions=(), blocker_code=None):
    """Only emit resolved fields. Never accept a precomputed projection from the ledger."""
    visible = restricted is not None and projection.complete
    assets = projection.assets if visible else {}
    return dict(
        target_display_name=_name(assets.get(link.get("target_ref")), restricted),
        mapping_status=_mapping_status(link, projection, mentions, blocker_code)
        if visible
        else "unknown",
        mapping_details=list(_mapping_details(link.get("mapping_refs", []), projection, restricted))
        if visible
        else [],
        topic_details=_topic_details(link, assets, restricted),
        filter_facts=list(_filter_views(link, assets, restricted)) if visible else [],
    )
