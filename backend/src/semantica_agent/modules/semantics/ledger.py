"""Read fixed Zone C and B1 versions together and prepare review-only edits."""

import hashlib
from copy import deepcopy
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, select, tuple_
from sqlalchemy.orm import Session

from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.distillation.models import DistillationRevision
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.usecases import _resolve_target_succeeded_batch

from .dependencies import impact_refs, link_dependencies
from .join_proofs import approved_proof, report_for, scope
from .mapping_types import MappingAsset, MappingChange, MappingLedger, MappingPreview, build_assets
from .models import ZoneCCommit, ZoneCFile
from .physical import check_physical
from .usecases import _require_zone_c_project, _resolve_git_adapter
from .validator import load_strict_yaml, validate_zone_c_document


def _not_found():
    return AppError(status_code=404, code="MAPPING_NOT_FOUND", message="未找到该版本的映射资产")


def _current_files(session: Session, project_id: str) -> dict[str, ZoneCFile]:
    return {
        row.file_path: row
        for row in session.scalars(
            select(ZoneCFile)
            .where(ZoneCFile.project_id == project_id)
            .order_by(ZoneCFile.file_path)
        )
    }


def _review_baselines(
    session: Session,
    project_id: str,
    tables: dict[str, ZoneBTableSnapshot],
    items: dict[str, MappingAsset],
    *,
    current_tree: bool,
) -> dict[str, ZoneBTableSnapshot]:
    """Use the mapping revision's frozen B1. Imported files have only first-seen evidence.

    This comparison is for S06 review. S07 separately owns the active release pointer.
    """
    if not tables:
        return {}
    revision = DistillationRevision
    table = ZoneBTableSnapshot
    frozen = {}
    if current_tree:
        frozen = dict(
            session.execute(
                select(ZoneCFile.file_path, revision.b_snapshot_ref)
                .join(
                    ZoneCCommit,
                    (ZoneCCommit.commit_sha == ZoneCFile.commit_sha)
                    & (ZoneCCommit.project_id == ZoneCFile.project_id)
                    & (ZoneCCommit.file_path == ZoneCFile.file_path),
                )
                .join(
                    revision,
                    (revision.proposal_id == ZoneCCommit.proposal_id)
                    & (revision.project_id == ZoneCCommit.project_id)
                    & (revision.revision == ZoneCCommit.revision),
                )
                .where(ZoneCFile.project_id == project_id, ZoneCFile.layer == "mapping")
            ).all()
        )
    baselines = {
        a.table_ref: frozen.get(a.file_path) for a in items.values() if a.kind == "dataset"
    }
    imported = [fqn for fqn in tables if baselines.get(fqn) in (None, "b_snap_empty")]
    first = (
        select(
            table.snapshot_table_id,
            func.row_number()
            .over(
                partition_by=table.table_fqn,
                order_by=(DtbPullBatch.created_at, DtbPullBatch.batch_id),
            )
            .label("position"),
        )
        .join(DtbPullBatch, DtbPullBatch.batch_id == table.batch_id)
        .where(
            table.project_id == project_id,
            DtbPullBatch.project_id == project_id,
            DtbPullBatch.status == "succeeded",
            table.table_fqn.in_(imported),
        )
        .subquery()
    )
    rows = session.scalars(
        select(table).where(
            table.project_id == project_id,
            table.table_fqn.in_(tables.keys()),
            (
                tuple_(table.table_fqn, table.batch_id).in_(
                    [(f, b) for f, b in baselines.items() if b and f not in imported]
                )
            )
            | table.snapshot_table_id.in_(
                select(first.c.snapshot_table_id).where(first.c.position == 1)
            ),
        )
    )
    return {row.table_fqn: row for row in rows}


def analyze(
    session: Session,
    project: Project,
    docs: dict[str, dict[str, Any]],
    batch_id: str | None,
    *,
    include_yaml: bool = True,
    current_tree: bool = True,
    reviewing: set[str] | None = None,
) -> dict[str, MappingAsset]:
    items = build_assets(docs, include_yaml=include_yaml)
    tables = {}
    previous = {}
    if batch_id and project.project_type == "warehouse":
        fqns = {a.table_ref for a in items.values() if a.kind == "dataset"}
        query = select(ZoneBTableSnapshot).where(
            ZoneBTableSnapshot.project_id == project.project_id,
            ZoneBTableSnapshot.table_fqn.in_(fqns),
        )
        by_batch = ZoneBTableSnapshot.batch_id
        tables = {t.table_fqn: t for t in session.scalars(query.where(by_batch == batch_id))}
        previous = _review_baselines(
            session, project.project_id, tables, items, current_tree=current_tree
        )
    if project.project_type == "warehouse":
        if batch_id:
            batch = session.get(DtbPullBatch, batch_id)

            def verify_join(item):
                item.join_scope = scope(batch, item, items)
                try:
                    digest = item.payload.get("quality_report_sha256")
                    if not digest:
                        side = "两侧" if item.payload["cardinality"] == "OneToOne" else "右侧"
                        raise ValueError(f"B1 缺少{side}关联键唯一性证明，待核验")
                    report = report_for(session, item.join_scope, digest)
                    if reviewing and item.ref in reviewing:
                        item.join_proof = dict(report, report_sha256=digest)
                    else:
                        item.join_proof = approved_proof(session, item, report)
                    item.sql_eligible = True
                except ValueError as exc:
                    item.status = "unverified"
                    item.issues.append(str(exc))

            check_physical(items, tables, previous, verify_join=verify_join if batch else None)
        else:
            for item in items.values():
                if item.kind == "rule":
                    continue
                item.status = "unverified"
                item.issues.append("暂无成功的 B1 快照")
    link_dependencies(items, include_impact=include_yaml)
    return items


def read_ledger(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    batch_id: str | None,
    commit_sha: str | None,
    entity_ref: str | None,
    git_root: Path | None,
) -> MappingLedger:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        if project.project_type != "warehouse":
            raise AppError(
                status_code=422, code="PROJECT_NO_WAREHOUSE_ZONE", message="纯知识项目没有物理映射"
            )
        head = project.git_head or "empty_tree"
        target = commit_sha or head
        latest = _resolve_target_succeeded_batch(session, project_id, None)
        batch = (
            _resolve_target_succeeded_batch(session, project_id, batch_id) if batch_id else latest
        )
        if target == head:
            raw = {k: v.yaml_content for k, v in _current_files(session, project_id).items()}
        else:
            known = session.scalar(
                select(ZoneCCommit.commit_sha).where(
                    ZoneCCommit.project_id == project_id, ZoneCCommit.commit_sha == target
                )
            )
            if not known:
                raise _not_found()
            raw = _resolve_git_adapter(engine, project, zone_c_git_root=git_root).read_tree(known)
        docs = {path: load_strict_yaml(text) for path, text in raw.items()}
        version = batch.batch_id if batch else None
        items = analyze(
            session, project, docs, version, current_tree=target == head and batch == latest
        )
        if (
            entity_ref
            and entity_ref not in items
            and entity_ref not in {"template:mapping", "template:ontology", "template:semantic"}
        ):
            raise _not_found()
        historical = target != head or batch != latest
        if historical or project.status != "active" or not batch:
            for item in items.values():
                item.sql_eligible = False
        return MappingLedger(
            project_id=project_id,
            commit_sha=target,
            batch_id=version,
            read_only=historical or project.status != "active" or not batch,
            items=list(items.values()),
            impact_refs=impact_refs(items, entity_ref) if entity_ref else [],
        )


def require_mapping_versions(
    session: Session, project: Project, batch_id: str | None, commit_sha: str | None
) -> None:
    if project.project_type != "warehouse":
        raise AppError(
            status_code=422, code="PROJECT_NO_WAREHOUSE_ZONE", message="纯知识项目没有物理映射"
        )
    batch = _resolve_target_succeeded_batch(session, project.project_id, None)
    if not batch or batch.batch_id != batch_id or (project.git_head or "empty_tree") != commit_sha:
        raise AppError(
            status_code=409,
            code="MAPPING_VERSION_STALE",
            message="映射版本或 B1 快照已变化，请刷新后重新核对",
        )


def _invalid(message: str) -> AppError:
    return AppError(status_code=422, code="MAPPING_INVALID_CHANGE", message=message)


def preview_change(
    engine: Engine, project_id: str, change: MappingChange, *, actor: SessionData
) -> MappingPreview:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with create_session_factory(engine)() as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        require_mapping_versions(session, project, change.batch_id, change.commit_sha)
        files = _current_files(session, project_id)
        docs = {k: load_strict_yaml(v.yaml_content) for k, v in files.items()}
        assets = analyze(session, project, docs, change.batch_id, include_yaml=False)
        field = assets.get(f"field:{change.dataset}.{change.field}")
        if not field:
            raise _invalid("请选择已声明的逻辑字段")
        path = field.file_path
        doc = deepcopy(docs[path])
        if change.action == "remap":
            if (
                not change.column
                or change.column not in field.columns
                or change.column == field.column
            ):
                raise _invalid("请从来源表的 B1 列中选择不同的物理列")
            ds = next(ds for ds in doc["datasets"] if ds["name"] == change.dataset)
            ds["fields"][change.field]["column"] = change.column
            ref = field.ref
        else:
            concept = assets.get(change.concept_ref or "")
            if not concept or concept.kind != "concept":
                raise _invalid("请选择当前版本中的概念")
            key_input = f"{change.dataset}:{concept.ref}"
            if change.role_alias and change.role_alias != "default":
                key_input += f":{change.role_alias}"
            key = hashlib.sha256(key_input.encode()).hexdigest()[:20]
            ref = f"binding:manual__b{key}"
            binding = {
                "ref": ref,
                "concept_ref": concept.ref,
                "dataset": change.dataset,
                "field": change.field,
            }
            if change.role_alias:
                binding["role_alias"] = change.role_alias
            if concept.payload["concept_type"] == "EntityType":
                binding["composite_keys"] = change.composite_keys or [change.field]
            if change.filter_predicate and change.filter_predicate.strip():
                binding["filter_predicate"] = change.filter_predicate.strip()
            doc.setdefault("concept_mappings", []).append(binding)
        validation = validate_zone_c_document(
            file_path=path, structured_doc=doc, project_type=project.project_type, peer_docs=docs
        )
        if not validation.valid or validation.normalized_yaml is None:
            issue = validation.issues[0]
            raise AppError(
                status_code=422, code=issue.code, message=f"{issue.path} · {issue.message}"
            )
        proposed = analyze(
            session, project, {**docs, path: doc}, change.batch_id, include_yaml=False
        )
        validate_mapping_delta(assets, proposed, ref)
        return MappingPreview(
            file_path=path,
            base_commit=files[path].commit_sha,
            yaml_content=validation.normalized_yaml,
            impact_refs=impact_refs(proposed, ref),
        )


def validate_mapping_delta(
    before: dict[str, MappingAsset], after: dict[str, MappingAsset], ref: str
) -> None:
    target = after[ref]
    if target.status != "valid":
        raise _invalid("、".join(target.issues) or "该物理映射尚未通过 B1 核验")
    for key in sorted(impact_refs(after, ref), key=lambda k: ref not in after[k].sources):
        item = after[key]
        if item.status in {"incompatible", "dangling"} and (
            key not in before
            or before[key].status != item.status
            or before[key].issues != item.issues
        ):
            raise _invalid(f"{item.name} · {'、'.join(item.issues)}")


def validate_ledger_draft(
    session: Session, project: Project, batch_id: str, path: str, doc: dict[str, Any]
) -> None:
    """Recheck a single ledger edit against the frozen source, including unchanged metrics."""
    docs = {
        k: load_strict_yaml(v.yaml_content)
        for k, v in _current_files(session, project.project_id).items()
    }
    if path not in docs or doc.get("layer") != "mapping":
        raise _invalid("映射台账仅支持修改现有映射文件")
    before = analyze(session, project, docs, batch_id, include_yaml=False)
    after = analyze(session, project, {**docs, path: doc}, batch_id, include_yaml=False)
    changes = [
        item
        for key, item in after.items()
        if item.kind in {"field", "binding"}
        and (key not in before or item.payload != before[key].payload)
    ]
    if len(changes) != 1:
        raise _invalid("请逐项预览映射变更")
    target = changes[0]
    expected = deepcopy(docs[path])
    if target.kind == "binding" and target.ref not in before:
        expected.setdefault("concept_mappings", []).append(target.payload)
    elif target.kind == "field" and target.ref in before:
        ds = next(d for d in expected["datasets"] if d["name"] == target.dataset)
        ds["fields"][target.field]["column"] = target.column
    if doc != expected:
        raise _invalid("草稿包含额外变更，请重新预览")
    validate_mapping_delta(before, after, target.ref)
