"""Read fixed Zone C and B1 versions together and prepare review-only edits."""

import json
from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, select, tuple_
from sqlalchemy.orm import Session

from semantica_agent.core.envelope import page_count
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import read_snapshot
from semantica_agent.modules.builds.visibility import clean_links, visible_commit_topics
from semantica_agent.modules.distillation.models import DistillationDecision, DistillationRevision
from semantica_agent.modules.iam.authz import require_permission
from semantica_agent.modules.iam.usecases import SessionData
from semantica_agent.modules.projects.models import Project
from semantica_agent.modules.warehouse.delivery import latest_delivered_batch
from semantica_agent.modules.warehouse.grain import load_grain_declarations, resolve_grain_proof
from semantica_agent.modules.warehouse.models import DtbPullBatch, ZoneBTableSnapshot
from semantica_agent.modules.warehouse.usecases import _resolve_target_succeeded_batch

from .baselines import current_files as _current_files
from .baselines import load_documents, parse_file
from .dependencies import impact_refs, link_dependencies
from .join_proofs import approved_proof, prefetch_join_approvals, report_for, scope
from .mapping_types import MappingAsset, MappingChange, MappingLedger, MappingPreview, build_assets
from .models import ZoneCCommit, ZoneCFile
from .physical import check_physical
from .usecases import (
    _engine_cache_key,
    _require_zone_c_project,
    _resolve_git_adapter,
    _SnapshotCache,
)
from .validator import load_zone_c, render_canonical_yaml, validate_zone_c_document

_LEDGER_TREE_CACHE: _SnapshotCache[tuple[object, ...], dict[str, str]] = _SnapshotCache(
    maxsize=64, ttl_seconds=300.0
)


class PaginatedMappingLedger(MappingLedger):
    """Paginated MappingLedger preserving full-ledger compatibility when unpaginated."""

    page: int
    page_size: int
    total: int
    total_pages: int


def _not_found():
    return AppError.not_found("MAPPING_NOT_FOUND", "未找到该版本的映射资产")


