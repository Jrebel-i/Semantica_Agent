"""Review-only B/C alignment against verified project snapshots."""

import json
from collections import defaultdict
from dataclasses import asdict
from datetime import datetime
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import AfterValidator, BaseModel, ConfigDict, Field
from sqlalchemy import JSON, DateTime, Index, String, Text, false, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.envelope import ApiEnvelope, as_utc
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, reply
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory, database_session
from semantica_agent.modules.builds.document_policy import DEFAULT, pending
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.policy import baseline
from semantica_agent.modules.builds.sources import _documents, _reviewed_links, _tree
from semantica_agent.modules.builds.views import ReleaseView
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.semantics import join_proofs
from semantica_agent.modules.semantics.baselines import current_files
from semantica_agent.modules.semantics.dependencies import index_dependencies
from semantica_agent.modules.semantics.ledger import validate_ledger_draft
from semantica_agent.modules.semantics.mapping_types import build_assets
from semantica_agent.modules.semantics.ossie import _published_tree
from semantica_agent.modules.semantics.physical import check_physical
from semantica_agent.modules.semantics.physical_contracts import build_dataset_contract_projection
from semantica_agent.modules.semantics.usecases import _require_zone_c_project, lock_revision_actor
from semantica_agent.modules.semantics.validator import StrictYamlError, load_strict_yaml
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.grain import load_grain_declarations, resolve_grain_proof
from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.publication import manifest_for
from semantica_agent.modules.warehouse.snapshot_store import digest as manifest_digest
from semantica_agent.modules.warehouse.snapshot_store import verify
from semantica_agent.modules.warehouse.usecases import _scope

from .alignment_candidates import candidates
from .approved_evidence import approvals
from .feedback import digest
from .feedback_router import authorized, missing
from .models import DistillationDecision, DistillationProposal, DistillationRevision
from .usecases import (
    _register_draft,
    _resolve_frozen_project_context,
    verify_review_evidence,
)

Side = Literal["c_head", "c_live"]
TargetState = Literal["open", "in_review", "pending_publish", "ignored", "resolved"]
RULES = "bc-v2"


class AlignmentScan(BaseModel):
    reconcile_side: Side = "c_head"
    model_config = ConfigDict(extra="forbid")
    expected_b_version: str | None = Field(default=None, min_length=1, max_length=64)
    limit: int = Field(default=60, ge=1, le=100, strict=True)


class AlignmentItem(BaseModel):
    alignment_id: str | None = None
    target_ref: str
    diff_fingerprint: str
    diff_kind: str
    severity: str
    state: TargetState
    reconcile_side: Side
    scope_epoch: int
    occurrence_count: int
    expected: dict
    observed: dict
    generation: int
    coverage_complete: bool = False
    target: str
    direction: Literal["term_to_b", "b_to_c"]
    evidence: list[str]
    proposal_id: str | None
    previous_proposal_id: str | None
    reason: str
    reason_codes: list[str] = Field(default_factory=list)


class AlignmentReport(BaseModel):
    reconcile_side: Side = "c_head"
    generation: int = 0
    coverage_complete: bool = False
    failed_count: int = 0
    b_version: str | None = None
    processed: int = 0
    remaining: int = 0
    failed: int = 0
    items: list[AlignmentItem] = Field(default_factory=list)


router = APIRouter(prefix="/api/v1/distillation/{project_id}/alignment", tags=["distillation"])


