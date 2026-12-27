"""Stable approval facts and the separately localized editor projection."""

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import zip_longest
from typing import Any

from semantica_agent.core.errors import AppError

from ...semantics.asset_operations import ClosedOpBase, Digest, PromotionEquivalenceChecks
from ...semantics.dependencies import downstream
from ...semantics.mapping_types import MappingAsset
from ...semantics.native import Label, Text
from ...semantics.promotions import dependencies_match

RISK_POLICY_VERSION = "v1"
type SemanticDiffFact = dict[str, Any]
type SemanticDiffItem = dict[str, Any]


class EvidenceOnlyEntry(ClosedOpBase):
    evidence_id: Text
    ref: Text
    file_path: Text
    before_sha256: Digest | None = None
    after_sha256: Digest | None = None
    display_name: Label | None = None


@dataclass(frozen=True)
class SemanticDiffBundle:
    semantic_diffs: list[SemanticDiffItem]
    semantic_diff_facts: dict[str, Any]
    facts_sha256: str
    risk_level: str
    risk_flags: list[str]


def _hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _payload(asset):
    if not asset:
        return {}
    # Flattened extension fields are already present on the indexed asset.
    skip = {
        "annotations",
        "nonportable_extensions",
        "schema_version",
        "relations",
        "blocked_dialects",
        "expression_dependencies",
        "table_ref",
        "sections",
        "content_sha256",
    }
    if asset.kind == "dataset":
        skip.add("fields")
    if asset.kind == "binding":
        skip.add("field")
    data = {k: v for k, v in asset.payload.items() if k not in skip}
    if asset.kind == "field":
        expr = data.pop("expression")
        if expr.get("nonportable_dialects"):
            data["nonportable_dialects"] = expr["nonportable_dialects"]
    return data


def _sections(doc):
    lines = doc.get("markdown", "").split("\n")
    return [
        dict(s, text="\n".join(lines[s["start_line"] - 1 : s["end_line"]]).removesuffix("\r"))
        for s in doc.get("sections", [])
    ]


def _section_pairs(left, right):
    def keys(rows):
        return [(tuple(s["heading_path"]), s["content_sha256"]) for s in rows]

    matcher = SequenceMatcher(None, keys(left), keys(right), autojunk=False)
    for tag, i, j, k, end in matcher.get_opcodes():
        if tag == "replace" and (j - i != end - k or j - i != 1):
            for a in left[i:j]:
                yield a, {}
            for b in right[k:end]:
                yield {}, b
            continue
        for a, b in zip_longest(left[i:j], right[k:end], fillvalue={}):
            if a and b and a["heading_path"] != b["heading_path"]:
                yield a, {}
                yield {}, b
            elif a != b and (
                a.get("section_anchor") != b.get("section_anchor")
                or a.get("content_sha256") != b.get("content_sha256")
            ):
                yield a, b


def _align(before, after):
    facts = []
    sections = []
    for a, b in _section_pairs(_sections(before), _sections(after)):
        change = "added" if not a else "removed" if not b else "modified"
        facts.append(
            dict(
                change=change,
                before_anchor=a.get("section_anchor"),
                after_anchor=b.get("section_anchor"),
                before_sha256=a.get("content_sha256"),
                after_sha256=b.get("content_sha256"),
            )
        )
        sections.append(
            dict(
                change=change,
                before_section=a or None,
                after_section=b or None,
                before_content_sha256=a.get("content_sha256"),
                after_content_sha256=b.get("content_sha256"),
            )
        )
    return facts, sections


def _flags(fact, asset, old, new, before, after):
    ref = asset.ref
    fields = set(fact["changed_fields"])
    change = fact["change"]
    flags = set()
    if change == "removed":
        flags.add("asset_removed")
    if asset.kind == "join":
        flags.add("join_changed")
    if fact.get("removed_required_filters"):
        flags.add("removed_required_filters")
    if change == "promoted":
        checks = fact["equivalence_checks"] or {}
        if (
            (before.get("unit") is not None and before["unit"] != after.get("unit"))
            or not dependencies_match(before, after)
            or any(
                checks.get(key, {}).get("status") not in {"verified", "not_applicable"}
                for key in PromotionEquivalenceChecks.model_fields
            )
        ):
            flags.add("promotion_equivalence_unverified")
    if change == "modified":
        rules = {
            "metric": ({"expression", "metric_variants", "depends_on_metrics"}, "formula_changed"),
            "pending_metric": ({"business_formula", "depends_on_metrics"}, "formula_changed"),
            "field": ({"column"}, "physical_column_remapped"),
            "dataset": ({"grain"}, "grain_changed"),
            "binding": ({"filter_predicate"}, "binding_filter_changed"),
            "segment": ({"filter_predicate"}, "segment_filter_changed"),
            "rule": (
                {"effective_from", "effective_to", "conditions", "exceptions"},
                "effective_window_changed",
            ),
        }
        if asset.kind in rules:
            keys, flag = rules[asset.kind]
            if fields & keys:
                flags.add(flag)
    affected = (downstream(old, [ref]) | downstream(new, [ref])) - {ref}
    if any(r in old and old[r].kind == "metric" for r in affected):
        flags.add("downstream_metrics_affected")
    return sorted(flags)


def _level(fact, tier_zero):
    if tier_zero:
        return "L0"
    if fact["risk_flags"]:
        return "L3"
    if fact["change"] == "evidence_only":
        return "L1"
    fields = set(fact["changed_fields"])
    if fact["change"] == "modified" and fact["kind"] != "knowledge":
        if fields <= {"description", "display_name", "ai_context"}:
            return "L1"
    return "L2"


_LABELS = {
    "description": "说明",
    "display_name": "显示名称",
    "required_filters": "必选过滤条件",
    "filter_predicate": "过滤谓词",
    "expression": "表达式",
    "column": "物理列",
    "grain": "粒度",
    "markdown": "专题正文",
    "knowledge_refs": "专题引用",
    "ai_context": "智能提示",
    "unit": "单位",
    "metric_groups": "指标分组",
    "depends_on_metrics": "依赖指标",
    "fields": "逻辑字段",
    "concept_refs": "关联概念",
    "conditions": "适用条件",
    "exceptions": "例外",
    "join_keys": "关联键",
    "metric_variants": "指标变体",
    "supported_dimensions": "支持维度",
    "unsupported_dimensions": "禁用维度",
    "business_formula": "业务公式",
    "name": "名称",
    "ref": "标识",
    "scope": "范围",
    "dataset": "数据集",
    "effective_from": "生效日期",
    "effective_to": "失效日期",
    "role_alias": "角色",
    "composite_keys": "复合键",
    "relationship_path": "关系路径",
    "concept_ref": "概念",
    "relationships": "关系",
    "identify_by": "标识关系",
    "overview_metrics": "概览指标",
}
_ACTION = {
    "added": "新增",
    "removed": "移除",
    "modified": "修订",
    "promoted": "转正",
    "evidence_only": "更新证据",
}


def _project(fact, name, file_hash, before, after, tier_zero, extras):
    anchor = dict(file_path=fact["file_path"], ref=fact["ref"], file_sha256=file_hash)
    diffs = [
        dict(
            field=key,
            label=_LABELS.get(key, key),
            before=before.get(key),
            after=after.get(key),
            editor_target=dict(anchor, field=key),
        )
        for key in fact["changed_fields"]
    ]
    return dict(
        anchor,
        display_name=name,
        kind=fact["kind"],
        change=fact["change"],
        risk_level=_level(fact, tier_zero),
        risk_flags=list(fact["risk_flags"]),
        summary=_ACTION[fact["change"]] + name,
        field_diffs=diffs,
        **extras,
    )


def _tier_zero(rows, validation, baseline, candidate, old, new):
    if (
        not validation
        or not validation.valid
        or len(validation.prepared_files) != 1
        or len(rows) != 1
    ):
        return False
    file = validation.prepared_files[0]
    path = file.file_path
    fact = rows[0][0]
    ref = fact["ref"]
    if (
        file.operation != "update"
        or not file.base_commit
        or not path.startswith("ontology/")
        or not path.endswith(".ontology.yaml")
        or path != fact["file_path"]
        or fact["kind"] != "concept"
        or fact["change"] != "modified"
        or fact["changed_fields"] != ["description"]
        or fact["risk_flags"]
        or any(ref not in assets or assets[ref].reverse_refs for assets in (old, new))
    ):
        return False
    impact = validation.impact_summary
    deps = impact.get("review_dependencies")
    if (
        any(
            impact.get(key) != []
            for key in ("affected_metrics", "scoped_assets", "reverse_dependencies")
        )
        or impact.get("affected_entities") != [ref]
        or not isinstance(deps, list)
        or len(deps) != 2
        or not all(isinstance(d, dict) and d.get("physical") is False for d in deps)
    ):
        return False
    stripped = []
    for docs in (baseline, candidate):
        if not docs or path not in docs:
            return False
        doc = deepcopy(docs[path])
        concepts = [c for c in doc["ontology"] if c["annotations"]["semantica"]["ref"] == ref]
        if len(concepts) != 1:
            return False
        desc = concepts[0].pop("description", None)
        if not isinstance(desc, str):
            return False
        stripped.append((desc, json.dumps(doc, sort_keys=True)))
    (a, left), (b, right) = stripped
    return a != b and bool(a.split()) and a.split() == b.split() and left == right


