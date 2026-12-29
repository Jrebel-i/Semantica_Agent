"""Review-only B/C alignment against verified project snapshots."""

from datetime import datetime
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import JSON, DateTime, Index, String, Text, false, select
from sqlalchemy.orm import Mapped, mapped_column

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, reply
from semantica_agent.db.base import Base
from semantica_agent.db.engine import create_session_factory, database_session
from semantica_agent.modules.builds.document_policy import DEFAULT, pending
from semantica_agent.modules.builds.models import CurrentRelease
from semantica_agent.modules.builds.policy import baseline
from semantica_agent.modules.builds.sources import compile_sources
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.semantics.ledger import validate_ledger_draft
from semantica_agent.modules.semantics.usecases import _require_zone_c_project, lock_revision_actor
from semantica_agent.modules.warehouse.models import DtbPullConfig, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.publication import latest_success, manifest_for
from semantica_agent.modules.warehouse.snapshot_store import digest as manifest_digest

from .alignment_candidates import candidates
from .feedback import digest
from .feedback_router import authorized
from .models import DistillationProposal, DistillationRevision
from .usecases import (
    _maybe_auto_approve_in_session,
    _register_draft,
    _resolve_frozen_project_context,
)


class AlignmentScan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_b_version: str | None = Field(default=None, min_length=1, max_length=64)
    limit: int = Field(default=60, ge=1, le=100, strict=True)


class AlignmentItem(BaseModel):
    target: str
    direction: Literal["term_to_b", "b_to_c"]
    evidence: list[str]
    proposal_id: str | None
    previous_proposal_id: str | None
    reason: str
    reason_codes: list[str] = Field(default_factory=list)


class AlignmentReport(BaseModel):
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


def _check_inputs(db, project, inputs):
    pid = project.project_id
    cfg = db.get(DtbPullConfig, pid)
    batch = latest_success(db, pid)
    context = _resolve_frozen_project_context(db, project)
    if (
        not cfg
        or not batch
        or project.project_type != "warehouse"
        or cfg.baseline_pending
        or cfg.scope_hash != cfg.approved_scope_hash
        or cfg.scope_hash != batch.scope_hash
        or batch.snapshot_status != "imported"
        or inputs["document_mode"] != _document_mode(db, pid)
        or inputs["scope_hash"] != cfg.scope_hash
        or inputs["manifest_sha256"] != batch.manifest_sha256
        or inputs["b_version"] != batch.batch_id
        or inputs["a_version"] != context["a_snapshot_ref"]
        or inputs["c_commit"] != context["base_c_commit"]
    ):
        raise stale()
    return batch


def check_alignment(session, project, proposal_id, actor):
    """The original scan, not reviewer-editable evidence, identifies the admitted inputs."""
    pid = project.project_id
    row = session.scalar(
        select(Target).where(
            Target.project_id == pid, Target.proposal_id == proposal_id,
            Target.reconcile_side == "c_head",
        )
    )
    if row:
        require_permission(actor, "knowledge:assets", project_id=pid)
        inputs = row.inputs
        scan = session.get(Scan, (pid, "c_head"))
        if scan and row.fingerprint in scan.receipt.get("unchanged", []):
            # The target is unchanged. Only a newly saved revision on the verified
            # baseline can use the newer scan, never a previously approved revision.
            inputs = scan.inputs
            revision = session.scalar(
                select(DistillationRevision)
                .join(
                    DistillationProposal,
                    (DistillationProposal.proposal_id == DistillationRevision.proposal_id)
                    & (DistillationProposal.current_revision == DistillationRevision.revision),
                )
                .where(
                    DistillationRevision.project_id == pid,
                    DistillationRevision.proposal_id == proposal_id,
                )
            )
            if (
                not revision
                or revision.b_snapshot_ref != inputs["b_version"]
                or revision.a_snapshot_ref != inputs["a_version"]
                or revision.base_c_commit != inputs["c_commit"]
            ):
                raise stale()
        batch = _check_inputs(session, project, inputs)
        try:
            if (
                manifest_digest(manifest_for(batch, _tables(session, pid, batch.batch_id)))
                != batch.manifest_sha256
            ):
                raise stale()
        except (ValueError, KeyError, TypeError) as exc:
            raise stale() from exc


def _pending(db, pid, inputs, queue):
    history = db.execute(
        select(Target, DistillationProposal.status)
        .outerjoin(
            DistillationProposal,
            (DistillationProposal.proposal_id == Target.proposal_id)
            & (DistillationProposal.project_id == pid),
        )
        .where(Target.project_id == pid, Target.reconcile_side == "c_head")
        .order_by(Target.updated_at.desc())
    )
    reusable = {}
    unchanged = []
    seen = set()
    prior = {}
    failures = {}
    for row, status in history:
        if row.inputs["scope_hash"] != inputs["scope_hash"]:
            continue
        if row.failed:
            failures[row.fingerprint] = row
        else:
            signature = (row.target, row.basis, row.patch_digest)
            seen.add(signature)
            if status == "pending_review" and row.inputs != inputs:
                reusable[signature] = row.fingerprint
            if row.proposal_id:
                prior.setdefault(row.target, row)
    work = []
    for item in queue:
        patch = item.patch.fingerprint() if item.patch else digest(None)
        signature = (item.target, item.basis, patch)
        if signature in seen:
            if signature in reusable:
                unchanged.append(reusable[signature])
            continue
        key = digest(pid, inputs, item.target, item.basis, patch)
        work.append((item, prior.get(item.target), failures.get(key), key, patch))
    return unchanged, sorted(
        work, key=lambda entry: (bool(entry[2]), entry[0].priority, entry[0].target)
    )


