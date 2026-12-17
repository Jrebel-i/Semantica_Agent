"""FastAPI routes for Zone C semantic catalog, strict 3-layer validation, and drafts."""

from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel

from semantica_agent.core.envelope import ApiEnvelope, make_envelope
from semantica_agent.core.request_context import (
    extract_bearer_token,
    get_request_id,
    get_trace_id,
)
from semantica_agent.modules.builds.views import current_for_export
from semantica_agent.modules.iam.usecases import SessionData, resolve_authenticated_session
from semantica_agent.modules.semantics.usecases import (
    CommitApprovedRevisionInput,
    CreateZoneCDraftInput,
    ImportLegacyData,
    ImportLegacyInput,
    PutZoneCFileInput,
    ReconcileZoneCCommitInput,
    ValidateZoneCBatchData,
    ValidateZoneCBatchInput,
    ValidateZoneCData,
    ValidateZoneCInput,
    ZoneCCommitData,
    ZoneCCommitRunDetail,
    ZoneCCommitRunsData,
    ZoneCDraftSummary,
    ZoneCEntitiesData,
    ZoneCFilesData,
    commit_approved_revision,
    create_zone_c_draft,
    get_zone_c_entities,
    get_zone_c_files,
    import_zone_c_legacy,
    list_zone_c_commits,
    put_zone_c_file,
    reconcile_zone_c_commit,
    validate_zone_c_batch,
    validate_zone_c_payload,
)

from . import ossie
from .catalog import ScenarioCatalog, browse
from .mapping_types import MappingChange, MappingLedger, MappingPreview
from .scenario_drafts import ScenarioEditorData, editor_data

router = APIRouter(tags=["zone-c-semantics"])


def _require_actor(request: Request) -> SessionData:
    token = extract_bearer_token(request)
    return resolve_authenticated_session(
        request.app.state.engine,
        request.app.state.settings,
        token,
    )


