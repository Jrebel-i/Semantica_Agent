"""Process independently reviewed revisions; never implicitly approve overlapping edits."""

import hmac
import json
import time
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, StrictInt, model_validator
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id, reply
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.models import AuthAuditLog
from semantica_agent.modules.iam.usecases import _utc_now
from semantica_agent.modules.projects.pg_scope import authorize_evolution_scope
from semantica_agent.modules.semantics import commit_groups as groups

from . import usecases as review
from .approved_evidence import digest
from .evidence_ledger import require_reviewed
from .feedback_router import authorized
from .models import DistillationRevision
from .synthesis_locks import prepare
from .usecases import (
    DecideProposalRequest,
    DistillationProposalDetail,
    PatchDraftRequest,
    decide_distillation_item,
    get_distillation_item,
    patch_distillation_draft,
    reviewed_files,
    verify_review_evidence,
)

router = APIRouter(prefix="/api/v1/distillation/{project_id}", tags=["distillation"])


class Reviewed(DecideProposalRequest):
    proposal_id: str = Field(min_length=1, max_length=40)
    expected_manifest_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    expected_evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    comment: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def approval_digests(self):
        if self.action == "approve" and not (
            self.expected_manifest_sha256 and self.expected_evidence_sha256
        ):
            raise ValueError("批准须提供文件及证据摘要")
        return self


class BatchRequest(BaseModel):
    protocol_version: StrictInt = Field(default=1, ge=1, le=2)
    idempotency_key: str | None = Field(default=None, min_length=1, max_length=128)
    preview_digest: str | None = Field(default=None, max_length=128)
    delivery_mode: (
        Literal["approve_handoff", "approve_commit", "approve_publish", "none"] | None
    ) = None
    items: list[Reviewed] = Field(min_length=1, max_length=50)

    @model_validator(mode="before")
    @classmethod
    def strict_versions(cls, values):
        if (
            isinstance(values, dict)
            and isinstance(values.get("items"), list)
            and (values.get("protocol_version") == 2 or values.get("delivery_mode"))
        ):
            for item in values["items"]:
                if isinstance(item, dict) and type(item.get("expected_revision")) is not int:
                    raise ValueError("修订必须为正整数")
        return values

    @model_validator(mode="after")
    def distinct(self):
        if len({item.proposal_id for item in self.items}) != len(self.items):
            raise ValueError("同一批不能重复裁决同一提案")
        return self


class Outcome(BaseModel):
    proposal_id: str
    ok: bool
    code: str
    message: str


class BatchResult(BaseModel):
    group_id: str | None = None
    commit_job_id: str | None = None
    items: list[Outcome]


class PreviewItem(BaseModel):
    proposal_id: str
    revision: int
    manifest_sha256: str
    evidence_sha256: str


class PreviewBlock(BaseModel):
    proposal_id: str
    revision: int
    manifest_sha256: str | None = None
    evidence_sha256: str | None = None
    code: str


class PreviewConflict(PreviewBlock):
    proposals: list[str]
    paths: list[str]
    refs: list[str]


class PreviewGroup(BaseModel):
    members: list[PreviewItem]


class BatchPreviewResult(BaseModel):
    mergeable_groups: list[PreviewGroup]
    standalone_evidence_only: list[PreviewItem]
    requires_disclosure: list[PreviewItem]
    blocked_items: list[PreviewBlock]
    conflict_items: list[PreviewConflict]
    reject_items: list[PreviewItem]
    preview_digest: str
    expires_at: int


