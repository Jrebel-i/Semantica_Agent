"""FastAPI routes for Zone B DTB metadata pull configuration, trigger, and recovery."""

from typing import Literal

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel, Field

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.errors import AppError
from semantica_agent.core.request_context import (
    get_request_id,
    reply,
)
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.iam.dependencies import request_identity, require_actor
from semantica_agent.modules.query.sample import SampleInput, SampleResult, sample
from semantica_agent.modules.warehouse.grain import (
    confirm_grain_declarations,
    list_grain_declarations,
    revoke_grain_declaration,
)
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

router = APIRouter(prefix="/api/v1", tags=["zone-b-dtb-pull"])


class GrainItem(BaseModel):
    table_fqn: str
    batch_id: str
    scope_hash: str
    schema_core_hash: str
    columns: list[str] = Field(default_factory=list)
    business_meaning: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    declaration_id: str | None = None
    reason: str | None = None


class GrainAction(BaseModel):
    action: Literal["confirm", "revoke"]
    items: list[GrainItem] = Field(min_length=1, max_length=200)
    expected_batch_id: str | None = None
    reason: str | None = None


@router.get("/knowledge/{project_id}/zone-b/grain-declarations")
def grain_list(
    request: Request,
    project_id: str,
    database: str | None = None,
    table_name: str | None = None,
    state: str | None = None,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
) -> ApiEnvelope[dict]:
    actor = require_actor(request)
    if page > 2_147_483_647:
        raise AppError.invalid("VALIDATION_ERROR", "page must not exceed 2147483647")
    with create_session_factory(request.app.state.engine).begin() as db:
        return reply(
            request,
            list_grain_declarations(
                db,
                project_id=project_id,
                actor=actor,
                database=database,
                table_name=table_name,
                state=state,
                page=page,
                page_size=page_size,
            ),
        )


@router.post("/knowledge/{project_id}/zone-b/grain-declarations")
def grain_write(request: Request, project_id: str, payload: GrainAction) -> ApiEnvelope[dict]:
    actor = require_actor(request)
    with create_session_factory(request.app.state.engine).begin() as db:
        if payload.action == "confirm":
            results = confirm_grain_declarations(
                db,
                project_id=project_id,
                actor=actor,
                items=[i.model_dump() for i in payload.items],
                expected_batch_id=payload.expected_batch_id,
            )
        else:
            results = []
            seen = set()
            for item in payload.items:
                if item.table_fqn in seen:
                    results.append(
                        dict(table_fqn=item.table_fqn, error_code="GRAIN_DUPLICATE_TABLE")
                    )
                    continue
                seen.add(item.table_fqn)
                try:
                    results.append(
                        revoke_grain_declaration(
                            db,
                            project_id=project_id,
                            actor=actor,
                            declaration_id=item.declaration_id,
                            reason=item.reason or payload.reason,
                            expected=item.model_dump(),
                            expected_batch_id=payload.expected_batch_id,
                        )
                    )
                except AppError as exc:
                    if exc.code not in {"GRAIN_SNAPSHOT_CHANGED", "GRAIN_REVOKE_INVALID"}:
                        raise
                    results.append(dict(table_fqn=item.table_fqn, error_code=exc.code))
    return reply(request, dict(items=results))


@router.get("/builds/{project_id}/dtb-pull")
def get_project_dtb_pull(
    request: Request,
    project_id: str,
    page: int = Query(1, ge=1, le=2_147_483_647),
    page_size: int = Query(10, ge=1, le=100),
) -> ApiEnvelope[DtbPullOverviewData]:
    """Read DTB pull schedule config and paginated batch history for a warehouse project."""
    actor = require_actor(request)
    data = get_dtb_pull_overview(
        request.app.state.engine,
        request.app.state.settings,
        project_id,
        actor=actor,
        page=page,
        page_size=page_size,
    )
    return reply(request, data)


@router.put("/builds/{project_id}/dtb-pull/config")
def put_project_dtb_pull_config(
    request: Request,
    project_id: str,
    payload: UpdateDtbPullConfigInput,
) -> ApiEnvelope[DtbPullConfigItem]:
    """Update DTB pull schedule, catalog whitelist, lineage, and dim-index flags."""
    state = request.app.state
    data = update_dtb_pull_config(
        state.engine, state.settings, project_id, payload, **request_identity(request)
    )
    return reply(request, data, "updated")


@router.post("/builds/{project_id}/dtb-pull/trigger", status_code=201)
def post_project_dtb_pull_trigger(
    request: Request,
    project_id: str,
    payload: TriggerDtbPullInput | None = None,
) -> ApiEnvelope[DtbPullBatchItem]:
    """Manually trigger an authorized DTB metadata pull batch."""
    identity = request_identity(request)
    state = request.app.state
    data = trigger_dtb_pull(
        state.engine,
        state.settings,
        state.dtb_gateway_client,
        project_id,
        payload or TriggerDtbPullInput(),
        **identity,
    )
    return reply(request, data, "triggered")


@router.post("/builds/{project_id}/dtb-pull/batches/{batch_id}/resume")
def post_project_dtb_pull_resume(
    request: Request,
    project_id: str,
    batch_id: str,
    payload: ResumeDtbPullBatchInput | None = None,
) -> ApiEnvelope[DtbPullBatchItem]:
    """Resume polling a batch using persisted query keys or reconcile unknown submit."""
    identity = request_identity(request)
    state = request.app.state
    data = resume_dtb_pull_batch(
        state.engine,
        state.settings,
        state.dtb_gateway_client,
        project_id,
        batch_id,
        payload or ResumeDtbPullBatchInput(),
        **identity,
    )
    return reply(request, data, "resumed")


@router.get("/knowledge/{project_id}/zone-b/catalog-tree")
def get_project_zone_b_catalog_tree(
    request: Request,
    project_id: str,
    q: str | None = None,
    query_policy: str | None = None,
    batch_id: str | None = None,
) -> ApiEnvelope[ZoneBCatalogTreeData]:
    """Browse Zone B Catalog -> Database -> Table directory without personal DTB Dev Key."""
    actor = require_actor(request)
    data = get_zone_b_catalog_tree(
        request.app.state.engine,
        project_id,
        settings=request.app.state.settings,
        actor=actor,
        q=q,
        batch_id=batch_id,
        query_policy=query_policy,
    )
    return reply(request, data)


@router.get("/knowledge/{project_id}/zone-b/tables/{table_fqn}")
def get_project_zone_b_table_detail(
    request: Request,
    project_id: str,
    table_fqn: str,
    batch_id: str | None = None,
) -> ApiEnvelope[ZoneBTableDetailData]:
    """Inspect single-table B1 schema, partitions, policy rationale, diffs, and diagnostics."""
    actor = require_actor(request)
    data = get_zone_b_table_detail(
        request.app.state.engine,
        request.app.state.settings,
        project_id,
        table_fqn,
        actor=actor,
        batch_id=batch_id,
    )
    return reply(request, data)


@router.get("/knowledge/{project_id}/zone-b/tables/{table_fqn}/lineage-graph")
def get_project_zone_b_lineage_graph(
    request: Request,
    project_id: str,
    table_fqn: str,
    column_name: str | None = None,
    direction: str = "both",
    hops: int = 2,
    batch_id: str | None = None,
    include_details: bool = False,
    max_nodes: int = Query(200, ge=1, le=500),
) -> ApiEnvelope[ZoneBLineageGraphData]:
    """Traverse 1..5 hop B2 table/column lineage and return redacted B3 ETL SQL fragments."""
    actor = require_actor(request)
    data = get_zone_b_lineage_graph(
        request.app.state.engine,
        project_id,
        table_fqn,
        actor=actor,
        column_name=column_name,
        direction=direction,
        hops=hops,
        batch_id=batch_id,
        include_details=include_details,
        max_nodes=max_nodes,
    )
    return reply(request, data)


@router.post("/builds/{project_id}/dtb-pull/batches/{batch_id}/confirm-import")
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
        actor=require_actor(request),
        request_id=request_id,
    )
    return reply(request, data, "verified")


@router.post(
    "/knowledge/{project_id}/zone-b/tables/{table_fqn}/sample",
    response_model=ApiEnvelope[SampleResult],
)
def sample_table(
    request: Request, project_id: str, table_fqn: str, payload: SampleInput, response: Response
):
    response.headers["Cache-Control"] = "no-store"
    actor = require_actor(request)
    data = sample(
        request.app.state,
        project_id,
        actor.user.user_id,
        table_fqn,
        payload,
        get_request_id(request),
        lambda: require_actor(request),
    )
    return reply(request, data)
