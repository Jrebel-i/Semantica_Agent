"""S15 browse and reverse traversal of a project-local immutable scenario tree."""

from math import ceil
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field
from sqlalchemy import Engine, select

from semantica_agent.core.envelope import PaginatedData
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds.impacts import commit_blocks
from semantica_agent.modules.builds.models import Build, CurrentRelease
from semantica_agent.modules.documents.snapshots import readable_versions
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData
from semantica_agent.modules.jobs.models import BackgroundJob

from .mapping_types import MappingAsset, build_assets
from .models import ZoneCCommit
from .native import KnowledgeRef
from .usecases import _require_zone_c_project, _resolve_git_adapter
from .validator import load_zone_c, scenario_document_ids


class ScenarioTarget(BaseModel):
    ref: str
    name: str
    description: str
    unit: str | None
    tables: list[str]
    binding_status: Literal["bound", "pending_binding"]
    pending_reason: str | None
    sql_eligible: bool


class ScenarioDocument(BaseModel):
    doc_id: str
    version_id: str
    name: str


class ScenarioGroup(BaseModel):
    name: str
    metrics: list[ScenarioTarget]


class ScenarioDetail(BaseModel):
    knowledge_refs: list[KnowledgeRef] = Field(default_factory=list)
    file_path: str
    ref: str
    display_name: str
    description: str
    documents: list[ScenarioDocument]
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
    return AppError(status_code=404, code="SCENARIO_NOT_FOUND", message="指定版本或场景不可用")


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


def _detail(entry, assets, documents, warehouse):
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

    docs = []
    for row in entry.get("document_refs", []):
        key = row["doc_id"]
        if key in documents:
            name, version = documents[key]
            docs.append(ScenarioDocument(doc_id=key, version_id=version, name=name))
        else:
            unavailable = True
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
        documents=docs,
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
    doc_id: str | None,
    version_id: str | None,
    page: int,
    page_size: int,
) -> ScenarioCatalog:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with create_session_factory(engine).begin() as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        head = project.git_head or "empty_tree"
        sha = commit_sha or head
        raw = {}
        if sha != "empty_tree" or sha != head:
            known = session.scalar(
                select(ZoneCCommit.commit_sha).where(
                    ZoneCCommit.project_id == project_id, ZoneCCommit.commit_sha == sha
                )
            )
            if not known:
                raise _missing()
            raw = _resolve_git_adapter(engine, project, zone_c_git_root=git_root).read_tree(known)
        assets = build_assets(
            {path: load_zone_c(path, text) for path, text in raw.items()}, include_yaml=False
        )
        entries = [
            v.payload
            for v in assets.values()
            if v.kind == "scenario" and (not scenario_ref or scenario_ref == v.ref)
        ]
        if scenario_ref and not entries:
            raise _missing()
        if not a_snapshot_ref and sha != head and not version_id:
            # A and C have independent revisions. Never attach today's documents to an old C.
            a_snapshot_ref = "a_snap_empty"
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
            if (doc_id or version_id) and doc_id not in scenario_document_ids([entry]):
                continue
            matches.append(entry)
        window = matches[(page - 1) * page_size : page * page_size]
        # Reverse counts require proof of the target even on an out-of-range page.
        ids = scenario_document_ids(window)
        if doc_id and matches:
            ids.add(doc_id)
        snapshot, docs = readable_versions(
            session, project_id, a_snapshot_ref, ids, doc_id=doc_id, version_id=version_id
        )
        if doc_id and doc_id not in docs:
            matches = []
            window = []
        builds = select(Build).where(
            Build.project_id == project_id, Build.c_commit == sha, Build.a_version == snapshot
        )
        current = session.get(CurrentRelease, project_id)
        published = bool(
            current and session.scalar(builds.where(Build.release_id == current.release_id))
        )
        manifest, disabled, hidden = commit_blocks(session, project_id, sha, assets)
        if manifest and published and project.status == "active":
            for node in manifest["graph"]:
                ref = node["id"]
                if ref in assets and ref not in disabled and node["kind"] == "metric":
                    assets[ref].sql_eligible = node["sql_eligible"]
        if target_ref in hidden:
            matches = window = []
        for entry in window:
            entry["knowledge_refs"] = [
                r for r in entry.get("knowledge_refs", []) if r["ref"] not in hidden
            ]
        rows = [
            _detail(entry, assets, docs, project.project_type == "warehouse") for entry in window
        ]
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
            items=PaginatedData(
                items=rows,
                total=len(matches),
                page=page,
                page_size=page_size,
                total_pages=ceil(len(matches) / page_size),
            ),
        )
