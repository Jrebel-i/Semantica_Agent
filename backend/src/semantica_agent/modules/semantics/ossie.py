"""Translate the verified S07 read view into a portable Ossie core model."""

import hashlib
import json
from collections import Counter
from io import BytesIO
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import yaml
from pydantic import BaseModel

from semantica_agent.core.errors import AppError
from semantica_agent.modules.builds.views import ReleaseView


class OssieIssue(BaseModel):
    ref: str
    reason: str


class OssieReport(BaseModel):
    project_id: str
    release_id: str
    c_commit: str
    b_version: str
    scope_hash: str
    scope: list[str]
    model_sha256: str | None
    target_version: str
    validator: str
    datasets: int
    fields: int
    metrics: int
    relationships: int
    issues: list[OssieIssue]
    compatible: bool


REVISION = "f215e7758e62353d44f76c88f92343f33fbce4eb"


SCHEMA_SHA256 = "32f10006a1ecfe6024ac152c3eeac31828f5d289d41153a4e1348db5bbd1b4f4"


def validate_model(model: dict) -> bytes:
    """Validate the exact serialized output, including upstream logical scope checks."""
    from semantica_agent._vendor.ossie.validation import validate

    schema = Path(validate.__file__).parents[1] / "core-spec" / "ossie-schema.json"
    content = yaml.safe_dump(model, allow_unicode=True, sort_keys=False).encode()
    loaded = yaml.safe_load(content)
    try:
        raw = schema.read_bytes()
    except OSError as exc:
        raise AppError(
            status_code=503, code="OSSIE_VALIDATOR_UNAVAILABLE", message="校验规范不可读"
        ) from exc
    if (
        not validate.SQLGLOT_AVAILABLE
        or validate.VERSION != model["version"]
        or hashlib.sha256(raw).hexdigest() != SCHEMA_SHA256
    ):
        raise AppError(
            status_code=503, code="OSSIE_VALIDATOR_UNAVAILABLE", message="目标校验器不可用"
        )
    diagnostics = validate.validate_document(loaded, json.loads(raw))
    if loaded != model or any(not isinstance(d, validate.ValidationWarning) for d in diagnostics):
        raise AppError(
            status_code=409, code="OSSIE_MODEL_INVALID", message="当前模型未通过 Ossie 校验"
        )
    return content


METRIC_CONSTRAINTS = {
    "required_filters": "必选过滤条件",
    "dimension_roles": "分组角色",
    "unit": "单位",
    "supported_dimensions": "允许维度",
    "unsupported_dimensions": "排除维度",
    "metric_variants": "口径变体",
}


def _eligible_join(asset: dict) -> bool:
    return asset["sql_eligible"] and asset["payload"]["is_default_join"]


def _losses(manifest: dict, nodes: list[dict]) -> list[OssieIssue]:
    issues = []

    def note(ref, reason):
        issues.append(OssieIssue(ref=ref, reason=reason))

    if "scenario" in manifest.get("templates", {}):
        note("scenarios/", "业务场景清单仅用于管理，已排除")
    for node in nodes:
        ref = node["id"]
        if node["payload"].get("ai_context"):
            note(ref, "未导出 AI 上下文及示例")
        if node["kind"] == "rule":
            note(ref, "业务规则及例外无法在 Ossie 核心模型中表达，已排除")
        if "overrides" in node["payload"]:
            note(ref, "仅使用有效定义，覆盖目标与审核基准未导出")
        if node["kind"] == "concept":
            note(ref, "核心模型不包含本体概念及其关系")
        if node["kind"] == "dataset":
            note(ref, "粒度 grain 不等同于已证明的主键，未声明主键")
    for ref, item in sorted(manifest["evidence"].items()):
        data = item["payload"]
        if not item["sql_eligible"]:
            note(ref, "绑定或关联证明不足，已隔离")
        if ref.startswith("segment:"):
            note(ref, "筛选切片无法无损表示，已排除")
        if ref.startswith("binding:"):
            note(ref, "核心模型不包含概念绑定")
            for key in ("filter_predicate", "composite_keys", "role_alias"):
                if data.get(key):
                    note(ref, f"绑定约束 {key} 无法无损表示，已排除")
        if ref.startswith("join:") and not _eligible_join(item):
            for key in ("join_keys", "partition_alignment", "cardinality", "is_default_join"):
                if key in data:
                    note(ref, f"关联约束 {key} 未导出")
        if ref.startswith("metric:"):
            for key, label in METRIC_CONSTRAINTS.items():
                if key == "unit" and data.get("unit"):
                    note(ref, "指标单位 unit 无法无损表示，已排除")
                    continue
                for i, _ in enumerate(data.get(key, [])):
                    note(ref, f"{label} {key}[{i}] 无法无损表示，已排除")
    for ref in sorted(manifest["quarantine"].keys() - manifest["evidence"].keys()):
        note(ref, "发布版本已隔离此资产")
    return issues


def _add_metrics(model: dict, datasets: dict, nodes: list[dict], report: OssieReport) -> None:
    exported = set()
    metrics = [
        n
        for n in nodes
        if n["kind"] == "metric" and not any(n["payload"].get(key) for key in METRIC_CONSTRAINTS)
    ]
    names = Counter(
        (ds["name"], field["name"]) for ds in datasets.values() for field in ds["fields"]
    )
    names.update((n["payload"].get("dataset"), n["id"].split("__", 1)[1]) for n in metrics)
    for node in sorted(metrics, key=lambda n: n["payload"]["scope"] == "derived"):
        data = node["payload"]
        ref = node["id"]
        if not set(data.get("depends_on_metrics", [])) <= exported:
            report.issues.append(OssieIssue(ref=ref, reason="所依赖的指标未导出，已排除"))
            continue
        # Internal AGG(dataset.short_name) references the part after the domain.
        name = ref.split("__", 1)[1]
        if names[data.get("dataset"), name] > 1:
            report.issues.append(
                OssieIssue(ref=ref, reason=f"逻辑名称 {name} 与同作用域字段或指标冲突，已排除")
            )
            continue
        metric = {
            "name": name,
            **{
                key: data[key]
                for key in ("expression", "description", "display_name", "extended_metadata")
                if key in data
            },
        }
        target = datasets[data["dataset"]] if data["scope"] == "dataset" else model
        target.setdefault("metrics", []).append(metric)
        exported.add(ref)
    report.metrics = len(exported)


def _add_relationships(model: dict, nodes: list[dict], report: OssieReport) -> None:
    for node in nodes:
        if node["kind"] != "join" or not _eligible_join(node):
            continue
        data = node["payload"]
        pairs = list(data["join_keys"])
        if data.get("partition_alignment"):
            pairs.append(data["partition_alignment"])
        relationship = {
            "name": node["id"].removeprefix("join:"),
            "from": data["from"],
            "to": data["to"],
            "cardinality": data["cardinality"],
            "from_columns": [p["from"] for p in pairs],
            "to_columns": [p["to"] for p in pairs],
        }
        model.setdefault("relationships", []).append(relationship)
        report.relationships += 1


def convert(view: ReleaseView) -> tuple[OssieReport, bytes | None]:
    manifest = view.manifest
    nodes = [node for node in manifest["graph"] if node["zone"] == "C"]
    datasets = {}
    for node in nodes:
        if node["kind"] == "dataset":
            data = node["payload"]
            name = data["name"]
            datasets[name] = {"name": name, "source": data["table_ref"], "fields": []}
    for node in nodes:
        if node["kind"] == "field":
            dataset, field = node["id"].removeprefix("field:").split(".", 1)
            data = node["payload"]
            entry = {"name": field, "expression": {"sql": data["column"]}}
            if "extended_metadata" in data:
                entry["extended_metadata"] = data["extended_metadata"]
            datasets[dataset]["fields"].append(entry)
    report = OssieReport(
        project_id=view.project_id,
        release_id=view.release_id,
        c_commit=manifest["c_commit"],
        b_version=manifest["b_version"],
        scope_hash=manifest["scope_hash"],
        scope=manifest.get("scope", []),
        model_sha256=None,
        target_version="0.3.0.dev0",
        validator=f"apache/ossie@{REVISION} validation/validate.py",
        datasets=len(datasets),
        fields=sum(len(ds["fields"]) for ds in datasets.values()),
        metrics=0,
        relationships=0,
        issues=_losses(manifest, nodes),
        compatible=False,
    )
    if not datasets:
        report.issues.append(OssieIssue(ref="model", reason="当前发布没有可导出的数据集"))
        return report, None
    model = {
        "version": report.target_version,
        "name": view.project_id,
        "datasets": list(datasets.values()),
    }
    _add_relationships(model, nodes, report)
    _add_metrics(model, datasets, nodes, report)
    content = validate_model(model)
    report.model_sha256 = hashlib.sha256(content).hexdigest()
    report.compatible = True
    return report, content


def archive(report: OssieReport, model: bytes | None) -> bytes:
    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as bundle:
        bundle.writestr("report.json", report.model_dump_json(indent=2))
        if model is not None:
            bundle.writestr("model.ossie.yaml", model)
    return output.getvalue()