class Target(Base):
    __tablename__ = "alignment_targets"
    __table_args__ = (
        Index("ix_alignment_targets", "project_id", "basis"),
        Index(
            "uq_alignment_target_diff",
            "project_id",
            "reconcile_side",
            "scope_epoch",
            "target_ref",
            "diff_fingerprint",
            unique=True,
        ),
    )
    reconcile_side: Mapped[str] = mapped_column(String(16), server_default="c_head")
    target_ref: Mapped[str | None] = mapped_column(Text)
    diff_fingerprint: Mapped[str | None] = mapped_column(String(64))
    scope_epoch: Mapped[int] = mapped_column(server_default="1")
    diff_kind: Mapped[str | None] = mapped_column(String(48))
    severity: Mapped[str | None] = mapped_column(String(16))
    state: Mapped[str] = mapped_column(String(24), server_default="open")
    expected_json: Mapped[dict | None] = mapped_column(JSON)
    observed_json: Mapped[dict | None] = mapped_column(JSON)
    first_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_seen_generation: Mapped[int] = mapped_column(server_default="0")
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    resolution_reason: Mapped[str | None] = mapped_column(String(64))
    occurrence_count: Mapped[int] = mapped_column(server_default="1")
    row_version: Mapped[int] = mapped_column(server_default="1")
    fingerprint: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    target: Mapped[str] = mapped_column(Text)
    basis: Mapped[str] = mapped_column(String(64))
    inputs: Mapped[dict] = mapped_column(JSON)
    patch_digest: Mapped[str] = mapped_column(String(64))
    proposal_id: Mapped[str | None] = mapped_column(String(40), unique=True)
    item: Mapped[dict] = mapped_column(JSON)
    failed: Mapped[bool]
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Scan(Base):
    __tablename__ = "alignment_scans"
    generation: Mapped[int] = mapped_column(server_default="0")
    b_version: Mapped[str | None] = mapped_column(String(64))
    b_manifest_sha256: Mapped[str | None] = mapped_column(String(64))
    c_commit: Mapped[str | None] = mapped_column(String(64))
    c_evidence_sha256: Mapped[str | None] = mapped_column(String(64))
    scope_epoch: Mapped[int] = mapped_column(server_default="1")
    rules_version: Mapped[str | None] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(24), server_default="completed")
    coverage_complete: Mapped[bool] = mapped_column(server_default=false())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    reconcile_side: Mapped[str] = mapped_column(
        String(16), primary_key=True, server_default="c_head"
    )
    inputs: Mapped[dict] = mapped_column(JSON)
    budget: Mapped[int]
    receipt: Mapped[dict] = mapped_column(JSON)


class AlignmentIgnore(Base):
    __tablename__ = "alignment_ignores"
    __table_args__ = (
        Index(
            "uq_alignment_ignore_diff",
            "project_id",
            "reconcile_side",
            "scope_epoch",
            "target_ref",
            "diff_fingerprint",
            unique=True,
        ),
    )
    reconcile_side: Mapped[str] = mapped_column(String(16), server_default="c_head")
    ignore_id: Mapped[str] = mapped_column(String(40), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64))
    scope_epoch: Mapped[int] = mapped_column(server_default="1")
    target_ref: Mapped[str] = mapped_column(Text)
    diff_fingerprint: Mapped[str] = mapped_column(String(64))
    ignored_by: Mapped[str] = mapped_column(String(64))
    ignored_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    reason: Mapped[str] = mapped_column(Text, server_default="")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    revoked_by: Mapped[str | None] = mapped_column(String(64))


def stale():
    return AppError.conflict("ALIGNMENT_STALE", "请核对授权范围及 A/B/C 基准后重新对齐")


def _tables(db, pid, batch):
    return list(
        db.scalars(
            select(ZoneBTableSnapshot).where(
                ZoneBTableSnapshot.project_id == pid, ZoneBTableSnapshot.batch_id == batch
            )
        )
    )


def _document_mode(db, pid):
    current = db.get(CurrentRelease, pid)
    policy = baseline(db, pid, current.release_id).get("a_policy", DEFAULT) if current else DEFAULT
    if pending(db, pid) == "frozen":
        return "frozen"
    return policy["mode"]


def _delivery(db, pid):
    cfg = db.get(DtbPullConfig, pid)
    batch = latest_delivered_batch(db, pid)
    if (
        not cfg
        or not batch
        or cfg.baseline_pending
        or not batch.manifest_sha256
        or cfg.scope_hash != cfg.approved_scope_hash
        or cfg.scope_hash != batch.scope_hash
    ):
        raise stale()
    return cfg, batch


def _release(db, pid):
    pointer = db.get(CurrentRelease, pid)
    return pointer.release_id if pointer else None


def _check_inputs(db, project, inputs, uid=None):
    pid = project.project_id
    cfg, batch = _delivery(db, pid)
    context = _resolve_frozen_project_context(db, project)
    if (
        project.project_type != "warehouse"
        or inputs.get("rules_version") != RULES
        or inputs["scope_epoch"] != cfg.scope_epoch
        or inputs["scope_hash"] != cfg.scope_hash
        or inputs["manifest_sha256"] != batch.manifest_sha256
        or inputs["b_version"] != batch.batch_id
        or inputs["a_version"] != context["a_snapshot_ref"]
        or inputs["document_mode"] != _document_mode(db, pid)
        or inputs["release_id"] != _release(db, pid)
    ):
        raise stale()
    if inputs["reconcile_side"] == "c_head":
        if inputs["c_commit"] != context["base_c_commit"] or inputs["approval_digest"] != digest(
            approvals(db, pid)
        ):
            raise stale()
    else:
        live = baseline(db, pid, inputs["release_id"])
        if (
            live["c_commit"] != inputs["c_commit"]
            or live["evidence_sha256"] != inputs["evidence_sha256"]
        ):
            raise stale()
    manual = _manual_proofs(db, pid, batch, inputs["manual_tables"], uid)
    failures = _join_failures(db, pid, batch, inputs["joins"])
    if _proof_digest(manual, failures) != inputs["proof_digest"]:
        raise stale()
    return batch


def _manifest(db, pid, delivery, tables):
    batch = db.get(DtbPullBatch, delivery.batch_id)
    manifest = manifest_for(batch, tables)
    if (
        batch.project_id != pid
        or manifest_digest(manifest) != delivery.manifest_sha256
        or json.loads(batch.manifest_json) != manifest
    ):
        raise stale()
    return manifest


def _legacy_tables(db, pid, version):
    batch = db.scalar(select(DtbPullBatch).filter_by(project_id=pid, batch_id=version))
    if not batch or batch.status != "succeeded" or batch.snapshot_status != "imported":
        return {}
    tables = _tables(db, pid, version)
    try:
        _manifest(db, pid, batch, tables)
    except (ValueError, TypeError, KeyError, AttributeError):
        return {}
    except AppError as exc:
        if exc.code != "ALIGNMENT_STALE":
            raise
        return {}
    return {t.table_fqn: t for t in tables if t.query_policy == "queryable"}


def _contracts(db, pid, reviews, assets):
    paths = {p: r for p, r in reviews.items() if p.startswith("semantic_models/")}
    if not paths:
        return {}
    rev = DistillationRevision
    rows = {
        (r.proposal_id, r.revision): r
        for r in db.scalars(
            select(rev).where(
                rev.project_id == pid,
                rev.proposal_id.in_({r["proposal_id"] for r in paths.values()}),
            )
        )
    }
    datasets = defaultdict(list)
    for asset in assets.values():
        if asset.kind == "dataset":
            datasets[asset.file_path].append(asset)
    contracts = {}
    historical = {}
    for path, review in paths.items():
        row = rows[review["proposal_id"], review["revision"]]
        verify_review_evidence(row)
        if (
            review["evidence_sha256"] != row.evidence_sha256
            or review["b_snapshot"] != row.b_snapshot_ref
        ):
            raise stale()
        projections = json.loads(row.impact_summary_json).get("dataset_contracts") or {}
        for ds in datasets[path]:
            if ds.ref in projections:
                contracts[ds.ref] = projections[ds.ref]
                continue
            version = row.b_snapshot_ref
            if version not in historical:
                historical[version] = _legacy_tables(db, pid, version)
            table = historical[version].get(ds.table_ref)
            if table:
                try:
                    # Only the manifest-bound B1 bytes establish the historical baseline.
                    b1 = load_strict_yaml(table.b1_ossie_yaml)
                    contracts[ds.ref] = build_dataset_contract_projection(ds, b1)
                except (StrictYamlError, ValueError, TypeError, KeyError, AttributeError):
                    continue  # Missing projections produce contract_unverified below.
    return contracts


def _manual_proofs(db, pid, batch, schemas, uid):
    declarations = load_grain_declarations(
        db, pid, batch.batch_id, batch.scope_hash, list(schemas), actor_user_id=uid
    )
    return {
        name: resolve_grain_proof(
            db,
            project_id=pid,
            batch_id=batch.batch_id,
            table_fqn=name,
            scope_hash=batch.scope_hash,
            schema_core_hash=schema,
            raw_grain_candidates=[],
            declarations=declarations,
        )
        for name, schema in schemas.items()
    }


def _proof_digest(manual, failures):
    return digest({k: asdict(v) if v else None for k, v in manual.items()}, failures)


def _join_failures(db, pid, batch, joins):
    if not joins:
        return {}
    revoked = set(
        db.scalars(
            select(DistillationDecision.evidence_sha256)
            .filter_by(project_id=pid, action="revoke_join")
            .where(
                DistillationDecision.evidence_sha256.in_(
                    {info["report_sha256"] for info in joins.values() if info["report_sha256"]}
                )
            )
        )
    )
    failures = {}
    for ref, info in joins.items():
        sha = info["report_sha256"]
        if not sha:
            failures[ref] = "缺少关联质量证明"
            continue
        try:
            join_proofs.report_for(
                db, info["scope"], sha, latest_batch=batch, revoked_digests=revoked
            )
        except ValueError as exc:
            failures[ref] = str(exc)
        else:
            if info["review_batch"] != batch.batch_id:
                failures[ref] = "缺少同版 S11 审批"
            elif info["issues"]:
                failures[ref] = "、".join(info["issues"])
    return failures


