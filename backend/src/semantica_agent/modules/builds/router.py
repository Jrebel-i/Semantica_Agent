"""Project build controls."""

from typing import Annotated

from fastapi import APIRouter, Query, Request

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import extract_bearer_token, get_request_id, get_trace_id
from semantica_agent.modules.builds.schemas import (
    BuildInput,
    BuildItem,
    BuildPage,
    RollbackInput,
    RollbackPreview,
)
from semantica_agent.modules.builds.usecases import list_builds, submit_build
from semantica_agent.modules.iam.usecases import resolve_authenticated_session

router = APIRouter(prefix="/api/v1/builds/{project_id}", tags=["builds"])


def _actor(request: Request):
    state = request.app.state
    return resolve_authenticated_session(
        state.engine, state.settings, extract_bearer_token(request)
    )


def _reply(request: Request, data):
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/jobs")
def history(
    request: Request,
    project_id: str,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    job_id: Annotated[str | None, Query(max_length=64)] = None,
    risk: Annotated[str | None, Query(pattern="^L[123]$")] = None,
    cursor: Annotated[int, Query(ge=0)] = 0,
) -> ApiEnvelope[BuildPage]:

    return _reply(
        request,
        list_builds(
            request.app.state.engine,
            project_id,
            _actor(request),
            page,
            page_size,
            job_id=job_id,
            risk=risk,
            cursor=cursor,
        ),
    )


@router.post("/jobs")
def submit(request: Request, project_id: str, payload: BuildInput) -> ApiEnvelope[BuildItem]:

    state = request.app.state
    return _reply(
        request,
        submit_build(
            state.engine,
            state.settings,
            project_id,
            _actor(request),
            payload,
            get_request_id(request),
        ),
    )


@router.get("/snapshots/{snapshot_id}/rollback")
def preview(request: Request, project_id: str, snapshot_id: str) -> ApiEnvelope[RollbackPreview]:
    from .rollback import rollback

    return _reply(
        request,
        rollback(
            request.app.state.engine,
            request.app.state.settings,
            project_id,
            snapshot_id,
            _actor(request),
        ),
    )


@router.post("/snapshots/{snapshot_id}/rollback")
def restore(
    request: Request, project_id: str, snapshot_id: str, payload: RollbackInput
) -> ApiEnvelope[RollbackPreview]:
    from .rollback import rollback

    return _reply(
        request,
        rollback(
            request.app.state.engine,
            request.app.state.settings,
            project_id,
            snapshot_id,
            _actor(request),
            expected=payload.expected_release_id,
            request_id=get_request_id(request),
        ),
    )
