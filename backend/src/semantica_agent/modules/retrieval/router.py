from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.builds.views import read_for_debug
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import resolve_authenticated_session

from .ranking import rank
from .schemas import DebugResults, DebugSearch

router = APIRouter(prefix="/api/v1/retrieval/{project_id}", tags=["retrieval"])


@router.post("/debug-search")
def debug_search(
    request: Request, project_id: str, payload: DebugSearch
) -> ApiEnvelope[DebugResults]:
    state = request.app.state
    actor = resolve_authenticated_session(
        state.engine, state.settings, extract_bearer_token(request)
    )
    require_permission(actor, "retrieval:debug", project_id=project_id)
    if payload.evidence_ref and not payload.release_id:
        raise AppError(status_code=422, code="RELEASE_REQUIRED", message="查看出处需指定发布版本")
    view = read_for_debug(
        state.engine,
        state.settings,
        project_id,
        user_id=actor.user.user_id,
        release_id=payload.release_id,
    )
    result = rank(state.engine, state.settings, view, payload)
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=result,
    )
