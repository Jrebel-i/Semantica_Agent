"""Process independently reviewed revisions; never implicitly approve overlapping edits."""

import json

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import select

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import get_request_id

from .feedback_router import authorized, reply
from .models import DistillationRevision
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
    expected_manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    expected_evidence_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    comment: str = Field(default="", max_length=2000)


class BatchRequest(BaseModel):
    items: list[Reviewed] = Field(min_length=1, max_length=50)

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
    items: list[Outcome]


@router.post("/batch-decision")
def decide_batch(
    request: Request, project_id: str, payload: BatchRequest
) -> ApiEnvelope[BatchResult]:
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
                    raise AppError(
                        status_code=409,
                        code="BATCH_FILE_CONFLICT",
                        message="本批另有获批稿修改同一文件，请重新核对",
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
        raise AppError(status_code=409, code="INITIAL_REVISION_MISSING", message="无法核验初稿")
    files, _ = reviewed_files(rev)
    verify_review_evidence(rev)
    return PatchDraftRequest(
        expected_revision=current.revision,
        summary_note="恢复首版文件与证据",
        files=[
            dict(file_path=f["file_path"], operation=f["operation"], yaml_content=f["yaml_content"])
            for f in files
        ],
        evidence_refs=json.loads(rev.evidence_refs_json),
        evidence_items=json.loads(rev.evidence_items_json),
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
        raise AppError(
            status_code=409,
            code="REVIEW_REQUIREMENT_CHANGED",
            message="请保留必要核验项和冲突双方的原始依据，逐项填写裁决理由",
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