def _scan_fence(scan):
    if scan:
        return scan.generation, scan.receipt.get("page")
    return None


def discover(db, settings, project, uid, side, expected=None):
    """Read the delivered B manifest and an independently pinned C tree outside the lock."""
    pid = project.project_id
    fence = _scan_fence(db.get(Scan, (pid, side)))
    cfg, batch = _delivery(db, pid)
    scope, valid = _scope(cfg, settings)
    if (
        not valid
        or scope != json.loads(batch.scope_snapshot_json)["catalog_whitelist"]
        or (expected and expected != batch.batch_id)
    ):
        raise stale()
    rows = _tables(db, pid, batch.batch_id)
    verify(settings.resolved_zone_a_snapshot_root / "zone_b", _manifest(db, pid, batch, rows), rows)
    tables = {t.table_fqn: t for t in rows}
    release = _release(db, pid)
    view = dict(
        project_id=pid,
        b_version=batch.batch_id,
        c_commit=project.git_head or "empty_tree",
        documents={},
        chunks=[],
        mentions=[],
        reviews={},
        policy={"project_type": "warehouse"},
    )
    _documents(db, pid, view, {}, include_document_chunks=False)
    mode = _document_mode(db, pid)
    if mode not in ("bootstrap", "continuous"):
        view["mentions"] = []
    if side == "c_live":
        if not release:
            raise AppError.conflict("ALIGNMENT_LIVE_UNAVAILABLE", "项目尚无生效发布")
        live = baseline(db, pid, release)
        docs = _published_tree(
            db.get_bind(), settings, ReleaseView(pid, release, live), project=project
        )
        for key in ("c_commit", "reviews", "asset_reviews", "evidence_sha256"):
            view[key] = live.get(key, {}) if key == "asset_reviews" else live[key]
    else:
        files = current_files(db, pid)
        docs = _tree(db, settings, project, view, files)
    assets = build_assets(docs, include_yaml=False)
    index_dependencies(assets)
    if side == "c_head":
        _reviewed_links(db, pid, view, assets, files, True)
    manual_tables = {}
    proofs = {}
    for name in {a.table_ref for a in assets.values() if a.kind == "dataset"} & tables.keys():
        table = tables[name]
        grain = json.loads(table.grain_candidates_json)
        if not grain:
            manual_tables[name] = table.schema_core_hash
        else:
            proofs[name] = resolve_grain_proof(
                db,
                project_id=pid,
                batch_id=batch.batch_id,
                table_fqn=name,
                scope_hash=batch.scope_hash,
                schema_core_hash=table.schema_core_hash,
                raw_grain_candidates=grain,
            )
    manual = _manual_proofs(db, pid, batch, manual_tables, uid)
    proofs.update(manual)
    # Use the pinned file review on both sides. HEAD's current file may differ from LIVE.
    contracts = _contracts(db, pid, view["reviews"], assets)
    source = db.get(DtbPullBatch, batch.batch_id)

    def bind_scope(item):
        item.join_scope = join_proofs.scope(source, item, assets)

    check_physical(assets, tables, {}, grain_proofs=proofs, verify_join=bind_scope)
    joins = {
        a.ref: dict(
            scope=a.join_scope or join_proofs.scope(source, a, assets),
            report_sha256=a.payload.get("quality_report_sha256"),
            review_batch=view["reviews"][a.file_path]["b_snapshot"],
            issues=list(a.issues),
        )
        for a in assets.values()
        if a.kind == "join"
    }
    failures = _join_failures(db, pid, batch, joins)
    view.update(
        joins=joins,
        join_failures=failures,
        docs=docs,
        assets=assets,
        grain_proofs=proofs,
        contracts=contracts,
        evidence={ref: {"sql_eligible": a.sql_eligible} for ref, a in assets.items()},
    )
    inputs = {key: view[key] for key in ("a_version", "b_version", "c_commit", "evidence_sha256")}
    inputs.update(
        document_mode=mode,
        scope_epoch=cfg.scope_epoch,
        scope_hash=cfg.scope_hash,
        manifest_sha256=batch.manifest_sha256,
        release_id=release,
        reconcile_side=side,
        rules_version=RULES,
        manual_tables=manual_tables,
        joins=joins,
        proof_digest=_proof_digest(manual, failures),
        approval_digest=digest(view.get("evidence_approvals", [])),
    )
    queue = {}
    for c in candidates(db, view, tables):
        fp = c.fingerprint(view.get("asset_reviews", {}).get(c.target, {}))
        queue[c.target, fp] = c
    ordered = sorted(queue.items(), key=lambda entry: (entry[1].priority, entry[0]))
    inputs["queue_digest"] = digest([key for key, _ in ordered])
    return view, inputs, ordered, fence