@router.get(
    "/api/v1/knowledge/{project_id}/zone-c/files",
    response_model=ApiEnvelope[ZoneCFilesData],
)
def get_knowledge_zone_c_files(
    request: Request,
    project_id: str,
    folder: Annotated[str | None, Query(max_length=240)] = None,
    path: Annotated[str | None, Query(max_length=240)] = None,
    commit_sha: Annotated[str | None, Query(max_length=64)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[ZoneCFilesData]:
    """Browse Zone C directory tree, paginated files, optional file detail, and drafts."""
    actor = _require_actor(request)
    data = get_zone_c_files(
        request.app.state.engine,
        project_id,
        actor=actor,
        folder=folder,
        path=path,
        commit_sha=commit_sha,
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


class PublishedAsset(BaseModel):
    entity_ref: str
    file_path: str
    display_name: str
    definition: dict[str, object]


class PublishedEvidence(BaseModel):
    entity_ref: str
    section_anchor: str | None
    definition_sha256: str
    proposal_id: str
    revision: int
    source_evidence_sha256: str
    evidence_sha256: str


class PublishedCatalog(BaseModel):
    build_contract_version: str
    evidence_sha256: str
    evidence_base_sha256: str | None
    evidence_manifest: list[PublishedEvidence]
    release_id: str
    commit_sha: str
    items: list[PublishedAsset]


@router.get("/api/v1/knowledge/{project_id}/zone-c/published")
def published_catalog(
    request: Request,
    project_id: str,
    release_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> ApiEnvelope[PublishedCatalog]:
    """Read a fixed verified catalog, applying live access and withdrawal checks."""
    actor = _require_actor(request)
    state = request.app.state
    view = current_for_export(
        state.engine,
        state.settings,
        project_id,
        user_id=actor.user.user_id,
        expected=release_id,
        catalog=True,
    )
    from semantica_agent.core.errors import AppError

    if not all(
        key in view.manifest
        for key in ("build_contract_version", "evidence_sha256", "evidence_manifest")
    ):
        raise AppError(
            status_code=409,
            code="EVIDENCE_MANIFEST_MISSING",
            message="此发布缺少已审证据清单，请重新构建",
        )
    items = [
        PublishedAsset(
            entity_ref=node["id"],
            file_path=node["file_path"],
            display_name=node["name"],
            definition=node["payload"],
        )
        for node in view.manifest["graph"]
        if node["zone"] == "C"
        and node["kind"]
        in {"concept", "metric", "binding", "scenario", "pending_metric", "knowledge"}
    ]
    from semantica_agent.db.engine import create_session_factory
    from semantica_agent.modules.distillation.approved_evidence import evidence_base
    from semantica_agent.modules.iam.authz import get_project_effective_permissions

    token = None
    if (
        "admin:platform" in actor.user.permissions
        or "distill:manage" in get_project_effective_permissions(actor, project_id)
    ):
        with create_session_factory(state.engine)() as db:
            token = evidence_base(db, project_id, view.release_id, view.manifest["c_commit"])
    visible = {n["id"] for n in view.manifest["graph"] if n["zone"] == "C"}
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=PublishedCatalog(
            build_contract_version=view.manifest["build_contract_version"],
            evidence_sha256=view.manifest["evidence_sha256"],
            evidence_base_sha256=token,
            evidence_manifest=[
                PublishedEvidence.model_validate(r)
                for r in view.manifest["evidence_manifest"]
                if r["entity_ref"] in visible
            ],
            release_id=view.release_id,
            commit_sha=view.manifest["c_commit"],
            items=items,
        ),
    )


@router.get(
    "/api/v1/knowledge/{project_id}/zone-c/entities",
    response_model=ApiEnvelope[ZoneCEntitiesData],
)
def get_knowledge_zone_c_entities(
    request: Request,
    project_id: str,
    entity_kind: Annotated[str | None, Query(max_length=32)] = None,
    origin: Annotated[str | None, Query(max_length=32)] = None,
    binding_status: Annotated[str | None, Query(max_length=32)] = None,
    search: Annotated[str | None, Query(max_length=120)] = None,
    entity_ref: Annotated[str | None, Query(max_length=192)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[ZoneCEntitiesData]:
    """List Zone C concepts/metrics/mappings and inspect entity detail by `entity_ref`."""
    actor = _require_actor(request)
    data = get_zone_c_entities(
        request.app.state.engine,
        project_id,
        actor=actor,
        entity_kind=entity_kind,
        origin=origin,
        binding_status=binding_status,
        search=search,
        entity_ref=entity_ref,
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


@router.post(
    "/api/v1/knowledge/{project_id}/zone-c/validate",
    response_model=ApiEnvelope[ValidateZoneCData],
)
def post_knowledge_zone_c_validate(
    request: Request,
    project_id: str,
    payload: ValidateZoneCInput,
) -> ApiEnvelope[ValidateZoneCData]:
    """Validate YAML or form payload strictly and return canonical conversions."""
    actor = _require_actor(request)
    data = validate_zone_c_payload(
        request.app.state.engine,
        project_id,
        payload,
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
    "/api/v1/knowledge/{project_id}/zone-c/validate-batch",
    response_model=ApiEnvelope[ValidateZoneCBatchData],
)
def post_knowledge_zone_c_validate_batch(
    request: Request,
    project_id: str,
    payload: ValidateZoneCBatchInput,
) -> ApiEnvelope[ValidateZoneCBatchData]:
    """Validate a complete Zone C change batch over committed or fixed baseline trees."""
    actor = _require_actor(request)
    data = validate_zone_c_batch(
        request.app.state.engine,
        project_id,
        payload,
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
    "/api/v1/knowledge/{project_id}/zone-c/drafts",
    status_code=201,
    response_model=ApiEnvelope[ZoneCDraftSummary],
)
def post_knowledge_zone_c_drafts(
    request: Request,
    project_id: str,
    payload: CreateZoneCDraftInput,
) -> ApiEnvelope[ZoneCDraftSummary]:
    """Save a validated Zone C manual draft without creating any Git commit."""
    actor = _require_actor(request)
    data = create_zone_c_draft(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.put(
    "/api/v1/knowledge/{project_id}/zone-c/files",
    response_model=ApiEnvelope[ZoneCCommitData],
)
def put_knowledge_zone_c_files(
    request: Request,
    project_id: str,
    payload: PutZoneCFileInput,
) -> ApiEnvelope[ZoneCCommitData]:
    """Commit a Zone C YAML file only after server-verified proposal approval."""
    actor = _require_actor(request)
    data = put_zone_c_file(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
        zone_c_git_root=request.app.state.settings.resolved_zone_c_git_root,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/knowledge/{project_id}/zone-c/commits",
    response_model=ApiEnvelope[ZoneCCommitRunsData],
)
def get_knowledge_zone_c_commits(
    request: Request,
    project_id: str,
    proposal_id: Annotated[str | None, Query(max_length=64)] = None,
) -> ApiEnvelope[ZoneCCommitRunsData]:
    """List Zone C atomic commit runs and current Git HEAD for a project."""
    actor = _require_actor(request)
    data = list_zone_c_commits(
        request.app.state.engine,
        project_id,
        actor=actor,
        proposal_id=proposal_id,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/knowledge/{project_id}/zone-c/commits",
    response_model=ApiEnvelope[ZoneCCommitRunDetail],
)
def post_knowledge_zone_c_commits(
    request: Request,
    project_id: str,
    payload: CommitApprovedRevisionInput,
) -> ApiEnvelope[ZoneCCommitRunDetail]:
    """Idempotently commit an S11-approved multi-file revision into Git & enqueue S07 build."""
    actor = _require_actor(request)
    data = commit_approved_revision(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
        zone_c_git_root=request.app.state.settings.resolved_zone_c_git_root,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/knowledge/{project_id}/zone-c/commits/reconcile",
    response_model=ApiEnvelope[ZoneCCommitRunDetail],
)
def post_knowledge_zone_c_commits_reconcile(
    request: Request,
    project_id: str,
    payload: ReconcileZoneCCommitInput,
) -> ApiEnvelope[ZoneCCommitRunDetail]:
    """Recover an interrupted post-Git commit by verifying HEAD trailers, parent, and digests."""
    actor = _require_actor(request)
    data = reconcile_zone_c_commit(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
        zone_c_git_root=request.app.state.settings.resolved_zone_c_git_root,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post(
    "/api/v1/knowledge/{project_id}/zone-c/import-legacy",
    response_model=ApiEnvelope[ImportLegacyData],
)
def post_knowledge_zone_c_import_legacy(
    request: Request,
    project_id: str,
    payload: ImportLegacyInput,
) -> ApiEnvelope[ImportLegacyData]:
    """Import legacy concepts & metrics YAML into diff-only pending-review drafts."""
    actor = _require_actor(request)
    data = import_zone_c_legacy(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get("/api/v1/knowledge/{project_id}/zone-c/mapping-ledger")
def read_mapping_ledger(
    request: Request,
    project_id: str,
    batch_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    commit_sha: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    entity_ref: Annotated[str | None, Query(min_length=1, max_length=320)] = None,
) -> ApiEnvelope[MappingLedger]:
    """Read the complete mapping graph for a project-scoped pair of versions."""
    from .ledger import read_ledger

    data = read_ledger(
        request.app.state.engine,
        project_id,
        actor=_require_actor(request),
        batch_id=batch_id,
        commit_sha=commit_sha,
        entity_ref=entity_ref,
        git_root=request.app.state.settings.resolved_zone_c_git_root,
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.post("/api/v1/knowledge/{project_id}/zone-c/mapping-ledger/preview")
def preview_mapping_change(
    request: Request, project_id: str, payload: MappingChange
) -> ApiEnvelope[MappingPreview]:
    """Validate a single proposed mapping edit without persisting it."""
    from .ledger import preview_change

    data = preview_change(
        request.app.state.engine, project_id, payload, actor=_require_actor(request)
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )


@router.get(
    "/api/v1/knowledge/{project_id}/export/ossie",
    response_model=ApiEnvelope[ossie.OssieReport],
    responses={
        200: {
            "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
            "headers": {
                "X-Archive-SHA256": {
                    "description": "预览和下载对应的完整 ZIP 摘要",
                    "schema": {"type": "string", "pattern": "^[0-9a-f]{64}$"},
                }
            },
        }
    },
)
def export_ossie(
    request: Request,
    response: Response,
    project_id: str,
    preview: bool = False,
    release_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    scope: ossie.Scope = "bundle",
    expected_sha256: Annotated[str | None, Query(pattern="^[0-9a-f]{64}$")] = None,
):
    """Preview or download a verified current or historical native release."""
    from semantica_agent.core.errors import AppError

    actor = _require_actor(request)
    state = request.app.state
    view = current_for_export(
        state.engine,
        state.settings,
        project_id,
        user_id=actor.user.user_id,
        expected=release_id,
        catalog=True,
    )
    report, content = ossie.export(state.engine, state.settings, view, scope)
    digest = sha256(content).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise AppError(status_code=409, code="EXPORT_CHANGED", message="导出内容已变化，请重新预览")
    if preview:
        response.headers["X-Archive-SHA256"] = digest
        response.headers["Cache-Control"] = "no-store"
        return make_envelope(
            code="OK",
            message="success",
            request_id=get_request_id(request),
            trace_id=get_trace_id(request),
            data=report,
        )
    filename = f"ossie-{project_id}-{view.release_id}.zip"
    return Response(
        content,
        media_type="application/zip",
        headers={
            "X-Archive-SHA256": digest,
            "Cache-Control": "no-store",
            "Content-Disposition": f'attachment; filename="{filename}"',
        },
    )


@router.get("/api/v1/knowledge/{project_id}/zone-c/entities/scenarios")
def get_scenarios(
    request: Request,
    project_id: str,
    commit_sha: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    a_snapshot_ref: Annotated[str | None, Query(min_length=1, max_length=104)] = None,
    scenario_ref: Annotated[str | None, Query(min_length=1, max_length=192)] = None,
    target_ref: Annotated[str | None, Query(min_length=1, max_length=192)] = None,
    doc_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    version_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    search: Annotated[str, Query(max_length=120)] = "",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[ScenarioCatalog]:
    """Search, inspect or reverse-filter visible scenarios at one C commit and A snapshot."""
    data = browse(
        request.app.state.engine,
        project_id,
        actor=_require_actor(request),
        git_root=request.app.state.settings.resolved_zone_c_git_root,
        commit_sha=commit_sha,
        a_snapshot_ref=a_snapshot_ref,
        scenario_ref=scenario_ref,
        target_ref=target_ref,
        doc_id=doc_id,
        version_id=version_id,
        search=search,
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


@router.get(
    "/api/v1/knowledge/{project_id}/zone-c/scenario-editor",
    response_model=ApiEnvelope[ScenarioEditorData],
)
def get_scenario_editor(
    request: Request,
    project_id: str,
    scenario_ref: str | None = None,
    proposal_id: str | None = None,
):
    data = editor_data(
        request.app.state.engine, project_id, _require_actor(request), scenario_ref, proposal_id
    )
    return make_envelope(
        code="OK",
        message="success",
        request_id=get_request_id(request),
        trace_id=get_trace_id(request),
        data=data,
    )
