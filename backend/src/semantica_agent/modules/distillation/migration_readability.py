"""Read-only migration projections. Callers authorize the frozen project before disclosure."""

import json
import re
from collections import defaultdict
from dataclasses import dataclass, field
from itertools import groupby
from operator import attrgetter
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import select, tuple_
from sqlalchemy.orm import selectinload

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents.models import (
    ZoneADocumentVersion,
    ZoneAMigrationCall,
    ZoneAMigrationTask,
)
from semantica_agent.modules.documents.snapshots import (
    _validate_staged_receipt,
    dual_receipt_models,
    semantic_receipt_digest,
    verified_payload,
)
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.semantics.baselines import base_c_commit, load_baseline_file_records
from semantica_agent.modules.semantics.mapping_types import MappingAsset, build_assets
from semantica_agent.modules.semantics.validator import StrictYamlError, load_zone_c
from semantica_agent.semantic_audit.grounding import has_sensitive_content

from .budget_ledger import _Reservation
from .evidence_ledger import Evidence, Run
from .filter_facts import FilterFact, public_filter_text, verify_delivered_facts
from .mapping_evidence import CandidateRecallIndex, classify_binding_need
from .migration_eligibility import evaluate_proposals
from .migration_verification import (
    _ROLES,
    _match_receipts,
    _span,
    _stage1_calls_verified,
    _stage1_references_verified,
    _verified_batches,
)
from .models import DistillationRevision
from .native_plan import _ref_contains_restricted
from .semantic_verify import PROTOCOL_V3, RULES_V3, STAGE2_BEHAVIOR_REVISION
from .sql_variant_admission import _canonical_filter_list
from .synthesis_records import BatchRecord, Operation, digest, request_id
from .topic_evidence import SourceSpan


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
    escalation_model: str | None = None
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


class SynthesisFilterSourceSpan(SourceSpan):
    """Authorized document coordinates for a delivered condition."""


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
    source_spans: list[SynthesisFilterSourceSpan] = Field(default_factory=list)


@dataclass
class AssetProjection:
    assets: dict[str, MappingAsset] = field(default_factory=dict)
    added: set[str] = field(default_factory=set)
    changed: set[str] = field(default_factory=set)
    complete: bool = True
    created_paths: set[str] = field(default_factory=set)
    topic_bindings: list = field(default_factory=list)
    topic_owners: dict = field(init=False)
    candidate_rules: set = field(default_factory=set)

    def __post_init__(self):
        self.topic_owners = defaultdict(list)
        for asset in self.assets.values():
            for item in asset.payload.get("knowledge_refs", []):
                self.topic_owners[item["ref"]].append(asset)


_INVALID = (
    AppError,
    StrictYamlError,
    ValueError,
    TypeError,
    KeyError,
    IndexError,
    AttributeError,
    RecursionError,
)


def _revision_assets(baseline, revision):
    from .usecases import reviewed_files, verify_review_evidence

    docs = {}
    impact = verify_review_evidence(revision)
    changes = impact["changed_keys"]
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
        created_paths={f["file_path"] for f in files if f["operation"] == "create"},
        topic_bindings=impact.get("topic_evidence", []),
    )


def _baseline_assets(db, project, commit, current, settings):
    from semantica_agent.modules.semantics.usecases import _resolve_git_adapter

    if commit == "empty_tree":
        return {}
    if commit == current:
        docs = {
            p: f.structured_doc
            for p, f in load_baseline_file_records(db, project.project_id).items()
        }
    else:
        if not re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", commit):
            raise ValueError("无法恢复冻结提交")
        repo = _resolve_git_adapter(
            db.get_bind(),
            project,
            zone_c_git_root=settings.resolved_zone_c_git_root if settings else None,
        )
        docs = {p: load_zone_c(p, text) for p, text in repo.read_tree(commit).items()}
    return build_assets(docs, include_yaml=False)