def check_alignment(session, project, proposal_id, actor):
    pid = project.project_id
    row = session.scalar(
        select(Target).filter_by(project_id=pid, proposal_id=proposal_id, reconcile_side="c_head")
    )
    if not row:
        return
    require_permission(actor, "knowledge:assets", project_id=pid)
    scan = session.get(Scan, (pid, "c_head"))
    if not scan or scan.c_evidence_sha256 != row.inputs.get("evidence_sha256"):
        raise stale()
    if row.state == "resolved" or row.failed:
        raise stale()
    batch = _check_inputs(session, project, row.inputs, actor.user.user_id)
    try:
        _manifest(session, pid, batch, _tables(session, pid, batch.batch_id))
    except (ValueError, KeyError, TypeError) as exc:
        raise stale() from exc


def _active_ignores(pid, epoch):
    return select(AlignmentIgnore).where(
        AlignmentIgnore.project_id == pid,
        AlignmentIgnore.scope_epoch == epoch,
        AlignmentIgnore.revoked_at.is_(None),
        AlignmentIgnore.expires_at.is_(None) | (AlignmentIgnore.expires_at > _utc_now()),
    )


def _pending_deliveries(db, pid, proposals):
    from .evolution.review_work import build_states
    from .evolution.verification import _published, inherited_file_proposals

    approved = [p for p in proposals if p and p.status == "approved"]
    pending = {
        p.proposal_id
        for p in approved
        if p.commit_status in ("queued", "failed", "needs_reconcile", "conflict")
    }
    committed = [p for p in approved if p.commit_status in ("committed", "evidence_only")]
    states = build_states(db, pid, committed)
    attempts = {
        p.proposal_id: p
        for p in committed
        if states.get(p.build_job_id)
        in ("pending_dispatch", "queued", "running", "failed", "needs_reconcile")
    }
    # A retry after publication cannot hide a discrepancy that returned on rollback.
    files = {k: p.committed_revision for k, p in attempts.items() if p.commit_status == "committed"}
    delivered = inherited_file_proposals(db, pid, files)
    evidence = attempts.keys() - files.keys()
    if evidence:
        delivered.update(_published(db, pid, proposal_ids=evidence))
    return pending | (attempts.keys() - delivered)


def _proposal_state(proposal, pending):
    if proposal and proposal.status == "pending_review":
        return "in_review"
    if proposal and proposal.proposal_id in pending:
        return "pending_publish"
    return "open"