@router.post("/batch-decision", response_model_exclude_unset=True)
def decide_batch(
    request: Request, project_id: str, payload: BatchRequest
) -> ApiEnvelope[BatchResult]:
    if payload.protocol_version == 2:
        return _v2(request, project_id, payload, False)
    if payload.delivery_mode or payload.preview_digest or payload.idempotency_key:
        raise AppError.invalid("PROTOCOL_VERSION_REQUIRED", "请明确使用 v2")
    actor = authorized(request, project_id)
    engine = request.app.state.engine
    results = []
    accepted = set()
    for item in payload.items:
        args = dict(project_id=project_id, proposal_id=item.proposal_id, actor=actor)
        try:
            if accepted and item.action == "approve":
                proposal = get_distillation_item(engine, **args)
                if accepted.intersection(proposal.file_paths):
                    raise AppError.conflict(
                        "BATCH_FILE_CONFLICT", "本批另有获批稿修改同一文件，请重新核对"
                    )
            result = decide_distillation_item(
                engine,
                **args,
                payload=item,
                settings=request.app.state.settings,
                request_id=get_request_id(request),
            )
            if item.action == "approve":
                accepted.update(result.file_paths)
            results.append(
                Outcome(proposal_id=item.proposal_id, ok=True, code="OK", message="已记录裁决")
            )
        except AppError as exc:
            results.append(
                Outcome(proposal_id=item.proposal_id, ok=False, code=exc.code, message=exc.message)
            )
    return reply(request, BatchResult(items=results))


def _token(settings, signature, expiry):
    key = hmac.digest(settings.auth_secret_key.encode(), b"review-preview-v2", "sha256")
    return str(expiry) + "." + hmac.digest(key, f"{signature}:{expiry}".encode(), "sha256").hex()


def _permissions(actor, pid, mode):
    if mode in ("approve_commit", "approve_publish"):
        require_permission(actor, "knowledge:assets", project_id=pid)
    if mode == "approve_publish":
        require_permission(actor, "builds:manage", project_id=pid)


