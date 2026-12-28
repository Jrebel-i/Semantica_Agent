"""FastAPI routes for Zone C semantic catalog, strict 3-layer validation, and drafts."""

from hashlib import sha256
from typing import Annotated

from fastapi import APIRouter, Query, Request, Response
from pydantic import BaseModel

from semantica_agent.core.envelope import ApiEnvelope
from semantica_agent.core.request_context import (
    get_request_id,
    reply,
)
from semantica_agent.modules.builds.views import current_for_export
from semantica_agent.modules.iam.dependencies import require_actor
from semantica_agent.modules.semantics.usecases import (
    CommitApprovedRevisionInput,
    CreateZoneCDraftInput,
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
    _engine_cache_key,
    _manifest_digest,
    _SnapshotCache,
    commit_approved_revision,
    create_zone_c_draft,
    get_zone_c_entities,
    get_zone_c_files,
    list_zone_c_commits,
    put_zone_c_file,
    reconcile_zone_c_commit,
    validate_zone_c_batch,
    validate_zone_c_payload,
)

from . import ossie
from .catalog import ScenarioCatalog, browse
from .ledger import PaginatedMappingLedger
from .mapping_types import MappingChange, MappingLedger, MappingPreview
from .scenario_drafts import ScenarioEditorData, editor_data

router = APIRouter(prefix="/api/v1/knowledge/{project_id}", tags=["zone-c-semantics"])
_PUBLISHED_CATALOG_CACHE: _SnapshotCache[
    tuple[object, ...], tuple[list["PublishedAsset"], list["PublishedEvidence"]]
] = _SnapshotCache(maxsize=128, ttl_seconds=300.0)


@router.get("/zone-c/files")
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
    actor = require_actor(request)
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
    return reply(request, data)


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


@router.get("/zone-c/published")
def published_catalog(
    request: Request,
    project_id: str,
    release_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
) -> ApiEnvelope[PublishedCatalog]:
    """Read a fixed verified catalog, applying live access and withdrawal checks."""
    actor = require_actor(request)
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
        raise AppError.conflict("EVIDENCE_MANIFEST_MISSING", "此发布缺少已审证据清单，请重新构建")
    cache_key = (
        _engine_cache_key(state.engine),
        project_id,
        view.release_id,
        view.manifest["c_commit"],
        _manifest_digest(view.manifest),
    )
    cached_catalog = _PUBLISHED_CATALOG_CACHE.get(cache_key)
    if cached_catalog is not None:
        cached_items, cached_manifest = cached_catalog
        items = [item.model_copy(deep=True) for item in cached_items]
        evidence_manifest = [ev.model_copy(deep=True) for ev in cached_manifest]
    else:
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
        visible = {n["id"] for n in view.manifest["graph"] if n["zone"] == "C"}
        evidence_manifest = [
            PublishedEvidence.model_validate(r)
            for r in view.manifest["evidence_manifest"]
            if r["entity_ref"] in visible
        ]
        _PUBLISHED_CATALOG_CACHE.set(
            cache_key,
            (
                [item.model_copy(deep=True) for item in items],
                [ev.model_copy(deep=True) for ev in evidence_manifest],
            ),
        )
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
    return reply(
        request,
        PublishedCatalog(
            build_contract_version=view.manifest["build_contract_version"],
            evidence_sha256=view.manifest["evidence_sha256"],
            evidence_base_sha256=token,
            evidence_manifest=evidence_manifest,
            release_id=view.release_id,
            commit_sha=view.manifest["c_commit"],
            items=items,
        ),
    )