def build_semantic_diff(
    old_assets: dict[str, MappingAsset],
    new_assets: dict[str, MappingAsset],
    *,
    file_hashes: dict[str, str],
    promotion_checks=None,
    promotions=None,
    validation=None,
    baseline_docs=None,
    candidate_docs=None,
    evidence_only_entries=None,
) -> SemanticDiffBundle:
    """Compare two dependency-indexed snapshots, keeping all UI text out of the digest."""
    rows = []
    refs = old_assets.keys() | new_assets.keys() if old_assets is not new_assets else set()
    for ref in sorted(refs):
        old, new = old_assets.get(ref), new_assets.get(ref)
        asset = new or old
        before, after = _payload(old), _payload(new)
        if old and new and before == after and old.kind == new.kind:
            continue
        kind = {"field": "dataset_field", "dataset": "dataset_field", "mapping": "binding"}.get(
            asset.kind, asset.kind
        )
        change = "added" if not old else "removed" if not new else "modified"
        extras = {}
        if (
            new
            and new.kind == "metric"
            and (ref in (promotions or {}) or old and old.kind == "pending_metric")
        ):
            before = (promotions or {}).get(ref, before)
            kind, change = "pending_metric", "promoted"
            extras["equivalence_checks"] = (promotion_checks or {}).get(ref)
        keys = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
        fact = dict(
            kind=kind,
            ref=ref,
            file_path=asset.file_path,
            change=change,
            changed_fields=keys,
            before_sha256=_hash(before) if old or change == "promoted" else None,
            after_sha256=_hash(after) if new else None,
            **extras,
        )
        a, b = set(before.get("required_filters", [])), set(after.get("required_filters", []))
        if a - b:
            fact["removed_required_filters"] = sorted(a - b)
        if b - a:
            fact["added_required_filters"] = sorted(b - a)
        if kind == "knowledge":
            fact["topic_section_changes"], extras["topic_sections"] = _align(
                old.payload if old else {}, new.payload if new else {}
            )
            fact["before_sha256"] = old.payload["content_sha256"] if old else None
            fact["after_sha256"] = new.payload["content_sha256"] if new else None
        if change == "promoted":
            fact.update(
                source_pending_sha256=fact["before_sha256"],
                candidate_metric_sha256=fact["after_sha256"],
            )
        fact["risk_flags"] = _flags(fact, asset, old_assets, new_assets, before, after)
        rows.append((fact, asset.name, file_hashes[asset.file_path], before, after, extras))
    if rows and evidence_only_entries:
        raise AppError.invalid("EVIDENCE_ONLY_MIXED_FORBIDDEN", "纯证据事件不可与文件变更混批")
    for entry in evidence_only_entries or []:
        entry = EvidenceOnlyEntry.model_validate(entry)
        ref = entry.ref
        asset = new_assets.get(ref) or old_assets.get(ref)
        path = entry.file_path
        fact = dict(
            kind="evidence_only",
            ref=ref,
            file_path=path,
            change="evidence_only",
            changed_fields=[],
            risk_flags=[],
            evidence_id=entry.evidence_id,
            before_sha256=entry.before_sha256,
            after_sha256=entry.after_sha256,
        )
        rows.append(
            (
                fact,
                entry.display_name or (asset.name if asset else ref),
                file_hashes.get(path),
                {},
                {},
                {"evidence_id": entry.evidence_id},
            )
        )
    rows.sort(
        key=lambda row: tuple(
            row[0].get(key, "") for key in ("file_path", "kind", "ref", "evidence_id")
        )
    )
    tier_zero = _tier_zero(rows, validation, baseline_docs, candidate_docs, old_assets, new_assets)
    facts = dict(risk_policy_version=RISK_POLICY_VERSION, items=deepcopy([row[0] for row in rows]))
    items = [_project(f, name, h, a, b, tier_zero, extra) for f, name, h, a, b, extra in rows]
    # Mutable UI fields must never alias a baseline payload or a signed fact.
    return SemanticDiffBundle(
        deepcopy(items),
        facts,
        _hash(facts),
        max((i["risk_level"] for i in items), default="L1"),
        sorted({flag for i in items for flag in i["risk_flags"]}),
    )