def _review_baselines(
    session: Session,
    project_id: str,
    tables: dict[str, ZoneBTableSnapshot],
    items: dict[str, MappingAsset],
    *,
    current_tree: bool,
) -> dict[str, ZoneBTableSnapshot]:
    """Use the semantic model revision's frozen B1. Imported files have only first-seen evidence.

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
                .where(ZoneCFile.project_id == project_id, ZoneCFile.layer == "semantic")
            ).all()
        )
    # The same physical table can have independent approvals in different models.
    baselines = {
        ds.ref: (ds.table_ref, frozen.get(ds.file_path))
        for ds in items.values()
        if ds.kind == "dataset" and ds.table_ref in tables
    }
    imported = {name for name, batch in baselines.values() if batch in (None, "b_snap_empty")}
    approved = {key for key in baselines.values() if key[1] not in (None, "b_snap_empty")}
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
            DtbPullBatch.snapshot_status == "imported",
            table.table_fqn.in_(imported),
        )
        .subquery()
    )
    # Mark first-seen rows explicitly: one table may need both a frozen and an
    # imported baseline. Never let a missing frozen row inherit another approval.
    rows = session.execute(
        select(table, first.c.position)
        .outerjoin(first, first.c.snapshot_table_id == table.snapshot_table_id)
        .where(
            table.project_id == project_id,
            tuple_(table.table_fqn, table.batch_id).in_(approved) | (first.c.position == 1),
        )
    )
    snapshots = {}
    for row, position in rows:
        snapshots[row.table_fqn, row.batch_id] = row
        if position == 1:
            snapshots[row.table_fqn, None] = row
            snapshots[row.table_fqn, "b_snap_empty"] = row
    return {ref: snapshots[key] for ref, key in baselines.items() if key in snapshots}


def analyze(
    session: Session,
    project: Project,
    docs: dict[str, dict[str, Any]],
    batch_id: str | None,
    *,
    include_yaml: bool = True,
    include_impact: bool | None = None,
    current_tree: bool = True,
    reviewing: set[str] | None = None,
    grain_proofs=None,
    actor_user_id=None,
    grain_permission="distill:manage",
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
            joins_with_digest = [
                i
                for i in items.values()
                if i.kind == "join" and i.payload.get("quality_report_sha256")
            ]
            latest_join_batch = None
            revoked_digests: set[str] = set()
            approved_by_path: dict[
                str, list[tuple[ZoneCCommit, DistillationRevision, DistillationDecision]]
            ] = defaultdict(list)
            if batch and joins_with_digest:
                latest_join_batch = latest_delivered_batch(session, project.project_id)
                digests = {i.payload["quality_report_sha256"] for i in joins_with_digest}
                revoked_digests = set(
                    session.scalars(
                        select(DistillationDecision.evidence_sha256).where(
                            DistillationDecision.project_id == project.project_id,
                            DistillationDecision.action == "revoke_join",
                            DistillationDecision.evidence_sha256.in_(digests),
                        )
                    )
                )
                need_approval_paths = {
                    i.file_path for i in joins_with_digest if not (reviewing and i.ref in reviewing)
                }
                approved_by_path = prefetch_join_approvals(
                    session, project.project_id, batch_id, need_approval_paths
                )

            def verify_join(item):
                item.join_scope = scope(batch, item, items)
                try:
                    digest = item.payload.get("quality_report_sha256")
                    if not digest:
                        side = "两侧" if item.payload["cardinality"] == "OneToOne" else "右侧"
                        raise ValueError(f"B1 缺少{side}关联键唯一性证明，待核验")
                    report = report_for(
                        session,
                        item.join_scope,
                        digest,
                        latest_batch=latest_join_batch,
                        revoked_digests=revoked_digests,
                    )
                    if reviewing and item.ref in reviewing:
                        item.join_proof = dict(report, report_sha256=digest)
                    else:
                        item.join_proof = approved_proof(
                            session, item, report, prefetched_rows=approved_by_path
                        )
                    item.sql_eligible = True
                except ValueError as exc:
                    item.status = "unverified"
                    item.issues.append(str(exc))

            proofs = {} if grain_proofs is None else grain_proofs
            if batch and batch.project_id == project.project_id:
                candidates = {}
                modeled = {item.table_ref for item in items.values() if item.kind == "dataset"}
                for name, table in tables.items():
                    if name not in modeled:
                        continue
                    try:
                        candidates[name] = json.loads(table.grain_candidates_json)
                    except (TypeError, ValueError):
                        # Leave invalid B1 data to the physical schema validator.
                        continue
                declarations = load_grain_declarations(
                    session,
                    project.project_id,
                    batch_id,
                    batch.scope_hash,
                    [n for n, raw in candidates.items() if raw == []],
                    actor_user_id=actor_user_id,
                    permission=grain_permission,
                )
                for name, raw in candidates.items():
                    table = tables[name]
                    proof = resolve_grain_proof(
                        session,
                        project_id=project.project_id,
                        batch_id=batch_id,
                        table_fqn=name,
                        scope_hash=batch.scope_hash,
                        schema_core_hash=table.schema_core_hash,
                        raw_grain_candidates=raw,
                        declarations=declarations,
                    )
                    if proof:
                        proofs[name] = proof
            check_physical(
                items,
                tables,
                previous,
                grain_proofs=proofs,
                verify_join=verify_join if batch else None,
            )
        else:
            for item in items.values():
                if item.kind in {"rule", "knowledge"}:
                    continue
                item.status = "unverified"
                item.issues.append("暂无成功的 B1 快照")
    link_dependencies(
        items, include_impact=include_yaml if include_impact is None else include_impact
    )
    return items


def require_promotions(
    session, project, files, batch_id, impact, *, revision=None, actor_user_id, grain_permission
):
    if not (promotions := impact.get("promotions")):
        return
    docs = load_documents(_current_files(session, project.project_id).values())
    for f in files:
        path = f["file_path"]
        if f["operation"] == "delete":
            docs.pop(path, None)
        else:
            docs[path] = load_zone_c(path, f["yaml_content"])
    items = analyze(
        session,
        project,
        docs,
        batch_id,
        include_yaml=False,
        current_tree=False,
        actor_user_id=actor_user_id,
        grain_permission=grain_permission,
        reviewing={change["ref"] for change in impact["changed_keys"] if change["kind"] == "join"},
    )
    from ..builds.policy import baseline
    from ..builds.usecases import current_id
    from .promotions import promotion_verified

    # The ledger's read-only physical eligibility probe accepts a list of existing refs.
    if isinstance(promotions, list) and not files and revision is None:
        if not all(items[ref].sql_eligible for ref in promotions):
            raise AppError.conflict("PROMOTION_UNVERIFIED", "缺少 B1 物理或映射证明")
        return
    if not isinstance(promotions, dict):
        raise AppError.conflict("PROMOTION_UNVERIFIED", "缺少转正原始定义")
    pid = project.project_id
    release = current_id(session, pid)
    view = baseline(session, pid, release) if release else None
    for ref, original in promotions.items():
        if not items[ref].sql_eligible or not promotion_verified(
            session, pid, ref, original, items[ref].payload, revision, view
        ):
            raise AppError.conflict(
                "PROMOTION_UNVERIFIED", f"{ref} 转正缺少物理资格、业务等价或上游证明"
            )


def read_ledger(
    engine: Engine,
    project_id: str,
    *,
    actor: SessionData,
    batch_id: str | None,
    commit_sha: str | None,
    entity_ref: str | None,
    git_root: Path | None,
    kind: str | None = None,
    page: int | None = None,
    page_size: int | None = None,
    include_yaml: bool = True,
) -> MappingLedger:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    is_paginated = page is not None or page_size is not None
    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=False)
        if project.project_type != "warehouse":
            raise AppError.invalid("PROJECT_NO_WAREHOUSE_ZONE", "纯知识项目没有物理映射")
        head = project.git_head or "empty_tree"
        target = commit_sha or head
        latest = _resolve_target_succeeded_batch(session, project_id, None)
        batch = (
            _resolve_target_succeeded_batch(session, project_id, batch_id) if batch_id else latest
        )
        if target == head:
            docs = load_documents(_current_files(session, project_id).values())
        else:
            known = session.scalar(
                select(ZoneCCommit.commit_sha).where(
                    ZoneCCommit.project_id == project_id, ZoneCCommit.commit_sha == target
                )
            )
            if not known:
                raise _not_found()
            tree_key = (
                _engine_cache_key(engine),
                str(git_root or ""),
                project.git_repo_url or "",
                project_id,
                known,
            )
            raw = _LEDGER_TREE_CACHE.get(tree_key)
            if raw is None:
                raw = _resolve_git_adapter(engine, project, zone_c_git_root=git_root).read_tree(
                    known
                )
                _LEDGER_TREE_CACHE.set(tree_key, dict(raw))
            docs = {path: parse_file(project_id, path, text) for path, text in raw.items()}
        version = batch.batch_id if batch else None
        items = analyze(
            session,
            project,
            docs,
            version,
            include_yaml=include_yaml and not is_paginated,
            include_impact=True,
            current_tree=target == head and batch == latest,
            actor_user_id=actor.user.user_id,
            grain_permission="knowledge:assets",
        )
        _, blocked, hidden = visible_commit_topics(session, project_id, target, items)
        for ref in hidden:
            items.pop(ref, None)
        for ref, reasons in blocked.items():
            if ref in items and items[ref].kind != "knowledge":
                items[ref].sql_eligible = False
                for reason in reasons:
                    if reason not in items[ref].issues:
                        items[ref].issues.append(reason)
        for asset in items.values():
            if hidden and asset.kind != "knowledge":
                clean_links(asset.payload, hidden)
                asset.sources = [ref for ref in asset.sources if ref not in hidden]
                asset.reverse_refs = [ref for ref in asset.reverse_refs if ref not in hidden]
                if include_yaml and not is_paginated:
                    asset.yaml_content = render_canonical_yaml(asset.payload)
        if (
            entity_ref
            and entity_ref not in items
            and entity_ref not in {"template:mapping", "template:ontology", "template:semantic"}
        ):
            raise _not_found()
        historical = target != head or batch != latest
        read_only = historical or project.status != "active" or not batch
        if read_only:
            for item in items.values():
                item.sql_eligible = False
        impacts_out = impact_refs(items, entity_ref) if entity_ref else []
        result_items = list(items.values())
        if kind:
            result_items = [item for item in result_items if item.kind == kind]
        if is_paginated:
            resolved_page = page or 1
            resolved_size = page_size or 50
            total = len(result_items)
            start = (resolved_page - 1) * resolved_size
            sliced = [] if start >= total else result_items[start : start + resolved_size]
            if include_yaml:
                for asset in sliced:
                    if not asset.yaml_content:
                        asset.yaml_content = (
                            asset.payload["markdown"]
                            if asset.kind == "knowledge"
                            else render_canonical_yaml(asset.payload)
                        )
            return PaginatedMappingLedger(
                project_id=project_id,
                commit_sha=target,
                batch_id=version,
                read_only=read_only,
                items=sliced,
                impact_refs=impacts_out,
                page=resolved_page,
                page_size=resolved_size,
                total=total,
                total_pages=page_count(total, resolved_size),
            )
        return MappingLedger(
            project_id=project_id,
            commit_sha=target,
            batch_id=version,
            read_only=read_only,
            items=result_items,
            impact_refs=impacts_out,
        )


def require_mapping_versions(
    session: Session, project: Project, batch_id: str | None, commit_sha: str | None
) -> None:
    if project.project_type != "warehouse":
        raise AppError.invalid("PROJECT_NO_WAREHOUSE_ZONE", "纯知识项目没有物理映射")
    batch = _resolve_target_succeeded_batch(session, project.project_id, None)
    if not batch or batch.batch_id != batch_id or (project.git_head or "empty_tree") != commit_sha:
        raise AppError.conflict(
            "MAPPING_VERSION_STALE", "映射版本或 B1 快照已变化，请刷新后重新核对"
        )


def _invalid(message: str) -> AppError:
    return AppError.invalid("MAPPING_INVALID_CHANGE", message)


def preview_change(
    engine: Engine, project_id: str, change: MappingChange, *, actor: SessionData
) -> MappingPreview:
    require_permission(actor, "knowledge:assets", project_id=project_id)
    with read_snapshot(engine) as session:
        project = _require_zone_c_project(session, project_id, require_writable=True)
        require_mapping_versions(session, project, change.batch_id, change.commit_sha)
        files = _current_files(session, project_id)
        docs = load_documents(files.values())
        assets = analyze(
            session,
            project,
            docs,
            change.batch_id,
            include_yaml=False,
            actor_user_id=actor.user.user_id,
            grain_permission="knowledge:assets",
        )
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
            remap_field(doc, change.dataset, change.field, change.column)
            ref = field.ref
        else:
            concept = assets.get(change.concept_ref)
            if not concept or concept.kind != "concept" or change.column:
                raise _invalid("请选择本项目已定义的概念和逻辑字段")
            model = change.dataset.split(".", 1)[0]
            mapping = assets.get(f"mapping:{concept.payload['ontology']}.{model}")
            if not mapping:
                raise _invalid("请先提交引用该本体和语义模型的独立 Mapping")
            path = mapping.file_path
            doc = deepcopy(docs[path])
            keys = change.composite_keys or [change.field]
            if keys[0] != change.field:
                raise _invalid("请选择标识关系中的首个逻辑字段")
            binding = _ledger_binding(
                concept.payload, change.dataset, keys, change.role_alias, change.filter_predicate
            )
            ref = binding["ref"]
            _append_binding(doc, concept.payload, binding)
        validation = validate_zone_c_document(
            file_path=path, structured_doc=doc, project_type=project.project_type, peer_docs=docs
        )
        if not validation.valid or validation.normalized_yaml is None:
            issue = validation.issues[0]
            raise AppError.invalid(issue.code, f"{issue.path} · {issue.message}")
        proposed = analyze(
            session,
            project,
            {**docs, path: doc},
            change.batch_id,
            include_yaml=False,
            actor_user_id=actor.user.user_id,
            grain_permission="knowledge:assets",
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


def _ledger_binding(concept, dataset, keys, role, predicate):
    ref = concept["ref"]
    identity = concept.get("identify_by", [])
    if len(keys) != max(1, len(identity)) or len(set(keys)) != len(keys):
        raise _invalid("须按标识关系顺序提供完整且不重复的逻辑字段")
    model, name = dataset.split(".", 1)
    fields = [f"{name}.{key}" for key in keys]
    token = sha256("\n".join([model, ref, *fields, role or "default"]).encode()).hexdigest()[:24]
    binding = dict(ref=f"binding:manual__b{token}", concept_ref=ref, fields=fields)
    if role:
        binding["role_alias"] = role
    if predicate:
        binding["filter_predicate"] = predicate
    if len(keys) > 1:
        binding["composite_keys"] = keys
    return binding


def _append_binding(mapping, concept, binding):
    bindings = mapping["nonportable_extensions"][0]["data"].setdefault("bindings", [])
    fields = binding["fields"]
    for existing in bindings:
        if (
            existing["concept_ref"] == binding["concept_ref"]
            and existing["fields"][0].split(".")[0] == fields[0].split(".")[0]
            and existing.get("role_alias", "default") == binding.get("role_alias", "default")
        ):
            raise AppError.invalid(
                "SEMANTIC_DUPLICATE_BINDING", "同一概念、数据集和角色只能绑定一次"
            )
    if len(fields) == 1:
        target = dict(expression=fields[0])
    else:
        target = dict(
            referent_mappings=[
                dict(relationship=name, expression=field)
                for name, field in zip(concept["identify_by"], fields, strict=True)
            ]
        )
    mapping.setdefault("concept_mappings", []).append(
        dict(concept=concept["concept"], object_mappings=[target])
    )
    bindings.append(binding)


def bind_concept(mapping, concept, logical):
    ref = concept["annotations"]["semantica"]["ref"]
    binding = ref.replace("concept:", "binding:", 1)
    _append_binding(mapping, concept, dict(ref=binding, concept_ref=ref, fields=[logical]))
    return binding


def remap_field(doc, dataset, field, column):
    ds = next(d for d in doc["datasets"] if doc["name"] + "." + d["name"] == dataset)
    target = next(f for f in ds["fields"] if f["name"] == field)
    target["expression"]["sql"] = column


def validate_ledger_draft(
    session: Session,
    project: Project,
    batch_id: str,
    path: str,
    doc: dict[str, Any],
    *,
    actor_user_id: str,
    grain_permission: str,
) -> None:
    """Recheck a single ledger edit against the frozen source, including unchanged metrics."""
    docs = load_documents(_current_files(session, project.project_id).values())
    if path not in docs or not path.startswith(("semantic_models/", "mappings/")):
        raise _invalid("映射台账仅支持修改现有映射文件")
    before = analyze(
        session,
        project,
        docs,
        batch_id,
        include_yaml=False,
        actor_user_id=actor_user_id,
        grain_permission=grain_permission,
    )
    after = analyze(
        session,
        project,
        {**docs, path: doc},
        batch_id,
        include_yaml=False,
        actor_user_id=actor_user_id,
        grain_permission=grain_permission,
    )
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
    if target.kind == "field" and target.ref in before:
        remap_field(expected, target.dataset, target.field, target.column)
    elif target.kind == "binding" and target.ref not in before:
        concept = before.get(target.payload["concept_ref"])
        if not concept:
            raise _invalid("请核对绑定概念和逻辑字段")
        data = target.payload
        binding = _ledger_binding(
            concept.payload,
            target.dataset,
            data.get("composite_keys") or [target.field],
            data.get("role_alias"),
            data.get("filter_predicate"),
        )
        # The author chooses the stable ref. Reconstruct both the standard target
        # and the root extension so no other model edits ride along with a binding.
        binding["ref"] = target.ref
        _append_binding(expected, concept.payload, binding)
    if doc != expected:
        raise _invalid("草稿包含额外变更，请重新预览")
    validate_mapping_delta(before, after, target.ref)
