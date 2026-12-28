"""FastAPI routes for S11 human review queue, draft revisions, and decisions."""

from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from semantica_agent.core.envelope import ApiEnvelope, PageModel
from semantica_agent.core.request_context import (
    get_request_id,
    reply,
)
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.usecases import (
    CreateProposalRequest,
    DecideProposalRequest,
    DistillationProposalDetail,
    DistillationProposalSummary,
    DistillationRevisionDetail,
    PatchDraftRequest,
    ReopenProposalRequest,
    RevokeJoinRequest,
    create_distillation_proposal,
    decide_distillation_item,
    get_distillation_item,
    get_distillation_revision,
    list_distillation_items,
    patch_distillation_draft,
    reopen_distillation_item,
    revoke_join,
)
from semantica_agent.modules.iam.dependencies import require_actor
from semantica_agent.modules.semantics.asset_operations import (
    BindConcept,
    EnsureDataset,
    EnsureLogicalField,
    PromotePendingMetric,
)
from semantica_agent.modules.warehouse.publication import lock_project

from .evolution.inbox import router as inbox_router
from .evolution.promotion import PromotionPlanner
from .feedback_router import authorized
from .metric_impact import ImpactDecision, decide_impact
from .topic_evidence import TopicComparison

router = APIRouter(prefix="/api/v1/distillation/{project_id}", tags=["distillation"])
router.include_router(inbox_router)


class PromotionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: PromotePendingMetric
    setup: list[EnsureDataset | EnsureLogicalField | BindConcept] = Field(
        default_factory=list, max_length=100
    )
    meaning: dict
    proof: dict = Field(default_factory=dict, description="仅供旧客户端兼容，服务端独立计算证明")


class PromotionPreview(BaseModel):
    ref: str
    original: dict
    ready: bool
    blockers: list[str]
    equivalence_checks: dict
    semantic_diffs: list[dict]


@router.post("/promotions/plan")
def plan_promotion(
    request: Request, project_id: str, payload: PromotionRequest
) -> ApiEnvelope[PromotionPreview]:
    actor = authorized(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        lock_project(db, project_id)
        planner = PromotionPlanner(db, project_id, actor.user.user_id, request.app.state.settings)
        plan = planner.plan(payload.operation, payload.proof, payload.meaning, payload.setup)
        return reply(request, PromotionPreview.model_validate(plan, from_attributes=True))


@router.post("/promotions")
def register_promotion(
    request: Request, project_id: str, payload: PromotionRequest
) -> ApiEnvelope[DistillationProposalDetail]:
    actor = authorized(request, project_id)
    with create_session_factory(request.app.state.engine).begin() as db:
        planner = PromotionPlanner(db, project_id, actor.user.user_id, request.app.state.settings)
        detail = planner.register(
            payload.operation,
            payload.proof,
            payload.meaning,
            payload.setup,
            request_id=get_request_id(request),
        )
        return reply(request, detail)


@router.post("/items/{proposal_id}/metric-impact")
def confirm_metric_impact(
    request: Request, project_id: str, proposal_id: str, payload: ImpactDecision
) -> ApiEnvelope[str]:
    key = decide_impact(
        request.app.state.engine,
        project_id,
        proposal_id,
        require_actor(request),
        payload,
        get_request_id(request),
    )
    return reply(request, key)


class DistillationItemsListData(PageModel[DistillationProposalSummary]):
    """Envelope payload for listing review queue items in a project."""

    items: list[DistillationProposalSummary]
    total: int
    page: int
    page_size: int
    total_pages: int


@router.get("/items")
def get_distillation_queue_items(
    request: Request,
    project_id: str,
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
    keyword: str = Query("", max_length=200),
    layer: Literal["ontology", "mappings", "semantic", "scenarios", "knowledge"] | None = None,
    source: str | None = None,
    status: str | None = None,
) -> ApiEnvelope[DistillationItemsListData]:
    """List review queue items for a project with optional source/status filters."""
    actor = require_actor(request)
    items, total = list_distillation_items(
        request.app.state.engine,
        project_id=project_id,
        actor=actor,
        source=source,
        page=page,
        page_size=page_size,
        keyword=keyword,
        layer=layer,
        status=status,
    )
    return reply(request, DistillationItemsListData.page_of(items, total, page, page_size))


@router.post("/proposals")
def post_distillation_proposal(
    request: Request,
    project_id: str,
    payload: CreateProposalRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Create a manual or b_zone_alignment review proposal."""
    actor = require_actor(request)
    detail = create_distillation_proposal(
        request.app.state.engine,
        project_id=project_id,
        actor=actor,
        payload=payload,
        client_request_id=request.headers.get("Idempotency-Key"),
        request_id=get_request_id(request),
    )
    return reply(request, detail, "proposal_created")


@router.get("/items/{proposal_id}")
def get_distillation_queue_item_detail(
    request: Request,
    project_id: str,
    proposal_id: str,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Inspect full multi-file diffs, manifest hash, base commits, and review history."""
    actor = require_actor(request)
    detail = get_distillation_item(
        request.app.state.engine,
        project_id=project_id,
        proposal_id=proposal_id,
        actor=actor,
    )
    return reply(request, detail)


@router.patch("/items/{proposal_id}/draft")
def patch_distillation_queue_item_draft(
    request: Request,
    project_id: str,
    proposal_id: str,
    payload: PatchDraftRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Edit draft files/clarifications, validate atomically, and bump revision."""
    actor = require_actor(request)
    detail = patch_distillation_draft(
        request.app.state.engine,
        settings=request.app.state.settings,
        zone_c_git_root=request.app.state.settings.resolved_zone_c_git_root,
        project_id=project_id,
        proposal_id=proposal_id,
        actor=actor,
        payload=payload,
        request_id=get_request_id(request),
    )
    return reply(request, detail, "draft_updated")


@router.post("/items/{proposal_id}/decide")
def post_distillation_queue_item_decide(
    request: Request,
    project_id: str,
    proposal_id: str,
    payload: DecideProposalRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Approve or reject the current revision without performing Zone C Git writes."""
    actor = require_actor(request)
    detail = decide_distillation_item(
        request.app.state.engine,
        project_id=project_id,
        proposal_id=proposal_id,
        actor=actor,
        payload=payload,
        settings=request.app.state.settings,
        request_id=get_request_id(request),
    )
    return reply(request, detail, "decision_recorded")


@router.post("/items/{proposal_id}/reopen")
def post_distillation_queue_item_reopen(
    request: Request,
    project_id: str,
    proposal_id: str,
    payload: ReopenProposalRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Reopen a decided proposal into revision + 1 as pending_review."""
    actor = require_actor(request)
    detail = reopen_distillation_item(
        request.app.state.engine,
        settings=request.app.state.settings,
        zone_c_git_root=request.app.state.settings.resolved_zone_c_git_root,
        project_id=project_id,
        proposal_id=proposal_id,
        actor=actor,
        payload=payload,
        request_id=get_request_id(request),
    )
    return reply(request, detail, "proposal_reopened")


@router.get("/items/{proposal_id}/revisions/{revision}/topic-sources")
def topic_sources(
    request: Request, project_id: str, proposal_id: str, revision: int
) -> ApiEnvelope[list[TopicComparison]]:
    from sqlalchemy import select

    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.iam.authz import require_permission
    from semantica_agent.modules.semantics.usecases import lock_revision_actor

    from .models import DistillationRevision
    from .topic_evidence import invalid, verify_topics
    from .usecases import _require_project, reviewed_files, verify_review_evidence

    actor = require_actor(request)
    with create_session_factory(request.app.state.engine).begin() as db:
        actor = lock_revision_actor(db, project_id, actor, "distill:manage")
        require_permission(actor, "knowledge:assets", project_id=project_id)
        _require_project(db, project_id)
        rev = db.scalar(
            select(DistillationRevision).where(
                DistillationRevision.project_id == project_id,
                DistillationRevision.proposal_id == proposal_id,
                DistillationRevision.revision == revision,
            )
        )
        if rev is None:
            raise invalid()
        rows = verify_topics(
            db,
            rev,
            reviewed_files(rev)[0],
            verify_review_evidence(rev),
            comparison=True,
            fresh=True,
        )
    return reply(request, rows)


@router.get("/items/{proposal_id}/revisions/{revision}")
def get_distillation_queue_item_revision(
    request: Request,
    project_id: str,
    proposal_id: str,
    revision: int,
) -> ApiEnvelope[DistillationRevisionDetail]:
    """Inspect exact immutable files, evidence, and impact frozen at a given revision."""
    actor = require_actor(request)
    data = get_distillation_revision(
        request.app.state.engine,
        project_id=project_id,
        proposal_id=proposal_id,
        revision=revision,
        actor=actor,
    )
    return reply(request, data)


@router.post("/items/{proposal_id}/revoke-join")
def revoke_join_proof(
    request: Request, project_id: str, proposal_id: str, payload: RevokeJoinRequest
) -> ApiEnvelope[bool]:
    revoke_join(
        request.app.state.engine,
        project_id,
        proposal_id,
        require_actor(request),
        payload,
        get_request_id(request),
    )
    return reply(request, True, "关联证明已撤销")
