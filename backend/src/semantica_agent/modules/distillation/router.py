"""FastAPI routes for S11 human review queue, draft revisions, and decisions."""

from typing import Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.distillation.usecases import (
    ConvertLegacyImportRequest,
    CreateProposalRequest,
    DecideProposalRequest,
    DistillationProposalDetail,
    DistillationProposalSummary,
    DistillationRevisionDetail,
    PatchDraftRequest,
    ReopenProposalRequest,
    RevokeJoinRequest,
    convert_legacy_import_to_proposal,
    create_distillation_proposal,
    decide_distillation_item,
    get_distillation_item,
    get_distillation_revision,
    list_distillation_items,
    patch_distillation_draft,
    reopen_distillation_item,
    revoke_join,
)
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session

from .metric_impact import ImpactDecision, decide_impact
from .topic_evidence import TopicComparison

router = APIRouter(tags=["distillation"])


@router.post("/api/v1/distillation/{project_id}/items/{proposal_id}/metric-impact")
def confirm_metric_impact(
    request: Request, project_id: str, proposal_id: str, payload: ImpactDecision
) -> ApiEnvelope[str]:
    key = decide_impact(
        request.app.state.engine,
        project_id,
        proposal_id,
        _require_actor(request),
        payload,
        get_request_id(request),
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=key,
    )


class DistillationItemsListData(BaseModel):
    """Envelope payload for listing review queue items in a project."""

    items: list[DistillationProposalSummary]
    total: int
    page: int
    page_size: int
    total_pages: int


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.get(
    "/api/v1/distillation/{project_id}/items",
    response_model=ApiEnvelope[DistillationItemsListData],
)
def get_distillation_queue_items(
    request: Request,
    project_id: str,
    page: int = Query(1, ge=1, le=1000000),
    page_size: int = Query(20, ge=1, le=100),
    keyword: str = Query("", max_length=200),
    layer: Literal["ontology", "mappings", "semantic", "scenarios"] | None = None,
    source: str | None = None,
    status: str | None = None,
) -> ApiEnvelope[DistillationItemsListData]:
    """List review queue items for a project with optional source/status filters."""
    actor = _require_actor(request)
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
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=DistillationItemsListData(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=(total + page_size - 1) // page_size,
        ),
    )


@router.post(
    "/api/v1/distillation/{project_id}/proposals",
    response_model=ApiEnvelope[DistillationProposalDetail],
)
def post_distillation_proposal(
    request: Request,
    project_id: str,
    payload: CreateProposalRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Create a manual or b_zone_alignment review proposal."""
    actor = _require_actor(request)
    detail = create_distillation_proposal(
        request.app.state.engine,
        project_id=project_id,
        actor=actor,
        payload=payload,
        request_id=get_request_id(request),
    )
    return make_envelope(
        code="OK",
        message="proposal_created",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=detail,
    )


@router.get(
    "/api/v1/distillation/{project_id}/items/{proposal_id}",
    response_model=ApiEnvelope[DistillationProposalDetail],
)
def get_distillation_queue_item_detail(
    request: Request,
    project_id: str,
    proposal_id: str,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Inspect full multi-file diffs, manifest hash, base commits, and review history."""
    actor = _require_actor(request)
    detail = get_distillation_item(
        request.app.state.engine,
        project_id=project_id,
        proposal_id=proposal_id,
        actor=actor,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=detail,
    )


@router.patch(
    "/api/v1/distillation/{project_id}/items/{proposal_id}/draft",
    response_model=ApiEnvelope[DistillationProposalDetail],
)
def patch_distillation_queue_item_draft(
    request: Request,
    project_id: str,
    proposal_id: str,
    payload: PatchDraftRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Edit draft files/clarifications, validate atomically, and bump revision."""
    actor = _require_actor(request)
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
    return make_envelope(
        code="OK",
        message="draft_updated",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=detail,
    )


@router.post(
    "/api/v1/distillation/{project_id}/items/{proposal_id}/decide",
    response_model=ApiEnvelope[DistillationProposalDetail],
)
def post_distillation_queue_item_decide(
    request: Request,
    project_id: str,
    proposal_id: str,
    payload: DecideProposalRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Approve or reject the current revision without performing Zone C Git writes."""
    actor = _require_actor(request)
    detail = decide_distillation_item(
        request.app.state.engine,
        project_id=project_id,
        proposal_id=proposal_id,
        actor=actor,
        payload=payload,
        settings=request.app.state.settings,
        request_id=get_request_id(request),
    )
    return make_envelope(
        code="OK",
        message="decision_recorded",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=detail,
    )


@router.post(
    "/api/v1/distillation/{project_id}/items/{proposal_id}/reopen",
    response_model=ApiEnvelope[DistillationProposalDetail],
)
def post_distillation_queue_item_reopen(
    request: Request,
    project_id: str,
    proposal_id: str,
    payload: ReopenProposalRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Reopen a decided proposal into revision + 1 as pending_review."""
    actor = _require_actor(request)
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
    return make_envelope(
        code="OK",
        message="proposal_reopened",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=detail,
    )


@router.get(
    "/api/v1/distillation/{project_id}/items/{proposal_id}/revisions/{revision}/topic-sources"
)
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

    actor = _require_actor(request)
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
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=rows,
    )


@router.get(
    "/api/v1/distillation/{project_id}/items/{proposal_id}/revisions/{revision}",
    response_model=ApiEnvelope[DistillationRevisionDetail],
)
def get_distillation_queue_item_revision(
    request: Request,
    project_id: str,
    proposal_id: str,
    revision: int,
) -> ApiEnvelope[DistillationRevisionDetail]:
    """Inspect exact immutable files, evidence, and impact frozen at a given revision."""
    actor = _require_actor(request)
    data = get_distillation_revision(
        request.app.state.engine,
        project_id=project_id,
        proposal_id=proposal_id,
        revision=revision,
        actor=actor,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/distillation/{project_id}/proposals/from-legacy-import",
    response_model=ApiEnvelope[DistillationProposalDetail],
)
def post_distillation_convert_legacy_import(
    request: Request,
    project_id: str,
    payload: ConvertLegacyImportRequest,
) -> ApiEnvelope[DistillationProposalDetail]:
    """Convert legacy dual-template YAML into a verified multi-file S11 proposal."""
    actor = _require_actor(request)
    data = convert_legacy_import_to_proposal(
        request.app.state.engine,
        project_id=project_id,
        actor=actor,
        payload=payload,
        request_id=get_request_id(request),
    )
    return make_envelope(
        code="OK",
        message="legacy_converted",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post("/api/v1/distillation/{project_id}/items/{proposal_id}/revoke-join")
def revoke_join_proof(
    request: Request, project_id: str, proposal_id: str, payload: RevokeJoinRequest
) -> ApiEnvelope[bool]:
    revoke_join(
        request.app.state.engine,
        project_id,
        proposal_id,
        _require_actor(request),
        payload,
        get_request_id(request),
    )
    return make_envelope(
        code="OK",
        message="关联证明已撤销",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=True,
    )
