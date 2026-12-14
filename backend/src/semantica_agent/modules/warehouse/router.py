"""FastAPI routes for Zone B DTB metadata pull configuration, trigger, and recovery."""

from fastapi import APIRouter, Request

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session
from semantica_agent.modules.warehouse.usecases import (
    DtbPullBatchItem,
    DtbPullConfigItem,
    DtbPullOverviewData,
    ResumeDtbPullBatchInput,
    TriggerDtbPullInput,
    UpdateDtbPullConfigInput,
    get_dtb_pull_overview,
    resume_dtb_pull_batch,
    trigger_dtb_pull,
    update_dtb_pull_config,
)

router = APIRouter(tags=["zone-b-dtb-pull"])


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.get(
    "/api/v1/builds/{project_id}/dtb-pull",
    response_model=ApiEnvelope[DtbPullOverviewData],
)
def get_project_dtb_pull(
    request: Request,
    project_id: str,
    page: int = 1,
    page_size: int = 10,
) -> ApiEnvelope[DtbPullOverviewData]:
    """Read DTB pull schedule config and paginated batch history for a warehouse project."""
    actor = _require_actor(request)
    data = get_dtb_pull_overview(
        request.app.state.engine,
        request.app.state.settings,
        project_id,
        actor=actor,
        page=page,
        page_size=page_size,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put(
    "/api/v1/builds/{project_id}/dtb-pull/config",
    response_model=ApiEnvelope[DtbPullConfigItem],
)
def put_project_dtb_pull_config(
    request: Request,
    project_id: str,
    payload: UpdateDtbPullConfigInput,
) -> ApiEnvelope[DtbPullConfigItem]:
    """Update DTB pull schedule, catalog whitelist, lineage, and dim-index flags."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = update_dtb_pull_config(
        request.app.state.engine,
        request.app.state.settings,
        project_id,
        payload,
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="updated",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/builds/{project_id}/dtb-pull/trigger",
    status_code=201,
    response_model=ApiEnvelope[DtbPullBatchItem],
)
def post_project_dtb_pull_trigger(
    request: Request,
    project_id: str,
    payload: TriggerDtbPullInput | None = None,
) -> ApiEnvelope[DtbPullBatchItem]:
    """Manually trigger an authorized DTB metadata pull batch."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = trigger_dtb_pull(
        request.app.state.engine,
        request.app.state.settings,
        request.app.state.dtb_gateway_client,
        project_id,
        payload or TriggerDtbPullInput(),
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="triggered",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/builds/{project_id}/dtb-pull/batches/{batch_id}/resume",
    response_model=ApiEnvelope[DtbPullBatchItem],
)
def post_project_dtb_pull_resume(
    request: Request,
    project_id: str,
    batch_id: str,
    payload: ResumeDtbPullBatchInput | None = None,
) -> ApiEnvelope[DtbPullBatchItem]:
    """Resume polling a batch using persisted query keys or reconcile unknown submit."""
    actor = _require_actor(request)
    request_id = get_request_id(request)
    data = resume_dtb_pull_batch(
        request.app.state.engine,
        request.app.state.settings,
        request.app.state.dtb_gateway_client,
        project_id,
        batch_id,
        payload or ResumeDtbPullBatchInput(),
        actor=actor,
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="resumed",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )
