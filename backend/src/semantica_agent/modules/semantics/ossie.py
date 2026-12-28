"""Filter a sealed native Ossie tree without reconstructing documents from graph nodes."""

from collections import defaultdict
from copy import deepcopy
from hashlib import sha256
from io import BytesIO
from typing import Literal
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import yaml
from pydantic import BaseModel

from semantica_agent._vendor.ossie.validation import validate
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import database_session
from semantica_agent.modules.builds.views import ReleaseView
from semantica_agent.modules.projects.models import Project

from . import native
from .dependencies import downstream, index_dependencies
from .mapping_types import build_assets
from .usecases import (
    _engine_cache_key,
    _manifest_digest,
    _resolve_git_adapter,
    _SnapshotCache,
)
from .validator import StrictYamlError, load_zone_c

_OSSIE_TREE_CACHE: _SnapshotCache[tuple[object, ...], dict[str, dict]] = _SnapshotCache(
    maxsize=64, ttl_seconds=300.0
)
_OSSIE_EXPORT_CACHE: _SnapshotCache[tuple[object, ...], tuple["OssieReport", bytes]] = (
    _SnapshotCache(maxsize=64, ttl_seconds=300.0)
)

Scope = Literal["bundle", "ontology", "semantic", "mapping"]
SCOPES = {
    "bundle": "全部可移植的本体、语义模型和映射",
    "ontology": "仅本体，不随附语义模型和映射",
    "semantic": "仅语义模型，不随附本体和映射",
    "mapping": "仅保留可移植映射，并随附所引用的本体和语义模型",
}


class OssieIssue(BaseModel):
    ref: str
    reason: str


class OssieFile(BaseModel):
    file_path: str
    sha256: str


class OssieTopic(BaseModel):
    ref: str
    display_name: str
    file_path: str


class OssieReport(BaseModel):
    project_id: str
    release_id: str
    c_commit: str
    b_version: str
    scope_hash: str
    scope: list[str]
    export_scope: Scope
    scope_description: str
    files: list[OssieFile]
    unattached_topics: list[OssieTopic]
    target_version: str
    validator: str
    concepts: int
    bindings: int
    datasets: int
    fields: int
    metrics: int
    relationships: int
    issues: list[OssieIssue]
    compatible: bool


def _invalid():
    return AppError.conflict("OSSIE_MODEL_INVALID", "发布文件、引用或 Ossie 校验不通过")


def _published_tree(engine, settings, view, *, project=None):
    manifest = view.manifest
    commit = manifest["c_commit"]
    if project is None:
        with database_session(engine) as session:
            project = session.get(Project, view.project_id)
    git_url = (project.git_repo_url if project else "") or ""
    repo = _resolve_git_adapter(
        engine,
        project,
        zone_c_git_root=settings.resolved_zone_c_git_root,
    )
    tree_key = (
        _engine_cache_key(engine),
        str(settings.resolved_zone_c_git_root or ""),
        git_url,
        view.project_id,
        commit,
        _manifest_digest(manifest.get("c_file_sha256", {})),
    )
    cached_docs = _OSSIE_TREE_CACHE.get(tree_key)
    if cached_docs is not None:
        return deepcopy(cached_docs)
    try:
        raw = {} if commit == "empty_tree" else repo.read_tree(commit)
        if {p: sha256(text.encode()).hexdigest() for p, text in raw.items()} != manifest.get(
            "c_file_sha256", {}
        ):
            raise ValueError("release digest mismatch")
        docs = {p: load_zone_c(p, text) for p, text in raw.items()}
    except (AppError, OSError, ValueError, StrictYamlError) as exc:
        raise AppError.unavailable("RELEASE_UNAVAILABLE", "无法核验固定发布文件") from exc
    if next(native.validate_tree(docs, "warehouse"), None):
        raise _invalid()
    _OSSIE_TREE_CACHE.set(tree_key, deepcopy(docs))
    return docs


_CONSTRAINTS = {
    "filter_predicate": "绑定过滤",
    "composite_keys": "复合键顺序",
    "required_filters": "必选过滤条件",
    "dimension_roles": "分组角色",
    "metric_variants": "口径变体",
    "supported_dimensions": "允许维度",
    "unsupported_dimensions": "排除维度",
    "unit": "单位",
    "partition_alignment": "分区对齐",
    "blocked_dialects": "方言表达式无法核验",
}
_EXTENSIONS = {
    "pending_metric": "待绑定指标仅供解释",
    "rule": "业务规则扩展",
    "scenario": "场景扩展",
    "segment": "独立切片 segments 及其筛选条件",
}


def _losses(items, manifest):
    nodes = {n["id"]: n for n in manifest["graph"] if n["zone"] == "C"}
    losses = defaultdict(list)
    for ref, item in items.items():
        kind, payload = item.kind, item.payload
        if kind == "knowledge":
            continue  # Background references never grant or revoke execution rights.
        node = nodes.get(ref)
        if not node or ref in manifest["quarantine"]:
            losses[ref].append("当前不可见、已隔离或已禁用")
        if kind in _EXTENSIONS:
            losses[ref].append(_EXTENSIONS[kind])
            continue
        if kind in {"dataset", "field", "metric", "binding", "join"}:
            evidence = manifest["evidence"].get(ref, {})
            if not (
                node
                and node.get("sql_eligible")
                and evidence.get("sql_eligible")
                and evidence.get("status") == "valid"
            ):
                losses[ref].append("缺少有效的执行核验")
        for key, label in _CONSTRAINTS.items():
            if payload.get(key):
                losses[ref].append(f"无法等价保留{label}（{key}）")
        if kind == "concept":
            for rel in payload.get("relations", []):
                if rel.get("type") == "mutually-exclusive":
                    losses[ref].append("无法等价保留互斥关系（mutually-exclusive）")
                    if target := rel.get("target"):
                        losses[target].append("无法等价保留互斥关系（mutually-exclusive）")
        if kind == "binding" and payload.get("role_alias", "default") != "default":
            losses[ref].append("无法保留角色别名（role_alias）")
        if kind == "join":
            if not payload["is_default_join"]:
                losses[ref].append("非默认关联（is_default_join）")
            proof = manifest.get("join_proofs", {}).get(ref)
            if not proof or proof.get("report_sha256") != payload.get("quality_report_sha256"):
                losses[ref].append("关联证明缺失或失效（join_proofs）")
    index_dependencies(items)
    excluded = downstream(items, losses)
    # A dataset with no surviving field cannot be represented, even without a grain.
    for ref, item in items.items():
        if (
            item.kind == "dataset"
            and ref not in excluded
            and all(f"field:{item.dataset}.{key}" in excluded for key in item.payload["fields"])
        ):
            losses[ref].append("没有可导出的字段")
    excluded = downstream(items, losses)
    for ref in sorted(excluded):
        if ref not in losses:
            losses[ref].append(
                "依赖已排除：" + "、".join(sorted(excluded.intersection(items[ref].sources)))
            )
    return losses


def _extension(obj):
    return obj["nonportable_extensions"][0]["data"]


def _filter_members(owner, key, losses):
    kept = [m for m in owner.get(key, []) if _extension(m)["ref"] not in losses]
    if kept:
        owner[key] = kept
        for member in kept:
            _extension(member).pop("knowledge_refs", None)
    else:
        owner.pop(key, None)


def _filter_model(doc, losses):
    model = doc["name"]
    kept = []
    for ds in doc["datasets"]:
        name = model + "." + ds["name"]
        if "dataset:" + name in losses:
            continue
        ds["fields"] = [f for f in ds["fields"] if f"field:{name}.{f['name']}" not in losses]
        _filter_members(ds, "metrics", losses)
        kept.append(ds)
    doc["datasets"] = kept
    _filter_members(doc, "metrics", losses)
    _filter_members(doc, "relationships", losses)
    return bool(kept)


def _filter_mapping(doc, concepts, losses):
    ontology = doc["ontology_ref"]["name"]
    model = doc["semantic_model_ref"]["name"]
    ref = f"mapping:{ontology}.{model}"
    root = _extension(doc)
    root.pop("segments", None)
    bindings = root["bindings"] = [b for b in root.get("bindings", []) if b["ref"] not in losses]
    if not bindings:
        losses[ref].append("没有可等价导出的绑定")
        return False
    targets = {(b["concept_ref"], tuple(b["fields"])) for b in bindings}
    kept = []
    for cm in doc["concept_mappings"]:
        concept = concepts[ontology, cm["concept"]]
        objects = []
        for obj in cm["object_mappings"]:
            fields = tuple(r["expression"] for r in obj.get("referent_mappings", [])) or (
                obj["expression"],
            )
            if (concept, fields) in targets:
                objects.append(obj)
        if objects:
            kept.append(dict(cm, object_mappings=objects))
    doc["concept_mappings"] = kept
    return True


def _select(docs, items, losses, scope):
    concepts = {
        (i.payload["ontology"], i.payload["concept"]): r
        for r, i in items.items()
        if i.kind == "concept"
    }
    selected = {}
    required = set()
    for path, doc in docs.items():
        layer = native.LAYERS[path.split("/")[0]]
        if layer == "knowledge" or scope not in ("bundle", "mapping", layer):
            continue
        if layer == "ontology":
            doc.pop("annotations", None)
            doc["ontology"] = [
                c for c in doc["ontology"] if native.ontology_data(c)["ref"] not in losses
            ]
            for c in doc["ontology"]:
                native.ontology_data(c).pop("knowledge_refs", None)
            if not doc["ontology"]:
                continue
        elif layer == "semantic":
            if not _filter_model(doc, losses):
                continue
        else:
            if not _filter_mapping(doc, concepts, losses):
                continue
            required.update(
                (key, doc[key + "_ref"]["name"]) for key in ("ontology", "semantic_model")
            )
        selected[path] = doc
    if scope == "mapping":
        selected = {
            p: d
            for p, d in selected.items()
            if "concept_mappings" in d
            or ("ontology" if "ontology" in d else "semantic_model", d["name"]) in required
        }
    # Re-run name, identifier path, dataset.field and formula resolution over the
    # exact surviving members. Upstream skips mapping targets without an iri.
    if next(native.validate_tree(selected, "warehouse"), None):
        raise _invalid()
    return selected


def _portable(node):
    if isinstance(node, dict):
        return {
            k: _portable(v)
            for k, v in node.items()
            if k
            not in {"annotations", "nonportable_extensions", "nonportable_dialects", "ai_context"}
        }
    if isinstance(node, list):
        return [_portable(v) for v in node]
    return node


def _serialize(path, doc):
    model = _portable(doc)
    content = yaml.safe_dump(model, allow_unicode=True, sort_keys=False).encode()
    loaded = yaml.safe_load(content)
    validator = native.validators()[native.LAYERS[path.split("/")[0]]]
    if loaded != model or not validator.is_valid(loaded):
        raise _invalid()
    diagnostics = validate.validate_document(loaded, validator.schema)
    if any(not isinstance(d, validate.ValidationWarning) for d in diagnostics):
        raise _invalid()
    return content


def export(engine, settings, view: ReleaseView, scope: Scope):
    try:
        native.validators()
        if (
            not validate.SQLGLOT_AVAILABLE
            or validate.SQLGLOT_TOO_OLD
            or validate.VERSION != "0.3.0.dev0"
        ):
            raise RuntimeError("incompatible validator")
    except (RuntimeError, OSError, ValueError) as exc:
        raise AppError.unavailable("OSSIE_VALIDATOR_UNAVAILABLE", "目标校验器不可用") from exc
    manifest = view.manifest
    with database_session(engine) as session:
        project = session.get(Project, view.project_id)
    git_url = (project.git_repo_url if project else "") or ""
    export_key = (
        _engine_cache_key(engine),
        str(settings.resolved_zone_c_git_root or ""),
        git_url,
        view.project_id,
        view.release_id,
        manifest["c_commit"],
        _manifest_digest(manifest),
        scope,
    )
    cached_export = _OSSIE_EXPORT_CACHE.get(export_key)
    if cached_export is not None:
        cached_report, cached_zip = cached_export
        return cached_report.model_copy(deep=True), cached_zip
    docs = _published_tree(engine, settings, view, project=project)
    items = build_assets(docs, include_yaml=False)
    losses = _losses(items, manifest)
    selected = _select(docs, items, losses, scope)
    contents = {p: _serialize(p, d) for p, d in sorted(selected.items())}
    datasets = [ds for d in selected.values() for ds in d.get("datasets", [])]
    report = OssieReport(
        project_id=view.project_id,
        release_id=view.release_id,
        c_commit=manifest["c_commit"],
        b_version=manifest["b_version"],
        scope_hash=manifest["scope_hash"],
        scope=manifest["scope"],
        export_scope=scope,
        scope_description=SCOPES[scope],
        files=[
            OssieFile(file_path=p, sha256=sha256(raw).hexdigest()) for p, raw in contents.items()
        ],
        unattached_topics=[
            OssieTopic(ref=n["id"], display_name=n["name"], file_path=n["file_path"])
            for n in manifest["graph"]
            if n["zone"] == "C"
            and n["kind"] == "knowledge"
            and n["id"] in manifest.get("topics", {})
            and n["id"] not in manifest["quarantine"]
        ],
        target_version=validate.VERSION,
        validator=f"apache/ossie@{native.REVISION} validation/validate.py",
        concepts=sum(len(d.get("ontology", [])) for d in selected.values()),
        bindings=sum(
            len(cm["object_mappings"])
            for d in selected.values()
            for cm in d.get("concept_mappings", [])
        ),
        datasets=len(datasets),
        fields=sum(len(ds["fields"]) for ds in datasets),
        metrics=sum(len(d.get("metrics", [])) for d in [*selected.values(), *datasets]),
        relationships=sum(len(d.get("relationships", [])) for d in selected.values()),
        issues=[
            OssieIssue(ref=ref, reason=reason) for ref in sorted(losses) for reason in losses[ref]
        ],
        compatible=bool(contents),
    )
    contents["report.json"] = report.model_dump_json(indent=2).encode()
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for path, content in contents.items():
            archive.writestr(ZipInfo(path), content, compress_type=ZIP_DEFLATED)
    payload = buffer.getvalue()
    _OSSIE_EXPORT_CACHE.set(export_key, (report.model_copy(deep=True), payload))
    return report, payload
