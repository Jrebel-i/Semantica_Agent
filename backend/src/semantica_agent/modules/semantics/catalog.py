"""S15 browse and reverse traversal of a project-local immutable scenario tree."""

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import Engine, select

from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import read_snapshot
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.builds.visibility import clean_links, visible_commit_topics
from semantica_agent.modules.documents.snapshots import resolve_snapshot_ref
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData
from semantica_agent.modules.jobs.models import BackgroundJob

from .baselines import parse_file
from .mapping_types import MappingAsset, build_assets
from .models import ZoneCCommit
from .native import KnowledgeRef
from .usecases import (
    _engine_cache_key,
    _require_zone_c_project,
    _resolve_git_adapter,
    _SnapshotCache,
)

_SCENARIO_ASSETS_CACHE: _SnapshotCache[tuple[object, ...], dict[str, MappingAsset]] = (
    _SnapshotCache(maxsize=128, ttl_seconds=300.0)
)


class ScenarioTarget(BaseModel):
    ref: str
    name: str
    description: str
    unit: str | None
    tables: list[str]
    binding_status: Literal["bound", "pending_binding"]
    pending_reason: str | None
    sql_eligible: bool


class ScenarioGroup(BaseModel):
    name: str
    metrics: list[ScenarioTarget]


class ScenarioDetail(BaseModel):
    knowledge_refs: list[KnowledgeRef] = Field(default_factory=list)
    file_path: str
    ref: str
    display_name: str
    description: str
    overview: list[ScenarioTarget]
    groups: list[ScenarioGroup]
    concepts: list[ScenarioTarget]
    questions: list[str]
    metric_count: int
    unavailable: bool


class ScenarioCatalog(BaseModel):
    project_id: str
    commit_sha: str
    a_snapshot_ref: str
    is_head: bool
    build_state: str | None
    published: bool
    items: PaginatedData[ScenarioDetail]


def _missing():
    return AppError.not_found("SCENARIO_NOT_FOUND", "指定版本或场景不可用")


def _tables(metric: MappingAsset, assets: dict[str, MappingAsset]):
    pending = [metric.ref]
    visited = set()
    tables = set()
    complete = True
    while pending:
        ref = pending.pop()
        if ref in visited:
            continue
        visited.add(ref)
        item = assets.get(ref)
        if not item or item.kind != "metric" or "deprecated" in item.payload:
            complete = False
            continue
        pending.extend(item.payload.get("depends_on_metrics", []))
        dataset = assets.get(f"dataset:{item.dataset}") if item.dataset else None
        if dataset and dataset.table_ref and "deprecated" not in dataset.payload:
            tables.add(dataset.table_ref)
        elif item.dataset or not item.payload.get("depends_on_metrics"):
            complete = False
    return sorted(tables), complete


def _detail(entry, assets, warehouse):
    unavailable = False

    def resolve(refs, kind):
        nonlocal unavailable
        targets = []
        for ref in refs:
            asset = assets.get(ref)
            pending = kind == "metric" and asset and asset.kind == "pending_metric"
            if not asset or (asset.kind != kind and not pending) or "deprecated" in asset.payload:
                unavailable = True
                continue
            tables = []
            if warehouse and kind == "metric" and not pending:
                tables, complete = _tables(asset, assets)
                if not complete or not tables:
                    unavailable = True
            targets.append(
                ScenarioTarget(
                    ref=ref,
                    name=asset.name,
                    description=asset.payload.get("description")
                    or asset.payload.get("business_formula", ""),
                    binding_status="pending_binding" if pending else "bound",
                    pending_reason=asset.payload.get("pending_reason"),
                    sql_eligible=asset.sql_eligible and not pending,
                    unit=asset.payload.get("unit"),
                    tables=tables,
                )
            )
        return targets

    groups = [
        ScenarioGroup(name=g["name"], metrics=resolve(g["metrics"], "metric"))
        for g in entry.get("metric_groups", [])
    ]
    return ScenarioDetail(
        knowledge_refs=entry.get("knowledge_refs", []),
        file_path=assets[entry["ref"]].file_path,
        ref=entry["ref"],
        display_name=entry["display_name"],
        description=entry["description"],
        groups=groups,
        metric_count=len({m.ref for group in groups for m in group.metrics}),
        overview=resolve(entry.get("overview_metrics", []), "metric"),
        concepts=resolve(entry.get("concept_refs", []), "concept"),
        questions=entry.get("ai_context", {}).get("examples", []),
        unavailable=unavailable,
    )


def browse(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    git_root: Path,
    commit_sha: str | None,
    a_snapshot_ref: str | None,
    search: str,
    scenario_ref: str | None,
    target_ref: str | None,
    page: int,
    page_size: int,
) -> ScenarioCatalog:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        head = project.git_head or "empty_tree"
        sha = commit_sha or head
        assets: dict[str, MappingAsset] = {}
        if sha != "empty_tree" or sha != head:
            known = session.scalar(
                select(ZoneCCommit.commit_sha).where(
                    ZoneCCommit.project_id == project_id, ZoneCCommit.commit_sha == sha
                )
            )
            if not known:
                raise _missing()
            cache_key = (
                _engine_cache_key(engine),
                str(git_root or ""),
                project.git_repo_url or "",
                project_id,
                known,
            )
            cached_assets = _SCENARIO_ASSETS_CACHE.get(cache_key)
            if cached_assets is not None:
                assets = {ref: asset.model_copy(deep=True) for ref, asset in cached_assets.items()}
            else:
                raw = _resolve_git_adapter(engine, project, zone_c_git_root=git_root).read_tree(
                    known
                )
                assets = build_assets(
                    {path: parse_file(project_id, path, text) for path, text in raw.items()},
                    include_yaml=False,
                )
                _SCENARIO_ASSETS_CACHE.set(
                    cache_key,
                    {ref: asset.model_copy(deep=True) for ref, asset in assets.items()},
                )
        entries = [
            v.payload
            for v in assets.values()
            if v.kind == "scenario" and (not scenario_ref or scenario_ref == v.ref)
        ]
        if scenario_ref and not entries:
            raise _missing()
        matches = []
        term = search.strip().casefold()
        target = assets.get(target_ref) if target_ref else None
        for entry in sorted(entries, key=lambda e: e["ref"]):
            labels = [
                entry["ref"],
                entry["display_name"],
                *entry.get("ai_context", {}).get("synonyms", []),
            ]
            if not any(term in label.casefold() for label in labels):
                continue
            if target_ref:
                if (
                    not target
                    or target.kind not in {"metric", "pending_metric", "concept", "knowledge"}
                    or "deprecated" in target.payload
                ):
                    continue
                if (
                    target_ref not in {r["ref"] for r in entry.get("knowledge_refs", [])}
                    and target_ref not in entry.get("concept_refs", [])
                    and not any(
                        target_ref in group["metrics"] for group in entry.get("metric_groups", [])
                    )
                ):
                    continue
            matches.append(entry)
        window = matches[(page - 1) * page_size : page * page_size]
        snapshot = resolve_snapshot_ref(session, project_id, a_snapshot_ref)
        builds = select(Build).where(
            Build.project_id == project_id, Build.c_commit == sha, Build.a_version == snapshot
        )
        current = session.get(CurrentRelease, project_id)
        published = bool(
            current and session.scalar(builds.where(Build.release_id == current.release_id))
        )
        manifest, disabled, hidden = visible_commit_topics(session, project_id, sha, assets)
        if manifest and published and project.status == "active":
            for node in manifest["graph"]:
                ref = node["id"]
                if ref in assets and ref not in disabled and node["kind"] == "metric":
                    assets[ref].sql_eligible = node["sql_eligible"]
            for ref in disabled:
                if ref in assets and assets[ref].kind == "metric":
                    assets[ref].sql_eligible = False
        if target_ref in hidden:
            matches = window = []
        clean_links(window, hidden)
        rows = [_detail(entry, assets, project.project_type == "warehouse") for entry in window]
        state = session.scalar(
            builds.join(BackgroundJob)
            .with_only_columns(BackgroundJob.state)
            .select_from(Build)
            .order_by(BackgroundJob.created_at.desc())
            .limit(1)
        )
        return ScenarioCatalog(
            project_id=project_id,
            commit_sha=sha,
            a_snapshot_ref=snapshot,
            is_head=sha == head,
            build_state=state,
            published=published,
            items=PaginatedData.page_of(rows, len(matches), page, page_size),
        )
