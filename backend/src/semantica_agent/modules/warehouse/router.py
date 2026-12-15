"""FastAPI routes for Zone B DTB metadata pull configuration, trigger, and recovery."""

from fastapi import APIRouter, Request, Response

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session
from semantica_agent.modules.query.sample import SampleInput, SampleResult, sample
from semantica_agent.modules.warehouse.usecases import (
    DtbPullBatchItem,
    DtbPullConfigItem,
    DtbPullOverviewData,
    ResumeDtbPullBatchInput,
    TriggerDtbPullInput,
    UpdateDtbPullConfigInput,
    ZoneBCatalogTreeData,
    ZoneBLineageGraphData,
    ZoneBTableDetailData,
    confirm_import,
    get_dtb_pull_overview,
    get_zone_b_catalog_tree,
    get_zone_b_lineage_graph,
    get_zone_b_table_detail,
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


@router.get(
    "/api/v1/knowledge/{project_id}/zone-b/catalog-tree",
    response_model=ApiEnvelope[ZoneBCatalogTreeData],
)
def get_project_zone_b_catalog_tree(
    request: Request,
    project_id: str,
    q: str | None = None,
    query_policy: str | None = None,
    batch_id: str | None = None,
) -> ApiEnvelope[ZoneBCatalogTreeData]:
    """Browse Zone B Catalog -> Database -> Table directory without personal DTB Dev Key."""
    actor = _require_actor(request)
    data = get_zone_b_catalog_tree(
        request.app.state.engine,
        project_id,
        actor=actor,
        q=q,
        batch_id=batch_id,
        query_policy=query_policy,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/knowledge/{project_id}/zone-b/tables/{table_fqn}",
    response_model=ApiEnvelope[ZoneBTableDetailData],
)
def get_project_zone_b_table_detail(
    request: Request,
    project_id: str,
    table_fqn: str,
    batch_id: str | None = None,
) -> ApiEnvelope[ZoneBTableDetailData]:
    """Inspect single-table B1 schema, partitions, policy rationale, diffs, and diagnostics."""
    actor = _require_actor(request)
    data = get_zone_b_table_detail(
        request.app.state.engine,
        request.app.state.settings,
        project_id,
        table_fqn,
        actor=actor,
        batch_id=batch_id,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/knowledge/{project_id}/zone-b/tables/{table_fqn}/lineage-graph",
    response_model=ApiEnvelope[ZoneBLineageGraphData],
)
def get_project_zone_b_lineage_graph(
    request: Request,
    project_id: str,
    table_fqn: str,
    column_name: str | None = None,
    direction: str = "both",
    hops: int = 2,
    batch_id: str | None = None,
) -> ApiEnvelope[ZoneBLineageGraphData]:
    """Traverse 1..5 hop B2 table/column lineage and return redacted B3 ETL SQL fragments."""
    actor = _require_actor(request)
    data = get_zone_b_lineage_graph(
        request.app.state.engine,
        project_id,
        table_fqn,
        actor=actor,
        column_name=column_name,
        direction=direction,
        hops=hops,
        batch_id=batch_id,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/builds/{project_id}/dtb-pull/batches/{batch_id}/confirm-import",
    response_model=ApiEnvelope[DtbPullBatchItem],
)
def confirm_dtb_import(
    request: Request, project_id: str, batch_id: str
) -> ApiEnvelope[DtbPullBatchItem]:
    """Check the independent delivery before enqueueing the S07 candidate."""
    request_id = get_request_id(request)
    data = confirm_import(
        request.app.state.engine,
        request.app.state.settings,
        project_id,
        batch_id,
        actor=_require_actor(request),
        request_id=request_id,
    )
    return make_envelope(
        code="OK",
        message="verified",
        request_id=request_id,
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/knowledge/{project_id}/zone-b/tables/{table_fqn}/sample",
    response_model=ApiEnvelope[SampleResult],
)
def sample_table(
    request: Request, project_id: str, table_fqn: str, payload: SampleInput, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    actor = _require_actor(request)
    data = sample(
        request.app.state,
        project_id,
        actor.user.user_id,
        table_fqn,
        payload,
        get_request_id(request),
        lambda: _require_actor(request),
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )
