from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    reply,
)
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.dependencies import require_actor

from .ranking import search
from .schemas import DebugResults, DebugSearch

router = APIRouter(prefix="/api/v1/retrieval/{project_id}", tags=["retrieval"])


@router.post("/debug-search")
def debug_search(
    request: Request, project_id: str, payload: DebugSearch
) -> ApiEnvelope[DebugResults]:
    state = request.app.state
    actor = require_actor(request)
    require_permission(actor, "retrieval:debug", project_id=project_id)
    if payload.evidence_ref and not payload.release_id:
        raise AppError.invalid("RELEASE_REQUIRED", "查看出处需指定发布版本")
    result = search(state.engine, state.settings, project_id, actor.user.user_id, payload)
    return reply(request, result)
