"""Project build controls."""

from typing import Annotated

from fastapi import APIRouter, Query, Request

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.request_context import (
    get_request_id,
    reply,
)
from semantica_agent.db.engine import database_session
from semantica_agent.modules.builds.schemas import (
    BuildInput,
    BuildItem,
    BuildPage,
    RollbackInput,
    RollbackPreview,
)
from semantica_agent.modules.builds.usecases import list_builds, submit_build
from semantica_agent.modules.iam.dependencies import require_actor

from .document_policy import PolicyChange, PolicyPreview, authorize
from .document_policy import preview as policy_preview
from .usecases import project_for

router = APIRouter(prefix="/api/v1/builds/{project_id}", tags=["builds"])


@router.get("/jobs")
def history(
    request: Request,
    project_id: str,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    job_id: Annotated[str | None, Query(max_length=64)] = None,
    risk: Annotated[str | None, Query(pattern="^L[123]$")] = None,
    cursor: Annotated[int, Query(ge=0)] = 0,
    cause_version: Annotated[int, Query(ge=1, le=2)] = 1,
    include_details: bool = True,
) -> ApiEnvelope[BuildPage]:

    return reply(
        request,
        list_builds(
            request.app.state.engine,
            project_id,
            require_actor(request),
            page,
            page_size,
            settings=request.app.state.settings,
            job_id=job_id,
            risk=risk,
            cursor=cursor,
            cause_version=cause_version,
            include_details=include_details,
        ),
    )


@router.post("/coldstart")
def coldstart(request: Request, project_id: str) -> ApiEnvelope[BuildItem]:
    state = request.app.state
    return reply(
        request,
        submit_build(
            state.engine,
            state.settings,
            project_id,
            require_actor(request),
            BuildInput(mode="full", trigger_reason="R0 · B1 冷启动"),
            get_request_id(request),
            coldstart=True,
        ),
    )


@router.post("/jobs")
def submit(request: Request, project_id: str, payload: BuildInput) -> ApiEnvelope[BuildItem]:

    state = request.app.state
    return reply(
        request,
        submit_build(
            state.engine,
            state.settings,
            project_id,
            require_actor(request),
            payload,
            get_request_id(request),
        ),
    )


@router.get("/snapshots/{snapshot_id}/rollback")
def preview(request: Request, project_id: str, snapshot_id: str) -> ApiEnvelope[RollbackPreview]:
    from .rollback import rollback

    return reply(
        request,
        rollback(
            request.app.state.engine,
            request.app.state.settings,
            project_id,
            snapshot_id,
            require_actor(request),
        ),
    )


@router.post("/snapshots/{snapshot_id}/rollback")
def restore(
    request: Request, project_id: str, snapshot_id: str, payload: RollbackInput
) -> ApiEnvelope[RollbackPreview]:
    from .rollback import rollback

    return reply(
        request,
        rollback(
            request.app.state.engine,
            request.app.state.settings,
            project_id,
            snapshot_id,
            require_actor(request),
            expected=payload.expected_release_id,
            request_id=get_request_id(request),
        ),
    )


@router.get("/zone-a-policy")
def zone_a_preview(request: Request, project_id: str) -> ApiEnvelope[PolicyPreview]:
    actor = require_actor(request)
    authorize(actor, project_id)
    with database_session(request.app.state.engine) as session:
        return reply(request, policy_preview(session, project_for(session, project_id, actor)))


@router.post("/zone-a-policy")
def change_policy(
    request: Request, project_id: str, payload: PolicyChange
) -> ApiEnvelope[BuildItem]:
    state = request.app.state
    actor = require_actor(request)
    return reply(
        request,
        submit_build(
            state.engine,
            state.settings,
            project_id,
            actor,
            BuildInput(mode="full", trigger_reason=payload.reason),
            get_request_id(request),
            change=payload,
        ),
    )