def _record(db, actor, request_id, project, view, inputs, work, report, settings):
    candidate, prior, retry, key, patch = work
    item = AlignmentItem(
        target=candidate.target,
        direction=candidate.direction,
        evidence=candidate.evidence,
        proposal_id=None,
        previous_proposal_id=prior.proposal_id if prior else None,
        reason=candidate.reason,
        reason_codes=list(candidate.reason_codes),
    )
    if prior:
        old = set(prior.item["evidence"])
        added = sorted(set(item.evidence) - old)
        removed = sorted(old - set(item.evidence))
        item.reason += f" 上次依据 {prior.basis[:12]}，本次 {candidate.basis[:12]}。"
        if removed:
            item.reason += " 原依据：" + "；".join(removed)[:500]
        if added:
            item.reason += " 新依据：" + "；".join(added)[:500]
    failed = False
    if candidate.patch:
        try:
            with db.begin_nested():
                payload = candidate.draft(view)
                payload.summary = item.reason
                file = payload.files[0]
                validate_ledger_draft(
                    db,
                    project,
                    view["b_version"],
                    file.file_path,
                    file.structured_doc,
                    actor_user_id=actor.user.user_id,
                    grain_permission="distill:manage",
                )
                detail = _register_draft(db, project, actor, payload, request_id, _utc_now())
                item.proposal_id = detail.proposal_id
        except AppError as exc:
            if exc.status_code not in (409, 422):
                raise
            failed = True
            report.failed += 1
            item.reason = "当前补丁未通过审校校验，请核对来源后重试。"
    row = retry or Target(
        fingerprint=key,
        project_id=project.project_id,
        target=item.target,
        basis=candidate.basis,
        inputs=inputs,
        patch_digest=patch,
    )
    row.item = item.model_dump()
    row.proposal_id = item.proposal_id
    row.failed = failed
    row.updated_at = _utc_now()
    db.add(row)
    db.flush()
    if item.proposal_id and not failed:
        _maybe_auto_approve_in_session(
            db,
            project=project,
            actor=actor,
            proposal_id=item.proposal_id,
            request_id=request_id,
            settings=settings,
            ts=_utc_now(),
        )
    report.items.append(item)
    report.processed += 1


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
    state = request.app.state
    actor = authorized(request, project_id)
    factory = create_session_factory(state.engine)
    # Verify Git, document versions and delivered B1/B2/B3 before taking the project lock.
    with factory() as db:
        project, _ = _warehouse(db, project_id, actor, False)
        try:
            view = compile_sources(
                db,
                state.settings,
                project,
                allow_stale=True,
                actor_user_id=actor.user.user_id,
                grain_permission="distill:manage",
            )
            inputs = {
                key: view[key]
                for key in ("a_version", "b_version", "c_commit", "scope_hash", "manifest_sha256")
            }
            if payload.expected_b_version and payload.expected_b_version != inputs["b_version"]:
                raise stale()
            inputs["document_mode"] = _document_mode(db, project_id)
            if inputs["document_mode"] not in ("bootstrap", "continuous"):
                view["mentions"] = []
            tables = {
                t.table_fqn: t
                for t in _tables(db, project_id, view["b_version"])
                if t.query_policy == "queryable"
            }
            last = db.get(Scan, (project_id, "c_head"))
            complete = (
                last
                and last.inputs == inputs
                and not last.receipt["remaining"]
                and not last.receipt["failed"]
            )
            queue = [] if complete else list(candidates(db, view, tables))
        except (KeyError, ValueError, TypeError, OSError) as exc:
            raise stale() from exc
    with factory.begin() as db:
        project, actor = _warehouse(db, project_id, actor, True)
        _check_inputs(db, project, inputs)
        if complete:
            return reply(request, AlignmentReport(b_version=inputs["b_version"]))
        unchanged, pending = _pending(db, project_id, inputs, queue)
        report = AlignmentReport(
            b_version=inputs["b_version"], remaining=max(0, len(pending) - payload.limit)
        )
        for work in pending[: payload.limit]:
            _record(
                db,
                actor,
                get_request_id(request),
                project,
                view,
                inputs,
                work,
                report,
                state.settings,
            )
        last = db.get(Scan, (project_id, "c_head"))
        if report.processed or not last or last.inputs != inputs:
            db.merge(
                Scan(
                    reconcile_side="c_head",
                    project_id=project_id,
                    inputs=inputs,
                    budget=payload.limit,
                    receipt=dict(report.model_dump(), unchanged=unchanged),
                )
            )
        return reply(request, report)


@router.get("")
def latest(request: Request, project_id: str) -> ApiEnvelope[AlignmentReport]:
    actor = authorized(request, project_id)
    with database_session(request.app.state.engine) as db:
        project, _ = _warehouse(db, project_id, actor, False)
        row = db.get(Scan, (project_id, "c_head"))
        if row:
            try:
                _check_inputs(db, project, row.inputs)
            except AppError as exc:
                if exc.code != "ALIGNMENT_STALE":
                    raise
            else:
                # Older receipts predate the public batch field. Only trust checked inputs.
                report = AlignmentReport.model_validate(row.receipt)
                report.b_version = row.inputs["b_version"]
                return reply(request, report)
        # Never attach a previous scan's items to a newer delivery.
        cfg = db.get(DtbPullConfig, project_id)
        batch = latest_success(db, project_id)
        if (
            cfg
            and batch
            and not cfg.baseline_pending
            and cfg.scope_hash == cfg.approved_scope_hash == batch.scope_hash
            and batch.snapshot_status == "imported"
        ):
            return reply(request, AlignmentReport(b_version=batch.batch_id))
        return reply(request, AlignmentReport())
