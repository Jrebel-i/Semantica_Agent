"""Resolve whole-entry overrides without mutating Git inputs or historical reviews."""

import hashlib
import json
from collections import defaultdict

KINDS = ("concepts", "rules", "metrics", "concept_mappings", "segments", "joins")


def definition_digest(entry):
    encoded = json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def entries(docs):
    for path, doc in docs.items():
        for kind in KINDS:
            rows = doc.get(kind)
            if not isinstance(rows, list):
                continue
            for i, obj in enumerate(rows):
                if isinstance(obj, dict) and isinstance(obj.get("ref"), str):
                    yield path, kind, f"{kind}[{i}]", obj


def effective_tree(docs, report=None):
    """Keep selected rows in their actual source files. Never choose between duplicates."""
    originals = defaultdict(list)
    overrides = defaultdict(list)
    for path, kind, field, entry in entries(docs):
        ref = entry["ref"]
        target = overrides if "overrides" in entry else originals
        target[ref].append((path, kind, field, entry))
    if report:
        mapping_refs = set()
        for path, doc in docs.items():
            if doc.get("layer") == "mapping" and isinstance(doc.get("ref"), str):
                if doc["ref"] in mapping_refs:
                    report(path, "ref", "DUPLICATE_REF", "Mapping 稳定键重复")
                mapping_refs.add(doc["ref"])
    hidden = set()
    for ref, rows in overrides.items():
        for path, kind, field, entry in rows:
            spec = entry["overrides"]
            if (
                not path.startswith("overrides/")
                or not isinstance(spec, dict)
                or len(rows) != 1
                or len(originals[ref]) != 1
                or ref != spec.get("target_ref")
                or originals[ref][0][1] != kind
                or originals[ref][0][0] == path
                or spec.get("base_sha256") != definition_digest(originals[ref][0][-1])
            ):
                if report:
                    report(
                        path,
                        field + ".overrides",
                        "INVALID_OVERRIDE",
                        "覆盖须指定同类型唯一原条目和当前基准摘要，禁止重复覆盖或循环",
                    )
            else:
                hidden.add((originals[ref][0][0], kind, ref))
    if report:
        for rows in originals.values():
            if len(rows) > 1:
                for path, _, field, _ in rows:
                    report(path, field + ".ref", "DUPLICATE_REF", "稳定键重复，请显式声明覆盖")
    if not hidden:
        return docs
    result = {path: dict(doc) for path, doc in docs.items()}
    for path, kind in {(p, k) for p, k, _ in hidden}:
        result[path][kind] = [
            e
            for e in docs[path][kind]
            if not isinstance(e, dict) or (path, kind, str(e.get("ref"))) not in hidden
        ]
    return result


def _references(entry):
    for key in (
        "concept_refs",
        "supported_dimensions",
        "unsupported_dimensions",
        "depends_on_metrics",
    ):
        if not isinstance(entry.get(key), list):
            continue
        for i, ref in enumerate(entry[key]):
            yield f"{key}[{i}]", ref
    if "concept_ref" in entry:
        yield "concept_ref", entry["concept_ref"]
    if isinstance(entry.get("relations"), list):
        for i, rel in enumerate(entry["relations"]):
            if isinstance(rel, dict):
                yield f"relations[{i}].target", rel.get("target")


def check_retirements(docs, report):
    assets = {e["ref"]: e for *_, e in entries(docs)}
    deprecated = {ref for ref, e in assets.items() if "deprecated" in e}
    if not deprecated:
        return
    for path, _, field, entry in entries(docs):
        if entry["ref"] in deprecated:
            if not isinstance(entry["deprecated"], dict):
                continue
            replacement = entry["deprecated"].get("replacement_ref")
            if isinstance(replacement, str) and (
                replacement not in assets
                or replacement in deprecated
                or replacement.split(":")[0] != entry["ref"].split(":")[0]
            ):
                report(
                    path,
                    field + ".deprecated.replacement_ref",
                    "INVALID_REPLACEMENT",
                    "替代项须为有效的同类型定义，禁止循环或指向已废弃项",
                )
            continue
        for key, ref in _references(entry):
            if isinstance(ref, str) and ref in deprecated:
                report(path, f"{field}.{key}", "DEPRECATED_REF", "有效定义不得使用已废弃项")
    for path, doc in docs.items():
        if not isinstance(doc.get("scenarios"), list):
            continue
        for i, scenario in enumerate(doc["scenarios"]):
            if not isinstance(scenario, dict):
                continue
            for key, ref in _references(scenario):
                if isinstance(ref, str) and ref in deprecated:
                    report(
                        path, f"scenarios[{i}].{key}", "DEPRECATED_REF", "场景仍引用已废弃的概念"
                    )
            if not isinstance(scenario.get("metric_groups"), list):
                continue
            for j, group in enumerate(scenario["metric_groups"]):
                if not isinstance(group, dict) or not isinstance(group.get("metrics"), list):
                    continue
                for k, ref in enumerate(group["metrics"]):
                    if isinstance(ref, str) and ref in deprecated:
                        report(
                            path,
                            f"scenarios[{i}].metric_groups[{j}].metrics[{k}]",
                            "DEPRECATED_REF",
                            "场景仍引用已废弃指标",
                        )