def _classify(db, project, actor, payload, settings, *, cases_by_pid=None, reassigned_pids=()):
    from .evolution import clustering

    buckets = {
        k: []
        for k in (
            "mergeable_groups",
            "standalone_evidence_only",
            "requires_disclosure",
            "blocked_items",
            "conflict_items",
            "reject_items",
        )
    }
    pid = project.project_id
    baseline = groups.zone.load_baseline_file_records(db, pid)
    plans = {}
    footprints = {}
    ids = sorted(i.proposal_id for i in payload.items)
    held = set(
        db.scalars(
            select(groups.Member.proposal_id).where(
                groups.Member.project_id == pid,
                groups.Member.proposal_id.in_(ids),
                groups.Group.project_id == pid,
                groups.Group.group_id == groups.Member.group_id,
                groups.Group.state.in_(("OPEN", "SEALED", "COMMITTING", "NEEDS_RECONCILE")),
            )
        )
    )
    proposals = {
        p.proposal_id: p
        for p in db.scalars(
            select(groups.Proposal)
            .where(groups.Proposal.project_id == pid, groups.Proposal.proposal_id.in_(ids))
            .order_by(groups.Proposal.proposal_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    revisions = {
        (r.proposal_id, r.revision): r
        for r in db.scalars(
            select(DistillationRevision)
            .where(
                DistillationRevision.project_id == pid,
                DistillationRevision.proposal_id.in_(ids),
                DistillationRevision.proposal_id == groups.Proposal.proposal_id,
                groups.Proposal.project_id == pid,
                groups.Proposal.current_revision == DistillationRevision.revision,
            )
            .order_by(DistillationRevision.revision_id)
            .with_for_update(of=DistillationRevision)
            .execution_options(populate_existing=True)
        )
    }
    rows = {}
    standalone = {}
    for item in sorted(payload.items, key=lambda i: i.proposal_id):
        key = item.proposal_id
        row = rows[key] = dict(
            proposal_id=key,
            revision=item.expected_revision,
            manifest_sha256=item.expected_manifest_sha256,
            evidence_sha256=item.expected_evidence_sha256,
        )
        try:
            if key in held:
                raise AppError.conflict("PROPOSAL_HELD_BY_COMMIT_GROUP", "提案已由提交组持有")
            if key in reassigned_pids:
                raise AppError.conflict("CASE_PROPOSAL_CHANGED", "事项已关联其他提案")
            p = proposals.get(key)
            if not p:
                raise AppError.not_found("DISTILL_PROPOSAL_NOT_FOUND", "提案不存在")
            r = revisions.get((key, p.current_revision))
            if not r:
                raise AppError.conflict("REVIEW_CHANGED", "修订不存在")
            row.update(
                revision=r.revision,
                manifest_sha256=r.manifest_sha256,
                evidence_sha256=r.evidence_sha256,
            )
            review._expect_revision(p, item.expected_revision)
            if (
                p.status != "pending_review"
                or (
                    item.expected_manifest_sha256 is not None
                    and r.manifest_sha256 != item.expected_manifest_sha256
                )
                or (
                    item.expected_evidence_sha256 is not None
                    and r.evidence_sha256 != item.expected_evidence_sha256
                )
            ):
                raise AppError.conflict("REVIEW_CHANGED", "审校内容已变更")
            if item.action == "reject":
                if not item.comment.strip():
                    raise AppError.invalid("REJECTION_REASON_REQUIRED", "请填写驳回理由")
                if cases_by_pid is not None:
                    clustering.check_decision(
                        db, p, r, cases_by_pid.get(key, ()), actor.user.user_id, False
                    )
                standalone[key] = (p, r, item, [])
                buckets["reject_items"].append(row)
                continue
            if review.verify_review_evidence(r).get("evidence_only"):
                review.approved_evidence.require_publish_mode(payload.delivery_mode)
            if payload.delivery_mode == "none":
                raise AppError.invalid("DELIVERY_MODE_REQUIRED", "批准须选择交付方式")
            _permissions(actor, pid, payload.delivery_mode)
            if cases_by_pid is not None:
                clustering.check_decision(
                    db, p, r, cases_by_pid.get(key, ()), actor.user.user_id, True
                )
            files, impact = groups.validate(db, project, p, r, actor)
            if (
                any(f["file_path"].endswith(".md") for f in files)
                and item.disclosure != "confirmed"
            ):
                buckets["requires_disclosure"].append(row)
                continue
            if impact.get("evidence_only"):
                standalone[key] = (p, r, item, files)
                buckets["standalone_evidence_only"].append(row)
                continue
            if not impact.get("changed_keys"):
                raise AppError.conflict("NO_CHANGE", "无可提交变更")
            fp = groups.footprint(baseline, files, impact)
            footprints[key] = fp
            plans[key] = (p, r, actor, item, files, fp)
        except AppError as exc:
            buckets["blocked_items"].append(dict(row, code=exc.code))
    # All lower-order rows have been locked before acquiring any synthesis run.
    for key in sorted(plans.keys() | standalone.keys()):
        if key in standalone and standalone[key][2].action == "reject":
            continue
        try:
            require_reviewed(db, proposals[key], actor.user.user_id, settings)
        except AppError as exc:
            plans.pop(key, None)
            footprints.pop(key, None)
            if standalone.pop(key, None):
                buckets["standalone_evidence_only"].remove(rows[key])
            buckets["blocked_items"].append(dict(rows[key], code=exc.code))
    for conflict in groups.conflicts(footprints):
        for key in conflict["proposals"]:
            if plans.pop(key, None):
                buckets["conflict_items"].append(dict(rows[key], **conflict))
    if plans:
        buckets["mergeable_groups"].append(dict(members=[rows[k] for k in plans]))
    for name, items in buckets.items():
        if name != "mergeable_groups":
            items.sort(key=lambda row: row["proposal_id"])
    return buckets, plans, standalone


@router.post("/batch-decision/preview")
def preview_batch(
    request: Request, project_id: str, payload: BatchRequest
) -> ApiEnvelope[BatchPreviewResult]:
    return _v2(request, project_id, payload, True)


def _v2(request, pid, payload, preview):
    actor = authorized(request, pid)
    uid = actor.user.user_id
    mode = payload.delivery_mode
    if not mode or (not preview and (not payload.idempotency_key or not payload.preview_digest)):
        raise AppError.invalid("INVALID_BATCH", "请提供交付方式、预览签名和幂等键")
    state = request.app.state
    version = (
        2
        if preview and "protocol_version" not in payload.model_fields_set
        else payload.protocol_version
    )
    if version != 2:
        raise AppError.invalid("PROTOCOL_VERSION_REQUIRED", "预览仅支持 v2")
    signature = digest(
        [
            pid,
            uid,
            version,
            mode,
            [i.model_dump() for i in sorted(payload.items, key=lambda i: i.proposal_id)],
        ]
    )
    request_id = get_request_id(request)
    from .evolution import clustering

    clustering.sync_before_review(state.engine, pid, actor)
    with create_session_factory(state.engine).begin() as db:
        prepare(db, pid, {i.proposal_id for i in payload.items if i.action == "approve"})
        actor = groups.zone.lock_revision_actor(db, pid, actor, "distill:manage")
        authorize_evolution_scope(db, project_id=pid, actor_user_id=uid, action="write")
        project = groups.zone._require_zone_c_project(db, pid, require_writable=True)
        now = _utc_now()
        receipt_key = digest([pid, uid, payload.idempotency_key]) if not preview else ""
        if not preview:
            _permissions(actor, pid, mode)
            # Check idempotency read-only before ensure_current/cases to prevent replay races.
            prior_group = db.scalar(
                select(groups.Group).filter_by(
                    project_id=pid,
                    requested_by_user_id=uid,
                    idempotency_key=payload.idempotency_key,
                )
            )
            if prior_group:
                if prior_group.request_digest != signature:
                    raise AppError.conflict("IDEMPOTENCY_CONFLICT", "幂等键已用于其他请求")
                return reply(request, _receipt(prior_group, payload))
            prior_recorded = db.scalar(
                select(AuthAuditLog.reason_code).filter_by(
                    action="distillation_batch_decided",
                    project_id=pid,
                    actor_user_id=uid,
                    target_id=receipt_key,
                )
            )
            if prior_recorded:
                if prior_recorded != signature:
                    raise AppError.conflict("IDEMPOTENCY_CONFLICT", "幂等键已用于其他请求")
                return reply(request, _receipt(None, payload))
        clustering.ensure_current(db, pid, actor)
        if preview:
            cases_by_pid, reassigned_pids = clustering.proposals_cases(
                db,
                pid,
                {i.proposal_id for i in payload.items},
                actor,
                lock=False,
                fail_on_reassigned=False,
            )
        else:
            cases_by_pid = clustering.proposals_cases(
                db, pid, {i.proposal_id for i in payload.items}, actor, lock=True
            )
            reassigned_pids = ()
        if not preview:
            existing = db.scalar(
                select(groups.Group)
                .filter_by(
                    project_id=pid,
                    requested_by_user_id=uid,
                    idempotency_key=payload.idempotency_key,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
            if existing:
                if existing.request_digest != signature:
                    raise AppError.conflict("IDEMPOTENCY_CONFLICT", "幂等键已用于其他请求")
                return reply(request, _receipt(existing, payload))
            recorded = db.scalar(
                select(AuthAuditLog.reason_code).filter_by(
                    action="distillation_batch_decided",
                    project_id=pid,
                    actor_user_id=uid,
                    target_id=receipt_key,
                )
            )
            if recorded:
                if recorded != signature:
                    raise AppError.conflict("IDEMPOTENCY_CONFLICT", "幂等键已用于其他请求")
                return reply(request, _receipt(None, payload))
            expiry, _, _ = payload.preview_digest.partition(".")
            if not expiry.isascii() or not expiry.isdigit() or int(expiry) <= time.time():
                raise AppError.conflict("INVALID_PREVIEW", "预览已失效，请重新预览")
        # The project lock serializes the read-only routing decision. Insert the
        # group before locking proposals. Any drift rolls back the entire tree.
        g = None
        if not preview and mode in ("approve_commit", "approve_publish"):
            approved_ids = [i.proposal_id for i in payload.items if i.action == "approve"]
            candidates = db.scalars(
                select(DistillationRevision).where(
                    DistillationRevision.project_id == pid,
                    DistillationRevision.proposal_id.in_(approved_ids),
                    groups.Proposal.project_id == pid,
                    groups.Proposal.proposal_id == DistillationRevision.proposal_id,
                    groups.Proposal.current_revision == DistillationRevision.revision,
                )
            )
            if any(not json.loads(r.impact_summary_json).get("evidence_only") for r in candidates):
                g = groups.Group(
                    group_id=uuid4().hex,
                    project_id=pid,
                    requested_by_user_id=uid,
                    state="OPEN",
                    idempotency_key=payload.idempotency_key,
                    request_digest=signature,
                    delivery_mode=mode,
                    base_c_commit=project.git_head or "empty_tree",
                    created_at=now,
                    updated_at=now,
                )
                db.add(g)
                db.flush()
        buckets, plans, standalone = _classify(
            db,
            project,
            actor,
            payload,
            state.settings,
            cases_by_pid=cases_by_pid,
            reassigned_pids=reassigned_pids,
        )
        snapshot = digest([signature, buckets])
        if preview:
            expiry = int(time.time()) + 300
            return reply(
                request,
                dict(
                    **buckets,
                    preview_digest=_token(state.settings, snapshot, expiry),
                    expires_at=expiry,
                ),
            )
        if int(expiry) <= time.time() or not hmac.compare_digest(
            payload.preview_digest.encode(), _token(state.settings, snapshot, expiry).encode()
        ):
            raise AppError.conflict("INVALID_PREVIEW", "预览结果已变化，请重新预览")
        for name in ("conflict_items", "blocked_items", "requires_disclosure"):
            if rows := buckets[name]:
                code = rows[0].get("code", "TOPIC_DISCLOSURE_REQUIRED")
                raise AppError(
                    status_code=403 if "PERMISSION" in code else 409,
                    code=code,
                    message="请处理预览中的阻断项",
                    data={name: rows},
                )
        if bool(g) != bool(plans and mode in ("approve_commit", "approve_publish")):
            raise AppError.conflict("INVALID_PREVIEW", "分组已变化，请重新预览")
        held = [
            groups.hold(db, g, *args, request_id, cases=cases_by_pid.get(args[0].proposal_id, ()))
            for args in plans.values()
        ]
        for p, r, item, files in standalone.values():
            groups.hold(
                db,
                None,
                p,
                r,
                actor,
                item,
                files,
                None,
                request_id,
                cases=cases_by_pid.get(p.proposal_id, ()),
            )
        for p, r, item, _ in standalone.values():
            if item.action == "approve":
                review.approved_evidence.enqueue(db, p, r, now, delivery_mode=mode)
        if g:
            groups.seal(db, g, held)
        else:
            # No Git group for independent evidence, handoffs or rejection-only batches.
            groups.zone.record_actor_audit(
                db,
                actor,
                action="distillation_batch_decided",
                outcome="success",
                project_id=pid,
                target_id=receipt_key,
                reason_code=signature,
                request_id=request_id,
                now=now,
            )
        return reply(request, _receipt(g, payload))


def _receipt(g, payload):
    return dict(
        group_id=g.group_id if g else None,
        commit_job_id=g.commit_job_id if g else None,
        items=[
            dict(proposal_id=i.proposal_id, ok=True, code="OK", message="已记录裁决")
            for i in payload.items
        ],
    )


class ReconciledGroup(BaseModel):
    state: Literal["committed", "aborted"] = "committed"
    commit_sha: str | None = None
    build_job_id: str | None = None
    source_revoked: bool = False


@router.post("/commit-groups/{group_id}/reconcile")
def reconcile_group(
    request: Request, project_id: str, group_id: str
) -> ApiEnvelope[ReconciledGroup]:
    actor = authorized(request, project_id)
    state = request.app.state
    result = groups.reconcile_group(state.engine, state.settings, actor, project_id, group_id)
    return reply(request, ReconciledGroup(**result))


class Reset(BaseModel):
    expected_revision: int = Field(strict=True, ge=1)


@router.post("/items/{proposal_id}/reset-draft")
def reset_draft(
    request: Request, project_id: str, proposal_id: str, payload: Reset
) -> ApiEnvelope[DistillationProposalDetail]:
    state = request.app.state
    result = patch_distillation_draft(
        state.engine,
        project_id=project_id,
        proposal_id=proposal_id,
        actor=authorized(request, project_id),
        request_id=get_request_id(request),
        reset=True,
        zone_c_git_root=state.settings.resolved_zone_c_git_root,
        payload=PatchDraftRequest(expected_revision=payload.expected_revision),
    )
    return reply(request, result)


def initial_draft(db, proposal, current):
    rev = db.scalar(
        select(DistillationRevision).where(
            DistillationRevision.project_id == proposal.project_id,
            DistillationRevision.proposal_id == proposal.proposal_id,
            DistillationRevision.revision == 1,
        )
    )
    if not rev:
        raise AppError.conflict("INITIAL_REVISION_MISSING", "无法核验初稿")
    files, _ = reviewed_files(rev)
    verify_review_evidence(rev)
    evidence_items = json.loads(rev.evidence_items_json)
    merged = json.loads(current.impact_summary_json).get("merged_sources", [])
    manual_ids = review._manual_source_ids(merged)
    # The immutable source anchor is created at merge time, after the initial draft.
    if manual_ids:
        evidence_items.extend(
            item
            for item in json.loads(current.evidence_items_json)
            if item["source_type"] == "manual" and item["evidence_id"] in manual_ids
        )
    return PatchDraftRequest(
        expected_revision=current.revision,
        summary_note="恢复首版文件与证据",
        files=[
            dict(file_path=f["file_path"], operation=f["operation"], yaml_content=f["yaml_content"])
            for f in files
        ],
        evidence_refs=json.loads(rev.evidence_refs_json),
        evidence_items=evidence_items,
        pending_items=[
            item for item in json.loads(rev.pending_items_json) if "depends_on_metrics" not in item
        ],
        conflicts=json.loads(rev.conflicts_json),
        clarifications=json.loads(rev.clarifications_json),
        field_pairs=json.loads(rev.field_pairs_json),
        decision_rationale=rev.decision_rationale,
    )


def preserve_requirements(current, pending, conflicts):
    """A draft cannot discard verification work or change what a decision refers to."""

    def conflict():
        raise AppError.conflict(
            "REVIEW_REQUIREMENT_CHANGED", "请保留必要核验项和冲突双方的原始依据，逐项填写裁决理由"
        )

    requirements = {p["item_id"]: p for p in pending}
    anchors = {c["conflict_id"]: c for c in conflicts}
    if len(requirements) != len(pending) or len(anchors) != len(conflicts):
        conflict()
    for item in json.loads(current.pending_items_json):
        if item.get("status") == "QUARANTINED":
            revised = requirements.get(item["item_id"])
            if revised != item:
                conflict()
            continue
        if item.get("required", True) and item.get("status") != "RESOLVED":
            revised = requirements.get(item["item_id"])
            if (
                not revised
                or not revised.get("required", True)
                or any(revised.get(k) != item.get(k) for k in ("target_ref", "description"))
            ):
                conflict()
            if (
                revised.get("status") == "RESOLVED"
                and not revised.get("resolution_note", "").strip()
            ):
                conflict()
    for item in json.loads(current.conflicts_json):
        if item.get("status") != "resolved" or not item.get("resolution_rationale", "").strip():
            revised = anchors.get(item["conflict_id"])
            if not revised or any(
                revised.get(k) != item.get(k)
                for k in ("target_ref", "side_a", "side_b", "scope", "effective_window")
            ):
                conflict()