def _record(
    db, actor, request_id, project, view, inputs, entry, report, history, prior, ignored, pending
):
    (target, fp), c = entry
    pid, side, epoch = project.project_id, inputs["reconcile_side"], inputs["scope_epoch"]
    now = _utc_now()
    row, proposal = history.get((target, fp), (None, None))
    # A live issue can share a pending HEAD repair without owning a second draft.
    repair = view.get("pending_repairs", {}).get((target, fp))
    previous = prior.get((target, c.diff_kind))
    reason = c.reason
    if row is None:
        row = Target(
            project_id=pid,
            reconcile_side=side,
            scope_epoch=epoch,
            target_ref=target,
            diff_fingerprint=fp,
            fingerprint=digest(pid, side, epoch, target, fp),
            target=target,
            first_seen_at=now,
            occurrence_count=1,
            row_version=1,
        )
        if previous:
            reason += f" 上次依据 {previous.basis[:12]}，本次 {c.basis[:12]}。"
    else:
        row.occurrence_count += 1
        row.row_version += 1
    state = "pending_publish" if repair else _proposal_state(proposal, pending)
    if (target, fp) in ignored:
        state = "ignored"
    elif row.state in ("resolved", "open") and state != "pending_publish":
        # A historical draft is still linked, but cannot close a recurring discrepancy.
        state = "open"
    row.failed = False
    if c.patch and side == "c_head" and state != "ignored" and not row.proposal_id:
        try:
            with db.begin_nested():
                payload = c.draft(view)
                payload.summary = reason
                file = payload.files[0]
                validate_ledger_draft(
                    db,
                    project,
                    inputs["b_version"],
                    file.file_path,
                    file.structured_doc,
                    actor_user_id=actor.user.user_id,
                    grain_permission="distill:manage",
                )
                detail = _register_draft(db, project, actor, payload, request_id, now)
            row.proposal_id = detail.proposal_id
            state = "in_review"
        except AppError as exc:
            if exc.status_code not in (409, 422):
                raise
            row.failed = True
            report.failed += 1
            reason = "当前补丁未通过审校校验，请核对来源后重试。"
    row.inputs = inputs
    row.basis = c.basis
    row.patch_digest = c.patch.fingerprint() if c.patch else digest(None)
    row.diff_kind = c.diff_kind
    row.severity = c.severity
    row.expected_json = c.expected
    row.observed_json = c.observed
    row.last_seen_generation = report.generation
    row.state = state
    row.updated_at = now
    row.resolved_at = row.resolution_reason = None
    item = AlignmentItem(
        alignment_id=row.fingerprint,
        target=target,
        target_ref=target,
        direction=c.direction,
        evidence=c.evidence,
        proposal_id=row.proposal_id or repair,
        previous_proposal_id=row.item.get("previous_proposal_id")
        if row.item
        else previous.proposal_id
        if previous
        else None,
        reason=reason,
        reason_codes=list(c.reason_codes),
        state=state,
        diff_kind=c.diff_kind,
        severity=c.severity,
        diff_fingerprint=fp,
        reconcile_side=side,
        scope_epoch=epoch,
        occurrence_count=row.occurrence_count,
        expected=c.expected,
        observed=c.observed,
        generation=report.generation,
    )
    row.item = item.model_dump()
    db.add(row)
    report.items.append(item)
    report.processed += 1


def reconcile(db, project, actor, request_id, snapshot, limit):
    view, inputs, queue, fence = snapshot
    pid, side, epoch = project.project_id, inputs["reconcile_side"], inputs["scope_epoch"]
    _check_inputs(db, project, inputs, actor.user.user_id)
    last = db.get(Scan, (pid, side))
    if fence != _scan_fence(last):
        raise stale()
    resume = last and last.inputs == inputs and last.receipt.get("remaining")
    recovering = last and last.inputs == inputs and last.status == "failed"
    offset = last.receipt["offset"] if resume else 0
    if resume or recovering:
        generation = last.generation
        page = last.receipt["page"] + 1
    else:
        generation = (last.generation if last else 0) + 1
        page = 1
    now = _utc_now()
    history = {}
    prior = {}
    for row, proposal in db.execute(
        select(Target, DistillationProposal)
        .outerjoin(
            DistillationProposal,
            (Target.proposal_id == DistillationProposal.proposal_id)
            & (DistillationProposal.project_id == pid),
        )
        .where(
            Target.project_id == pid,
            Target.reconcile_side == side,
            Target.scope_epoch == epoch,
            Target.diff_fingerprint.is_not(None),
        )
        .order_by(Target.updated_at.desc())
    ):
        history[row.target_ref, row.diff_fingerprint] = row, proposal
        if row.proposal_id:
            prior.setdefault((row.target_ref, row.diff_kind), row)
    # Retry only failed entries after the entire unchanged queue has been visited.
    # Persist that subset so failures on a retry page cannot cause a retry loop.
    retry_keys = last.receipt.get("retry_keys") if resume else None
    if recovering:
        retry_keys = [
            row.fingerprint
            for row, _ in history.values()
            if row.failed and row.last_seen_generation == generation
        ]
        if not retry_keys or len(retry_keys) != last.receipt["failed_count"]:
            raise stale()
    if retry_keys:
        keys = set(retry_keys)
        queue = [entry for entry in queue if history[entry[0]][0].fingerprint in keys]
        if len(queue) != len(keys):
            raise stale()
    report = AlignmentReport(
        b_version=inputs["b_version"],
        reconcile_side=side,
        generation=generation,
        remaining=max(0, len(queue) - offset - limit),
    )
    ignored = {
        (i.target_ref, i.diff_fingerprint)
        for i in db.scalars(_active_ignores(pid, epoch).filter_by(reconcile_side=side))
    }
    pending = _pending_deliveries(db, pid, (p for _, p in history.values()))
    if side == "c_live":
        repairs = db.execute(
            select(Target, DistillationProposal)
            .join(
                DistillationProposal,
                (Target.proposal_id == DistillationProposal.proposal_id)
                & (DistillationProposal.project_id == pid),
            )
            .where(
                Target.project_id == pid,
                Target.reconcile_side == "c_head",
                Target.scope_epoch == epoch,
                DistillationProposal.status == "approved",
            )
        ).all()
        pending.update(_pending_deliveries(db, pid, (p for _, p in repairs)))
        view["pending_repairs"] = {
            (t.target_ref, t.diff_fingerprint): t.proposal_id
            for t, p in repairs
            if p.proposal_id in pending
        }
    for entry in queue[offset : offset + limit]:
        _record(
            db,
            actor,
            request_id,
            project,
            view,
            inputs,
            entry,
            report,
            history,
            prior,
            ignored,
            pending,
        )
    report.failed_count = report.failed + (last.receipt["failed_count"] if resume else 0)
    report.coverage_complete = not report.remaining and not report.failed_count
    if report.coverage_complete:
        for row, _ in history.values():
            if row.last_seen_generation < generation and row.state in (
                "open",
                "in_review",
                "pending_publish",
                "ignored",
            ):
                _set_state(row, "resolved")
                row.resolution_reason = "reconciled_in_latest_scan"
                row.resolved_at = now
    for item in report.items:
        item.coverage_complete = report.coverage_complete
    db.merge(
        Scan(
            project_id=pid,
            reconcile_side=side,
            scope_epoch=epoch,
            generation=generation,
            b_version=inputs["b_version"],
            b_manifest_sha256=inputs["manifest_sha256"],
            c_commit=inputs["c_commit"],
            c_evidence_sha256=inputs["evidence_sha256"],
            rules_version=RULES,
            inputs=inputs,
            budget=limit,
            started_at=last.started_at if page > 1 else now,
            completed_at=None if report.remaining else _utc_now(),
            coverage_complete=report.coverage_complete,
            status="partial"
            if report.remaining
            else "failed"
            if report.failed_count
            else "completed",
            receipt=dict(
                report.model_dump(),
                offset=offset + report.processed,
                page=page,
                retry_keys=retry_keys if report.remaining else None,
            ),
        )
    )
    db.flush()
    return report