def _projections(db, project, keys, settings):
    baselines = {}
    commits = {key[0] for key in keys if key[0]}
    current = base_c_commit(db, project) if commits - {"empty_tree"} else None
    for commit in commits:
        try:
            assets = _baseline_assets(db, project, commit, current, settings)
            if (commit, None, None) in keys:
                yield (commit, None, None), AssetProjection(assets)
            baselines[commit] = assets
        except (*_INVALID, OSError):
            continue
    requested = {(pid, rev) for commit, pid, rev in keys if pid and rev and commit in baselines}
    if not requested:
        return
    rev = DistillationRevision
    for revision in db.scalars(
        select(rev)
        .where(
            rev.project_id == project.project_id,
            tuple_(rev.proposal_id, rev.revision).in_(requested),
        )
        .execution_options(yield_per=16)
    ):
        try:
            key = revision.base_c_commit, revision.proposal_id, revision.revision
            if key in keys:
                yield key, _revision_assets(baselines[key[0]], revision)
        except _INVALID:
            continue


def _candidate_key(link):
    return (
        link.get("fingerprint") or digest(link["rule"]),
        tuple(sorted(link.get("mention_ids", []))),
    )


def review_assets(db, run, entries, *, user_id, settings):
    key = run.frozen.get("base_c_commit"), run.proposal_id, run.revision
    projection = dict(_projections(db, db.get(Project, run.project_id), {key}, settings)).get(
        key, AssetProjection(complete=False)
    )
    frozen = run.frozen
    if not projection.complete or frozen.get("project_type") != "warehouse":
        return projection
    # The ledger retains explicit physical proof, but discards recall-only hints.
    # Rebuild just the presence flag for this page against the same sealed release.
    terms = {
        _candidate_key(link): link["rule"]["target"]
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
        if actual["manifest_digest"] != frozen["manifest_digest"]:
            raise AppError.conflict("A_EVIDENCE_STALE", "请重新核对来源")
        if not view.a_recall_enabled:
            return projection
        index = CandidateRecallIndex(
            view.manifest,
            project_id=run.project_id,
            release_id=frozen["release_id"],
            manifest_digest=frozen["manifest_digest"],
        )
        recalled = {
            t
            for t in set(terms.values())
            if any(not c.get("exclusion_reason") for c in index.recall(t))
        }
        projection.candidate_rules = {key for key, term in terms.items() if term in recalled}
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
                if group in ("semantic_models", "mapping_files", "topics"):
                    identity = asset.file_path
                    created = identity in projection.created_paths
                else:
                    identity = ref
                    created = ref in projection.added
                bucket = self.created if created else self.reused
                bucket[group].add(identity)

    def result(self):
        for group in set(_GROUPS.values()):
            new, old = self.created[group], self.reused[group]
            if group == "pending_metrics":
                self.summary.pending_metrics_count = len(new | old)
            else:
                setattr(self.summary, group + "_created", len(new))
                setattr(self.summary, group + "_reused", len(old - new))
        return self.summary


def task_asset_summaries(db, project_id, task_ids, *, settings=None):
    """Read all targets in the requested tasks, independent of run/evidence pagination."""
    tasks = {key: _TaskAssets() for key in task_ids}
    if not tasks:
        return {}
    scope = (Run.project_id == project_id, Run.task_id.in_(tasks))
    by_revision = defaultdict(set)
    missing = {}
    run_keys = {}
    for run in db.execute(
        select(
            Run.run_id,
            Run.task_id,
            Run.proposal_id,
            Run.revision,
            Run.phase,
            Run.blocker_kind,
            Run.frozen["base_c_commit"].as_string().label("commit"),
            Project,
        )
        .join(Project, Project.project_id == Run.project_id)
        .where(*scope)
    ):
        project = run.Project
        key = run.commit, run.proposal_id, run.revision
        run_keys[run.run_id] = key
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
                task.collect(run_keys[row.run_id], row.rules)
            except _INVALID:
                task.summary.complete = False
    for task in missing.values():
        task.summary.complete = False
    if by_revision:
        for key, projection in _projections(db, project, by_revision, settings):
            for tid in by_revision.pop(key):
                tasks[tid].count(key, projection)
        for ids in by_revision.values():
            for tid in ids:
                tasks[tid].summary.complete = False
    return {key: task.result() for key, task in tasks.items()}


def _snapshot_status(db, task, snapshot, calls):
    try:
        audited = json.loads(task.verification_payload_json)
        audit = audited["semantic_audit"]
        if (
            semantic_receipt_digest(audit) != snapshot["semantic_audit_receipt_sha256"]
            or not task.batch_plan_sha256
            or audit["batch_plan_sha256"] != task.batch_plan_sha256
            or audit["mentions_full"] != snapshot["semantic_mentions"]
            or task.generate_model != snapshot["generate_model"]
            or task.verify_model != snapshot["verify_model"]
        ):
            return "unknown"
        if (
            not dual_receipt_models(task, audit)
            or task.stage != "import_confirmed"
            or task.stale_ignored
            or task.status not in ("migrating", "synced", "completed")
            or not task.generated_payload_json
            or not {"generated", "verified"}.issubset(json.loads(task.completed_stages_json))
        ):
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
        try:
            _validate_staged_receipt(task, audit)
        except AppError:
            return "incomplete"
        return (
            "verified_dual"
            if _stage1_calls_verified(db, task, audit, calls=calls)
            else "incomplete"
        )
    except _INVALID:
        return "unknown"


def _snapshot_statuses(db, project_id, versions, *, references=None, checksums=None):
    if not versions:
        return {}
    v, t = ZoneADocumentVersion, ZoneAMigrationTask
    query = (
        select(
            v.doc_id,
            v.version_id,
            v.parser_version,
            v.snapshot_sha256,
            t,
        )
        .options(selectinload(t.batches))
        .join(t, t.version_id == v.version_id)
        .where(
            v.project_id == project_id,
            t.project_id == project_id,
            t.doc_id == v.doc_id,
            v.version_id.in_(versions),
            v.snapshot_sha256 == t.candidate_manifest_sha256,
            v.snapshot_sha256 != "",
        )
    )
    tasks = db.execute(query).all()
    calls = defaultdict(list)
    for call in db.scalars(
        select(ZoneAMigrationCall).where(
            ZoneAMigrationCall.task_id.in_([r[-1].task_id for r in tasks]),
            ZoneAMigrationCall.state == "succeeded",
        )
    ):
        calls[call.task_id].append(call)
    statuses = {}
    for doc, version, parser, sha, task in tasks:
        key = doc, version, parser
        try:
            snapshot = verified_payload(db, project_id, doc, version, sha)
            if snapshot["task_id"] == task.task_id and snapshot["parser_version"] == parser:
                statuses[key] = _snapshot_status(db, task, snapshot, calls[task.task_id])
                if checksums is not None:
                    checksums[doc, version] = sha
                if references and statuses[key] == "verified_dual":
                    payload = json.loads(task.verification_payload_json)
                    for rid, refs in references.get(key, {}).items():
                        try:
                            if not refs or not _stage1_references_verified(snapshot, payload, refs):
                                statuses[rid, key] = "incomplete"
                        except _INVALID:
                            statuses[rid, key] = "unknown"
        except _INVALID:
            statuses[key] = "unknown"
    return statuses


def _identifier(value, *, allow_hash: bool = False):
    pattern = r"[\w./:@#+-]{1,128}" if allow_hash else r"[\w./:@+-]{1,128}"
    if (
        isinstance(value, str)
        and re.fullmatch(pattern, value)
        and not has_sensitive_content(value)
        and "://" not in value
        and not value.startswith("//")
    ):
        return value
    return None


def _frozen_plan(run):
    config = run.config if isinstance(run.config, dict) else {}
    models = config.get("models") or config.get("pinned_models")
    names = (
        [
            _identifier(m.get("model"), allow_hash=True) if isinstance(m, dict) else None
            for m in models
        ]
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


def _receipt(db, run, rows, evidence, snapshots, dispatched, started):
    summary, independent = _frozen_plan(run)
    verified = {}
    statuses = set()
    evidence = [entry for entry in evidence if entry.required]
    for entry in evidence:
        anchor = entry.anchor
        key = anchor.get("doc_id"), anchor.get("version_id"), anchor.get("parser_version")
        statuses.add(
            snapshots.get((run.run_id, key), snapshots.get(key, "unknown"))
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
    if not started and run.phase in ("discovered", "running", "extracting", "verifying", "queued"):
        summary.stage2_status = "pending"
    elif started and summary.protocol == PROTOCOL_V3:
        summary.stage2_status = "incomplete"
        config = run.config
        if (
            independent
            and config.get("models")
            and verified
            and len(verified) == len(evidence)
            and config.get("rules") == config.get("rules_version", RULES_V3) == RULES_V3
            and config.get("behavior_revision") == STAGE2_BEHAVIOR_REVISION
        ):
            models = dict(zip(_ROLES, (m["model"] for m in config["models"]), strict=True))
            counts = defaultdict(int)
            try:
                matched = _match_receipts(
                    db, run, rows, verified, models, dispatched=dispatched, counts=counts
                )
            except _INVALID:
                return summary
            if matched:
                summary.stage2_status = "verified_dual"
            elif all(counts[role, "passed"] == len(verified) for role in _ROLES[1:]):
                # A failed group reduction invalidates an otherwise unanimous result.
                return summary
            for role in _ROLES[1:]:
                for kind in ("total", "passed"):
                    setattr(summary, f"{role}_{kind}", counts[role, kind])
    return summary


def _approval_status(summary, run, evidence, manual):
    reasons = summary.auto_approval_blockers
    if manual:
        reasons.append("存在人工补证或排除记录")
    if run.previous_id or (run.revision or 0) > 1:
        reasons.append("非首次迁移或提案已经修订")
    if run.blocker_kind in ("evidence", "conflict", "dependency") or any(
        e.status in ("CONFLICTED", "QUARANTINED") for e in evidence
    ):
        reasons.append("存在业务分歧或待补证阻断")
    elif (
        run.phase != "merged"
        or run.blocker
        or run.blocker_code
        or run.blocker_kind
        or not run.proposal_id
    ):
        reasons.append("尚无可批准的合并提案")
    if summary.stage2_status == "pending":
        reasons.append("等待执行核验")
    elif "unknown" in (summary.stage1_status, summary.stage2_status):
        reasons.append("历史执行记录缺失，无法核实三模型回执")
    elif summary.stage1_status != "verified_dual" or summary.stage2_status != "verified_dual":
        reasons.append("缺少完整的两阶段三模型核验回执")
    if reasons:
        summary.auto_approval_eligible = False


def _batch_history(db, runs, project_id):
    dispatched = defaultdict(set)
    for rid, tid, aid, req in db.execute(
        select(
            _Reservation.concept_id,
            _Reservation.task_id,
            _Reservation.attempt_id,
            _Reservation.request_id,
        ).where(_Reservation.project_id == project_id, _Reservation.concept_id.in_(runs))
    ):
        if runs[rid].task_id == tid:
            dispatched[rid].add((aid, req))
    started = set(
        db.scalars(select(BatchRecord.run_id).where(BatchRecord.run_id.in_(runs)).distinct())
    )
    escalations = {}
    for rid, stage, attempts in db.execute(
        select(BatchRecord.run_id, BatchRecord.stage, BatchRecord.attempts)
        .where(BatchRecord.run_id.in_(runs), BatchRecord.stage.in_(("extract", "repair")))
        .order_by(BatchRecord.ordinal)
    ):
        for attempt in attempts if isinstance(attempts, list) else ():
            if (
                isinstance(attempt, dict)
                and attempt.get("tier") == "escalation"
                and attempt.get("fenced_dispatch") is True
                and isinstance(attempt.get("request"), str)
                and isinstance(runs[rid].config, dict)
                and attempt.get("escalation_fingerprint")
                and attempt["escalation_fingerprint"] == runs[rid].config.get("escalation")
            ):
                # Escalated sends persist the token, not a separate attempt request_id.
                key = request_id(rid, attempt["request"], stage)
                if (key, f"{key}/model/1") in dispatched[rid]:
                    escalations[rid] = _identifier(attempt.get("model"), allow_hash=True)
    return dispatched, started, escalations


def verification_summaries(db, runs, *, settings=None):
    runs = {r.run_id: r for r in runs if r.source == "migration"}
    if not runs:
        return {}
    project_id = next(iter(runs.values())).project_id
    if any(r.project_id != project_id for r in runs.values()):
        raise ValueError("执行不属于同一项目")
    requested = set(runs)
    proposal_ids = {r.proposal_id for r in runs.values() if r.proposal_id}
    if proposal_ids:
        runs.update(
            (r.run_id, r)
            for r in db.scalars(
                select(Run).where(Run.project_id == project_id, Run.proposal_id.in_(proposal_ids))
            )
        )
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
    references = defaultdict(lambda: defaultdict(set))
    checksums = {}
    for row in db.execute(
        select(
            Evidence.run_id,
            Evidence.fingerprint,
            Evidence.anchor,
            Evidence.status,
            Evidence.rules,
            Evidence.required,
        ).where(Evidence.run_id.in_(runs))
    ):
        evidence[row.run_id].append(row)
        if not row.required:
            continue
        anchor = row.anchor
        versions.add(anchor.get("version_id"))
        key = anchor.get("doc_id"), anchor.get("version_id"), anchor.get("parser_version")
        if row.status in ("MERGED", "VERIFIED"):
            refs = references[key][row.run_id]
            try:
                for link in row.rules:
                    ids = link["mention_ids"]
                    if not ids:
                        raise ValueError
                    refs.update((mid, anchor["section_id"], _span(anchor)) for mid in ids)
            except _INVALID:
                refs.add((None, None, ()))
    snapshots = _snapshot_statuses(
        db, project_id, versions, references=references, checksums=checksums
    )
    dispatched, started, escalations = _batch_history(db, runs, project_id)
    result = {}
    for rid, rows in groupby(_verified_batches(db, list(runs)), attrgetter("run_id")):
        result[rid] = _receipt(db, runs[rid], rows, evidence[rid], snapshots, dispatched[rid], True)
    for rid in runs.keys() - result.keys():
        result[rid] = _receipt(
            db, runs[rid], [], evidence[rid], snapshots, dispatched[rid], rid in started
        )
    for rid, summary in result.items():
        summary.escalation_model = escalations.get(rid)
        _approval_status(summary, runs[rid], evidence[rid], rid in manual)
    evaluate_proposals(db, project_id, runs, evidence, result, settings, checksums)
    return {rid: result[rid] for rid in requested}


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
    need = classify_binding_need(rule, has_explicit_mapping=explicit)
    if need == "not_required":
        return "not_required"
    if blocker_code in ("MAPPING_UNPROVEN", "MAPPING_AMBIGUOUS"):
        return "missing_evidence"
    if candidates or (not explicit and _candidate_key(link) in projection.candidate_rules):
        return "candidate_pending"
    return "missing_evidence"


def _topic_details(link, projection, restricted, source):
    assets = projection.assets
    target = assets.get(link.get("target_ref"))
    ref, _, anchor = (link.get("paragraph") or link.get("target_ref") or "").partition("#")
    if not link.get("paragraph") and target and target.kind != "knowledge":
        refs = target.payload.get("knowledge_refs", [])
        explanations = [r for r in refs if r.get("purpose") == "explanation"]
        choices = explanations or refs
        if len(choices) != 1:
            return None
        ref = choices[0]["ref"]
    topic = assets.get(ref)
    if not topic or topic.kind != "knowledge" or not _safe(ref, restricted):
        return None
    owners = projection.topic_owners.get(ref, [])
    declared = set(link.get("topic_owners", []))
    owners = sorted(owners, key=lambda asset: asset.ref not in declared)
    sections = {s["section_anchor"]: s["content_sha256"] for s in topic.payload["sections"]}
    if anchor and (
        anchor not in sections
        or (link.get("paragraph_sha256") and link["paragraph_sha256"] != sections[anchor])
    ):
        return None
    if link.get("topic_binding_required"):

        def matches(binding):
            row = binding.model_dump() if hasattr(binding, "model_dump") else binding
            return (
                row.get("knowledge_ref") == ref
                and row.get("section_anchor") == anchor
                and not row.get("needs_rebind")
                and row.get("content_sha256") == sections.get(anchor)
                and any(
                    all(span.get(k) == source.get(k) for k in SourceSpan.model_fields)
                    for span in row.get("source_evidence_refs", [])
                )
            )

        if not source or not any(matches(binding) for binding in projection.topic_bindings):
            return None
    return SynthesisTopicLink(
        knowledge_ref=ref,
        title=_name(topic, restricted),
        section_anchor=_safe(anchor, restricted),
        write_reason=_safe(link.get("reason"), restricted),
        owner_names=list(
            dict.fromkeys(name for owner in owners if (name := _name(owner, restricted)))
        ),
        standalone=not owners,
    )


def _warning(index, issue):
    return SynthesisFilterFactView(
        fact_id=f"warning-{index}",
        kind="unknown",
        purpose_label="待核对",
        public_text="",
        issues=[issue],
    )


def _diagnostics(link, blocker_code, details):
    rule = link["rule"]
    codes = set()
    missing = set()
    sources = [link, rule]
    if rule.get("statement_type") in ("formula", "filter", "metric"):
        sources.append(details or {})
        codes.add(blocker_code)
    for source in sources:
        codes.add(source.get("blocker_code"))
        diagnostics = source.get("diagnostics") or {}
        for key in [*source.get("codes", []), *diagnostics]:
            codes.add(key.split(":", 1)[0])
            if (
                key.startswith("FILTER_CONDITION_MISSING")
                and isinstance(diagnostics, dict)
                and key in diagnostics
            ):
                missing.add(digest(diagnostics[key]))
        missing.update(digest(item) for item in source.get("missing_conditions", []))
        if source.get("missing_condition_label"):
            missing.add(digest(source["missing_condition_label"]))
    for _ in range(max(len(missing), int("FILTER_CONDITION_MISSING" in codes))):
        yield "缺少取值"
    if "FILTER_MANDATORY_UNPROVEN" in codes:
        yield "待确认强制性"
    if "FILTER_UNCOVERED" in codes:
        yield "筛选条件无法安全表述"


def _filter_views(link, projection, restricted, blocker_code, details):
    raw = link.get("delivered_facts", [])
    if not isinstance(raw, list):
        raw = [None]
    rows = []
    for index, item in enumerate(raw):
        try:
            fact = FilterFact.model_validate(item)
            public_filter_text(fact)  # A historical operator may no longer be renderable.
            rows.append(fact)
        except _INVALID:
            rows.append(_warning(index, "筛选事实记录损坏"))
    facts = [row for row in rows if isinstance(row, FilterFact)]
    issues = list(_diagnostics(link, blocker_code, details))
    for fact in facts:
        issue = (
            "缺少取值"
            if fact.missing_condition_label
            else "待确认强制性"
            if fact.kind == "default_unconfirmed"
            else None
        )
        if issue in issues:
            issues.remove(issue)
    for index, issue in enumerate(issues, len(raw)):
        yield _warning(index, issue)
    if not facts:
        yield from rows
        return
    assets = projection.assets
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
    try:
        checked = verify_delivered_facts(
            target,
            [assets[ref] for ref in owners if ref in assets],
            facts,
            topic_bindings=projection.topic_bindings,
        )
        failures = {item["fact_id"]: item["reason"] for item in checked["missing"]}
    except _INVALID:
        failures = {f.fact_id: "筛选事实记录损坏" for f in facts}
    for fact in rows:
        if isinstance(fact, SynthesisFilterFactView):
            yield fact
            continue
        text = public_filter_text(fact)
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
        if fact.executable and target and target.kind == "metric" and not structured:
            issues.append("未编入必选过滤")
        if fact.fact_id in failures:
            paragraph = None
            if not issues:
                reason = failures[fact.fact_id]
                issues.append(
                    "筛选事实记录损坏"
                    if reason == "筛选事实记录损坏"
                    else "筛选段落或来源绑定不一致"
                )
        if not target:
            issues.append("未找到引用方")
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
            issues=list(dict.fromkeys(issues)),
            source_lines=sorted({span.start_line for span in fact.spans}),
            source_spans=[
                SynthesisFilterSourceSpan(**span.model_dump())
                for span in fact.spans
                if span.start_line <= span.end_line
                and all(
                    _identifier(v) and _safe(v, restricted) for v in (span.doc_id, span.version_id)
                )
            ],
        )
    expected_required = (
        set()
        if not target or target.kind != "metric"
        else set(
            _canonical_filter_list(
                [
                    f.logical_predicate or f.predicate
                    for f in facts
                    if f.executable and (f.logical_predicate or f.predicate)
                ]
            )
        )
    )
    extra_required = sorted(required - expected_required)
    if "required_filters" in failures and extra_required:
        yield SynthesisFilterFactView(
            fact_id="required_filters",
            kind="required",
            purpose_label="必选过滤",
            public_text="存在未经核实的必选过滤条件",
            structured_target="required_filters",
            topic_paragraph=None,
            predicate=_safe("; ".join(extra_required), restricted),
            issues=["存在未核实的必选过滤"],
            source_lines=[],
            source_spans=[],
        )


def enrich_rule_link(
    link,
    projection,
    *,
    restricted,
    mentions=(),
    blocker_code=None,
    blocker_details=None,
    source=None,
):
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
        topic_details=_topic_details(link, projection, restricted, source) if visible else None,
        filter_facts=list(
            _filter_views(link, projection, restricted, blocker_code, blocker_details)
        )
        if visible
        else [],
    )