@router.get("/zone-c/entities")
def get_knowledge_zone_c_entities(
    request: Request,
    project_id: str,
    entity_kind: Annotated[str | None, Query(max_length=32)] = None,
    origin: Annotated[str | None, Query(max_length=32)] = None,
    binding_status: Annotated[str | None, Query(max_length=32)] = None,
    search: Annotated[str | None, Query(max_length=120)] = None,
    file_path: Annotated[str | None, Query(max_length=256)] = None,
    entity_ref: Annotated[str | None, Query(max_length=192)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[ZoneCEntitiesData]:
    """List Zone C concepts/metrics/mappings and inspect entity detail by `entity_ref`."""
    actor = require_actor(request)
    data = get_zone_c_entities(
        request.app.state.engine,
        project_id,
        actor=actor,
        entity_kind=entity_kind,
        origin=origin,
        binding_status=binding_status,
        search=search,
        file_path=file_path,
        entity_ref=entity_ref,
        page=page,
        page_size=page_size,
    )
    return reply(request, data)


@router.post("/zone-c/validate")
def post_knowledge_zone_c_validate(
    request: Request,
    project_id: str,
    payload: ValidateZoneCInput,
) -> ApiEnvelope[ValidateZoneCData]:
    """Validate YAML or form payload strictly and return canonical conversions."""
    actor = require_actor(request)
    data = validate_zone_c_payload(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
    )
    return reply(request, data)


@router.post("/zone-c/validate-batch")
def post_knowledge_zone_c_validate_batch(
    request: Request,
    project_id: str,
    payload: ValidateZoneCBatchInput,
) -> ApiEnvelope[ValidateZoneCBatchData]:
    """Validate a complete Zone C change batch over committed or fixed baseline trees."""
    actor = require_actor(request)
    data = validate_zone_c_batch(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
    )
    return reply(request, data)


@router.post("/zone-c/drafts", status_code=201)
def post_knowledge_zone_c_drafts(
    request: Request,
    project_id: str,
    payload: CreateZoneCDraftInput,
) -> ApiEnvelope[ZoneCDraftSummary]:
    """Save a validated Zone C manual draft without creating any Git commit."""
    actor = require_actor(request)
    data = create_zone_c_draft(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
    )
    return reply(request, data)


@router.put("/zone-c/files")
def put_knowledge_zone_c_files(
    request: Request,
    project_id: str,
    payload: PutZoneCFileInput,
) -> ApiEnvelope[ZoneCCommitData]:
    """Commit a Zone C YAML file only after server-verified proposal approval."""
    actor = require_actor(request)
    data = put_zone_c_file(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
        zone_c_git_root=request.app.state.settings.resolved_zone_c_git_root,
    )
    return reply(request, data)


@router.get("/zone-c/commits")
def get_knowledge_zone_c_commits(
    request: Request,
    project_id: str,
    proposal_id: Annotated[str | None, Query(max_length=64)] = None,
    page: Annotated[int, Query(ge=1, le=2_147_483_647)] = 1,
    page_size: Annotated[int, Query(ge=1, le=200)] = 50,
) -> ApiEnvelope[ZoneCCommitRunsData]:
    """List Zone C atomic commit runs and current Git HEAD for a project."""
    actor = require_actor(request)
    data = list_zone_c_commits(
        request.app.state.engine,
        project_id,
        actor=actor,
        proposal_id=proposal_id,
        page=page,
        page_size=page_size,
    )
    return reply(request, data)


@router.post("/zone-c/commits")
def post_knowledge_zone_c_commits(
    request: Request,
    project_id: str,
    payload: CommitApprovedRevisionInput,
) -> ApiEnvelope[ZoneCCommitRunDetail]:
    """Idempotently commit an S11-approved multi-file revision into Git & enqueue S07 build."""
    actor = require_actor(request)
    data = commit_approved_revision(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
        zone_c_git_root=request.app.state.settings.resolved_zone_c_git_root,
    )
    return reply(request, data)


@router.post("/zone-c/commits/reconcile")
def post_knowledge_zone_c_commits_reconcile(
    request: Request,
    project_id: str,
    payload: ReconcileZoneCCommitInput,
) -> ApiEnvelope[ZoneCCommitRunDetail]:
    """Recover an interrupted post-Git commit by verifying HEAD trailers, parent, and digests."""
    actor = require_actor(request)
    data = reconcile_zone_c_commit(
        request.app.state.engine,
        project_id,
        payload,
        actor=actor,
        request_id=get_request_id(request),
        zone_c_git_root=request.app.state.settings.resolved_zone_c_git_root,
    )
    return reply(request, data)


@router.get("/zone-c/mapping-ledger")
def read_mapping_ledger(
    request: Request,
    project_id: str,
    batch_id: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    commit_sha: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    entity_ref: Annotated[str | None, Query(min_length=1, max_length=320)] = None,
    kind: Annotated[str | None, Query(min_length=1, max_length=32)] = None,
    page: Annotated[int | None, Query(ge=1, le=2_147_483_647)] = None,
    page_size: Annotated[int | None, Query(ge=1, le=200)] = None,
    include_yaml: bool = True,
) -> ApiEnvelope[PaginatedMappingLedger | MappingLedger]:
    """Read the complete mapping graph for a project-scoped pair of versions."""
    from .ledger import read_ledger

    data = read_ledger(
        request.app.state.engine,
        project_id,
        actor=require_actor(request),
        batch_id=batch_id,
        commit_sha=commit_sha,
        entity_ref=entity_ref,
        git_root=request.app.state.settings.resolved_zone_c_git_root,
        kind=kind,
        page=page,
        page_size=page_size,
        include_yaml=include_yaml,
    )
    return reply(request, data)


@router.post("/zone-c/mapping-ledger/preview")
def preview_mapping_change(
    request: Request, project_id: str, payload: MappingChange
) -> ApiEnvelope[MappingPreview]:
    """Validate a single proposed mapping edit without persisting it."""
    from .ledger import preview_change

    data = preview_change(
        request.app.state.engine, project_id, payload, actor=require_actor(request)
    )
    return reply(request, data)


@router.get(
    "/export/ossie",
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
    active_only: bool = False,
    expected_sha256: Annotated[str | None, Query(pattern="^[0-9a-f]{64}$")] = None,
):
    """Preview or download a verified current or historical native release."""
    from semantica_agent.core.errors import AppError

    actor = require_actor(request)
    state = request.app.state
    view = current_for_export(
        state.engine,
        state.settings,
        project_id,
        user_id=actor.user.user_id,
        expected=release_id,
        catalog=not active_only,
    )
    report, content = ossie.export(state.engine, state.settings, view, scope)
    digest = sha256(content).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise AppError.conflict("EXPORT_CHANGED", "导出内容已变化，请重新预览")
    if preview:
        response.headers["X-Archive-SHA256"] = digest
        response.headers["Cache-Control"] = "no-store"
        return reply(request, report)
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


@router.get("/zone-c/entities/scenarios")
def get_scenarios(
    request: Request,
    project_id: str,
    commit_sha: Annotated[str | None, Query(min_length=1, max_length=64)] = None,
    a_snapshot_ref: Annotated[str | None, Query(min_length=1, max_length=104)] = None,
    scenario_ref: Annotated[str | None, Query(min_length=1, max_length=192)] = None,
    target_ref: Annotated[str | None, Query(min_length=1, max_length=192)] = None,
    search: Annotated[str, Query(max_length=120)] = "",
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 10,
) -> ApiEnvelope[ScenarioCatalog]:
    """Search, inspect or reverse-filter visible scenarios at one C commit and A snapshot."""
    data = browse(
        request.app.state.engine,
        project_id,
        actor=require_actor(request),
        git_root=request.app.state.settings.resolved_zone_c_git_root,
        commit_sha=commit_sha,
        a_snapshot_ref=a_snapshot_ref,
        scenario_ref=scenario_ref,
        target_ref=target_ref,
        search=search,
        page=page,
        page_size=page_size,
    )
    return reply(request, data)


@router.get(
    "/zone-c/scenario-editor",
    response_model=ApiEnvelope[ScenarioEditorData],
)
def get_scenario_editor(
    request: Request,
    project_id: str,
    scenario_ref: str | None = None,
    proposal_id: str | None = None,
):
    data = editor_data(
        request.app.state.engine, project_id, require_actor(request), scenario_ref, proposal_id
    )
    return reply(request, data)