def _warehouse(db, pid, actor, write):
    if write:
        actor = lock_revision_actor(db, pid, actor, "distill:manage")
    require_permission(actor, "knowledge:assets", project_id=pid)
    project = _require_zone_c_project(db, pid, require_writable=write)
    if project.project_type != "warehouse":
        raise AppError.invalid("WAREHOUSE_REQUIRED", "仅数仓项目支持对齐")
    return project, actor


@router.post("/scan")
def scan(request: Request, project_id: str, payload: AlignmentScan) -> ApiEnvelope[AlignmentReport]:
    actor = authorized(request, project_id)
    factory = create_session_factory(request.app.state.engine)
    with factory() as db:
        project, _ = _warehouse(db, project_id, actor, False)
        try:
            snapshot = discover(
                db,
                request.app.state.settings,
                project,
                actor.user.user_id,
                payload.reconcile_side,
                payload.expected_b_version,
            )
        except (KeyError, ValueError, TypeError, OSError) as exc:
            raise stale() from exc
    with factory.begin() as db:
        project, actor = _warehouse(db, project_id, actor, True)
        return reply(
            request, reconcile(db, project, actor, get_request_id(request), snapshot, payload.limit)
        )


@router.get("")
def latest(
    request: Request,
    project_id: str,
    reconcile_side: Side = "c_head",
    state: TargetState | None = None,
) -> ApiEnvelope[AlignmentReport]:
    actor = authorized(request, project_id)
    with database_session(request.app.state.engine) as db:
        project, _ = _warehouse(db, project_id, actor, False)
        report = AlignmentReport(reconcile_side=reconcile_side)
        last = db.get(Scan, (project_id, reconcile_side))
        try:
            cfg, batch = _delivery(db, project_id)
            report.b_version = batch.batch_id
            if not last:
                return reply(request, report)
            _check_inputs(db, project, last.inputs, actor.user.user_id)
        except AppError as exc:
            if exc.code != "ALIGNMENT_STALE":
                raise
            return reply(request, report)
        report = AlignmentReport.model_validate(last.receipt)
        query = (
            select(Target)
            .filter_by(
                project_id=project_id, reconcile_side=reconcile_side, scope_epoch=cfg.scope_epoch
            )
            .where(Target.diff_fingerprint.is_not(None))
        )
        if state:
            query = query.where(Target.state == state)
        else:
            query = query.where(Target.state != "resolved")
        report.items = [
            AlignmentItem.model_validate(
                dict(
                    row.item,
                    alignment_id=row.fingerprint,
                    state=row.state,
                    coverage_complete=last.coverage_complete,
                )
            )
            for row in db.scalars(query.order_by(Target.target_ref, Target.diff_fingerprint))
        ]
        return reply(request, report)


class IgnoreRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reconcile_side: Side = "c_head"
    expected_scope_epoch: int = Field(ge=1)
    target_ref: str = Field(min_length=1)
    diff_fingerprint: str = Field(pattern="^[a-f0-9]{64}$")
    reason: str = Field(min_length=1, max_length=512)


class IgnoreRecord(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    ignore_id: str
    reconcile_side: Side
    scope_epoch: int
    target_ref: str
    diff_fingerprint: str
    reason: str
    ignored_at: Annotated[datetime, AfterValidator(as_utc)]
    ignored_by: str


class IgnoreList(BaseModel):
    items: list[IgnoreRecord]


def _ignore_actor(request, project_id):
    actor = authorized(request, project_id)
    require_permission(actor, "knowledge:assets", project_id=project_id)
    return actor


def _epoch(db, pid, actor, write):
    _warehouse(db, pid, actor, write)
    cfg = db.get(DtbPullConfig, pid)
    if not cfg or cfg.baseline_pending or cfg.scope_hash != cfg.approved_scope_hash:
        raise stale()
    return cfg.scope_epoch


@router.get("/ignores")
def ignores(request: Request, project_id: str) -> ApiEnvelope[IgnoreList]:
    actor = authorized(request, project_id)
    with database_session(request.app.state.engine) as db:
        epoch = _epoch(db, project_id, actor, False)
        rows = db.scalars(
            _active_ignores(project_id, epoch).order_by(AlignmentIgnore.ignored_at.desc())
        )
        return reply(request, IgnoreList(items=[IgnoreRecord.model_validate(r) for r in rows]))


def _set_state(row, state):
    row.state = state
    row.updated_at = _utc_now()
    row.row_version += 1
    row.item = dict(row.item, state=state)


@router.post("/ignores")
def ignore(request: Request, project_id: str, payload: IgnoreRequest) -> ApiEnvelope[IgnoreRecord]:
    actor = _ignore_actor(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        epoch = _epoch(db, project_id, actor, True)
        if payload.expected_scope_epoch != epoch:
            raise AppError.conflict(
                "ALIGNMENT_SCOPE_EPOCH_MISMATCH", "授权范围代次已变更，请刷新对齐列表后重试"
            )
        key = dict(
            project_id=project_id,
            scope_epoch=epoch,
            **payload.model_dump(exclude={"reason", "expected_scope_epoch"}),
        )
        row = db.scalar(select(Target).filter_by(**key))
        if not row or row.state == "resolved":
            raise missing()
        record = db.scalar(select(AlignmentIgnore).filter_by(**key))
        if record and (
            record.revoked_at or (record.expires_at and as_utc(record.expires_at) <= _utc_now())
        ):
            db.delete(record)
            db.flush()
            record = None
        if not record:
            record = AlignmentIgnore(
                **key,
                ignore_id=uuid4().hex,
                ignored_by=actor.user.user_id,
                ignored_at=_utc_now(),
                reason=payload.reason,
            )
            db.add(record)
        if row.state != "ignored":
            _set_state(row, "ignored")
        return reply(request, IgnoreRecord.model_validate(record))


@router.delete("/ignores/{ignore_id}")
def unignore(request: Request, project_id: str, ignore_id: str) -> ApiEnvelope[IgnoreRecord]:
    actor = _ignore_actor(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        epoch = _epoch(db, project_id, actor, True)
        record = db.scalar(_active_ignores(project_id, epoch).filter_by(ignore_id=ignore_id))
        if not record:
            raise missing()
        row = db.scalar(
            select(Target).filter_by(
                project_id=project_id,
                scope_epoch=epoch,
                reconcile_side=record.reconcile_side,
                target_ref=record.target_ref,
                diff_fingerprint=record.diff_fingerprint,
            )
        )
        if row and row.state == "ignored":
            proposal = None
            proposal_id = row.proposal_id or row.item.get("proposal_id")
            if proposal_id:
                proposal = db.scalar(
                    select(DistillationProposal).filter_by(
                        project_id=project_id, proposal_id=proposal_id
                    )
                )
            pending = _pending_deliveries(db, project_id, [proposal])
            _set_state(row, "pending_publish" if proposal_id in pending else "open")
        db.delete(record)
        return reply(request, IgnoreRecord.model_validate(record))
