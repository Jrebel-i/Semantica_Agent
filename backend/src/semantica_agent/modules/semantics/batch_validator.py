"""Full-tree Zone C batch overlay validation, reverse-dependency impact, and manifest."""

from __future__ import annotations

import difflib
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from semantica_agent.modules.semantics.validator import (
    StrictYamlError,
    load_strict_yaml,
    load_zone_c,
    render_canonical_yaml,
    validate_zone_c_path,
)

from .dependencies import downstream, index_dependencies
from .mapping_types import MappingAsset, build_assets
from .native import LAYERS, validate_tree
from .promotions import dependencies_match

MANIFEST_ALGORITHM_VERSION = "v1"
_MANIFEST_FIELDS = ("file_path", "operation", "content_sha256", "base_commit")


@dataclass(frozen=True, slots=True)
class BaselineFileRecord:
    """Committed Zone C file state at a specific baseline commit."""

    file_path: str
    yaml_content: str
    commit_sha: str | None
    structured_doc: dict[str, Any]


@dataclass(frozen=True, slots=True)
class BatchFileChangeInput:
    """Single candidate change inside a multi-file Zone C batch."""

    file_path: str
    operation: str
    yaml_content: str | None = None
    structured_doc: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class PreparedBatchFile:
    """Canonicalized, hashed, and diffed batch file entry."""

    file_path: str
    operation: str
    layer: str
    template_version: int
    base_commit: str | None
    yaml_content: str
    structured_doc: dict[str, Any]
    content_sha256: str
    diff_text: str


@dataclass(frozen=True, slots=True)
class BatchValidationIssue:
    """Structured cross-file issue locating exact file path, YAML path, and downstream impact."""

    file_path: str
    path: str
    code: str
    message: str
    unedited_downstream: bool = False
    target_ref: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Serialize issue for API responses."""
        return {
            "file_path": self.file_path,
            "path": self.path,
            "code": self.code,
            "message": self.message,
            "unedited_downstream": self.unedited_downstream,
            "target_ref": self.target_ref,
        }


@dataclass(frozen=True, slots=True)
class BatchValidationResult:
    """Outcome of full-tree overlay validation with sorted manifest & impact."""

    valid: bool
    prepared_files: list[PreparedBatchFile] = field(default_factory=list)
    base_commits: dict[str, str | None] = field(default_factory=dict)
    manifest_sha256: str = ""
    manifest_version: str = MANIFEST_ALGORITHM_VERSION
    impact_summary: dict[str, Any] = field(default_factory=dict)
    issues: list[BatchValidationIssue] = field(default_factory=list)


def compute_manifest_sha256_v1(entries: list[dict[str, Any]]) -> str:
    """Compute canonical v1 manifest SHA-256 over sorted (file_path, operation, content, base)."""
    canonical = [
        {key: item[key] for key in _MANIFEST_FIELDS}
        for item in sorted(entries, key=lambda x: str(x["file_path"]))
    ]
    encoded = json.dumps(canonical, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def manifest_version(entries):
    return "v2" if any(f["operation"] == "delete" for f in entries) else MANIFEST_ALGORITHM_VERSION


def manifest_digest(entries):
    digest = compute_manifest_sha256_v1(entries)
    if manifest_version(entries) == "v2":
        return hashlib.sha256(b"v2:" + digest.encode()).hexdigest()
    return digest


def frozen_manifest_matches(entries: list[dict[str, Any]], expected_sha256: str) -> bool:
    """Verify the stored canonical YAML bytes as well as the hashes covered by the manifest."""
    for item in entries:
        content = item.get("yaml_content")
        if not isinstance(content, str) or (
            hashlib.sha256(content.encode("utf-8")).hexdigest() != item.get("content_sha256")
        ):
            return False
    return manifest_digest(entries) == expected_sha256


def parse_doc_safely(yaml_content: str) -> dict[str, Any]:
    """Parse baseline YAML into dict when valid; returns empty dict otherwise."""
    try:
        return load_strict_yaml(yaml_content)
    except StrictYamlError:
        return {}


def _own_payload(item: MappingAsset) -> dict[str, Any]:
    # Child definitions have their own stable references. Comparing them twice
    # would report every metric in the dataset for a single column remap.
    children = {
        "mapping": {"datasets", "concept_mappings", "joins", "segments"},
        "dataset": {"fields"},
    }
    return {k: v for k, v in item.payload.items() if k not in children.get(item.kind, ())}


def _review_dependencies(items, affected, paths):
    # Include inputs of downstream consumers as well as direct edits (including deletes).
    relevant = {ref for ref, item in items.items() if item.file_path in paths or ref in affected}
    pending = list(relevant)
    while pending:
        item = items[pending.pop()]
        for ref in item.sources:
            if ref in items and ref not in relevant:
                relevant.add(ref)
                pending.append(ref)
    values = {
        ref: [items[ref].file_path, items[ref].payload, items[ref].sources]
        for ref in sorted(relevant)
    }
    digest = hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode())
    physical = any(
        items[r].kind in {"mapping", "dataset", "binding", "field", "join", "segment"}
        for r in relevant
    )
    return {"sha256": digest.hexdigest(), "physical": physical}


def needs_b_snapshot(summary):
    return any(d["physical"] for d in summary.get("review_dependencies", []))


def matches_review(frozen, current):
    # Files outside the closure are validated, but not part of the approval.
    def scope(summary):
        return {
            k: v
            for k, v in summary.items()
            if k not in {"unedited_checked_files", "topic_evidence", "evidence_parents"}
        }

    return bool(frozen.get("review_dependencies")) and scope(frozen) == scope(current)


def _compute_impact_summary(
    *,
    prepared_files: list[PreparedBatchFile],
    baseline_docs: dict[str, dict[str, Any]],
    overlaid_docs: dict[str, dict[str, Any]],
) -> tuple[dict[str, Any], dict[str, MappingAsset]]:
    old = build_assets(baseline_docs, include_yaml=False)
    new = build_assets(overlaid_docs, include_yaml=False)
    changed_keys = []
    for ref in sorted(old.keys() | new.keys()):
        if ref in old and ref in new and _own_payload(old[ref]) == _own_payload(new[ref]):
            continue
        item = new.get(ref) or old[ref]
        changed_keys.append(
            {
                "file_path": item.file_path,
                "ref": ref,
                "kind": item.kind,
                "change": "added"
                if ref not in old
                else "removed"
                if ref not in new
                else "modified",
            }
        )

    # Traverse both trees so removed keys and detached bindings retain their old consumers.
    roots = {entry["ref"] for entry in changed_keys}
    affected = set()
    reverse = {}
    relationships = {
        ("concept", "binding"): "concept_binding",
        ("concept", "metric"): "supported_dimension",
        ("metric", "metric"): "derived_metric",
    }
    for items in (old, new):
        index_dependencies(items)
        for ref in sorted(downstream(items, roots)):
            affected.add(ref)
            item = items[ref]
            for target in item.reverse_refs:
                dep = items[target]
                reverse[ref, target] = {
                    "source_ref": ref,
                    "dependent_ref": target,
                    "dependent_file_path": dep.file_path,
                    "relationship": relationships.get(
                        (item.kind, dep.kind), f"{item.kind}_{dep.kind}"
                    ),
                }

    paths = {f.file_path for f in prepared_files}
    scoped = []
    for ref in sorted(affected & new.keys()):
        item = new[ref]
        data = item.payload
        if item.kind == "metric":
            scope = (item.dataset or data["model"]) + "." + data["name"]
            guards = [*data.get("required_filters", []), *data.get("dimension_roles", {}).values()]
            if data.get("blocked_dialects"):
                guards.append("禁止执行 " + "、".join(data["blocked_dialects"]))
            detail = " · ".join([data["expression"]["sql"], *guards])
        elif item.kind in {"binding", "segment"}:
            scope = item.dataset
            label = (
                "切片 " + item.name
                if item.kind == "segment"
                else "绑定 " + data.get("role_alias", "default")
            )
            detail = " · ".join(
                filter(
                    None, [label, ", ".join(data.get("fields", [])), data.get("filter_predicate")]
                )
            )
        else:
            continue
        scoped.append(dict(ref=ref, scope=scope, detail=detail))
    retirements = []
    for change in changed_keys:
        ref = change["ref"]
        if change["kind"] != "metric" or ref not in old:
            continue
        retirement = new[ref].payload.get("deprecated") if ref in new else None
        if not retirement and ref in new:
            continue
        retirements.append(
            dict(
                ref=ref,
                action="deprecate" if retirement else "delete",
                reason=retirement["reason"] if retirement else "从模型移除，发布后停止提供该指标",
                replacement_ref=retirement.get("replacement_ref") if retirement else None,
                affected_refs=sorted(downstream(old, [ref]) - {ref}),
            )
        )
    return {
        **({"retirements": retirements} if retirements else {}),
        "promotions": {
            ref: old[ref].payload
            for ref in sorted(old.keys() & new.keys())
            if old[ref].kind == "pending_metric" and new[ref].kind == "metric"
        },
        "scoped_assets": scoped,
        "review_dependencies": [
            _review_dependencies(items, affected, paths) for items in (old, new)
        ],
        "affected_metrics": sorted(ref for ref in affected if ref.startswith("metric:")),
        "affected_entities": sorted(affected),
        "reverse_dependencies": list(reverse.values()),
        "unedited_checked_files": sorted(baseline_docs.keys() - paths),
        "changed_keys": changed_keys,
    }, new


def _parse_change(
    item: BatchFileChangeInput,
    index: int,
    baseline: dict[str, BaselineFileRecord],
    seen: set[str],
) -> tuple[str, str, dict[str, Any]] | BatchValidationIssue:
    """Report the first issue per input, retaining the order of the submitted batch."""
    field = f"files[{index}]"
    try:
        path = validate_zone_c_path(item.file_path)
    except Exception as exc:  # noqa: BLE001
        return BatchValidationIssue(
            item.file_path,
            field + ".file_path",
            "SEMANTIC_INVALID_PATH",
            str(getattr(exc, "message", exc)),
        )
    if path in seen:
        return BatchValidationIssue(
            path,
            field + ".file_path",
            "DISTILL_DUPLICATE_FILE_PATH",
            f"Duplicate file_path '{path}' in proposal revision",
        )
    seen.add(path)
    op, text, structured = item.operation, item.yaml_content, item.structured_doc
    if path.endswith(".md"):
        if structured is not None:
            return BatchValidationIssue(
                path, "$", "SEMANTIC_INVALID_MARKDOWN", "专题仅接受原始 Markdown"
            )
    if op == "delete" and path in baseline and text in (None, "") and structured is None:
        return path, op, {}

    operation = field + ".operation"
    if op not in {"create", "update"}:
        return BatchValidationIssue(
            path,
            operation,
            "SEMANTIC_INVALID_OPERATION",
            f"Unsupported file operation '{op}' for '{path}'",
        )
    if op == "create" and path in baseline:
        return BatchValidationIssue(
            path,
            operation,
            "SEMANTIC_FILE_ALREADY_EXISTS",
            f"Cannot execute 'create' on existing file '{path}'; use 'update'",
        )
    if op == "update" and path not in baseline:
        return BatchValidationIssue(
            path,
            operation,
            "SEMANTIC_FILE_NOT_FOUND",
            f"Cannot execute 'update' on non-existent file '{path}'",
        )
    if text is None and structured is None:
        return BatchValidationIssue(
            path,
            field,
            "SEMANTIC_INVALID_YAML",
            f"File '{path}' must provide yaml_content or structured_doc",
        )
    if text is None:
        return path, op, structured or {}
    try:
        doc = load_zone_c(path, text)
    except StrictYamlError as exc:
        return BatchValidationIssue(path, exc.path or "$", exc.code, exc.message)
    if structured is not None and render_canonical_yaml(doc) != render_canonical_yaml(structured):
        return BatchValidationIssue(
            path,
            field,
            "DISTILL_CONFLICTING_FILE_FORMATS",
            f"yaml_content and structured_doc differ for '{path}'",
        )
    return path, op, doc


def validate_zone_c_batch_overlay(
    *,
    baseline_files: dict[str, BaselineFileRecord],
    project_type: str,
    changes: list[BatchFileChangeInput],
    pending_history=None,
    allow_pending_expansions: bool = False,
) -> BatchValidationResult:
    """Overlay full change batch onto baseline tree and validate changed + unedited peers."""
    issues: list[BatchValidationIssue] = []
    if not changes:
        issues.append(
            BatchValidationIssue(
                "", "files", "DISTILL_EMPTY_FILES", "Revision must include at least one file change"
            )
        )
    parsed_entries = []
    seen_paths: set[str] = set()
    for idx, item in enumerate(changes):
        entry = _parse_change(item, idx, baseline_files, seen_paths)
        if isinstance(entry, BatchValidationIssue):
            issues.append(entry)
        else:
            parsed_entries.append(entry)
    if issues:
        return BatchValidationResult(valid=False, issues=issues)

    baseline_docs = {path: rec.structured_doc for path, rec in baseline_files.items()}
    overlaid_docs = baseline_docs.copy()
    for path, op, doc in parsed_entries:
        if op == "delete":
            del overlaid_docs[path]
        else:
            overlaid_docs[path] = doc
    for path in overlaid_docs:
        validate_zone_c_path(path)
    pending = [] if allow_pending_expansions else None
    for docs in (overlaid_docs, baseline_docs):
        for path, field_path, message in validate_tree(
            docs, project_type, pending_expansions=pending if docs is overlaid_docs else None
        ):
            issues.append(
                BatchValidationIssue(
                    path,
                    field_path,
                    "SEMANTIC_SCHEMA_VIOLATION",
                    message,
                    unedited_downstream=path not in seen_paths or path not in overlaid_docs,
                )
            )
        if issues:
            return BatchValidationResult(valid=False, issues=issues)
    prepared_files: list[PreparedBatchFile] = []
    for norm_path, op, doc in parsed_entries:
        baseline_rec = baseline_files.get(norm_path)
        old_yaml = baseline_rec.yaml_content if baseline_rec else ""
        base_commit = baseline_rec.commit_sha if baseline_rec else None
        canonical_yaml = (
            ""
            if op == "delete"
            else doc["markdown"]
            if norm_path.endswith(".md")
            else render_canonical_yaml(doc)
        )
        content_sha = hashlib.sha256(canonical_yaml.encode("utf-8")).hexdigest()
        diff_text = (
            "".join(
                difflib.unified_diff(
                    old_yaml.splitlines(keepends=True),
                    canonical_yaml.splitlines(keepends=True),
                    fromfile=f"a/{norm_path}",
                    tofile=f"b/{norm_path}",
                )
            )
            or f"+ {norm_path} ({len(canonical_yaml)} bytes)\n"
        )
        prepared_files.append(
            PreparedBatchFile(
                file_path=norm_path,
                operation=op,
                layer=LAYERS[norm_path.split("/")[0]],
                template_version=1,
                base_commit=base_commit,
                yaml_content=canonical_yaml,
                structured_doc=doc,
                content_sha256=content_sha,
                diff_text=diff_text,
            )
        )

    impact_summary, assets = _compute_impact_summary(
        prepared_files=prepared_files,
        baseline_docs=baseline_docs,
        overlaid_docs=overlaid_docs,
    )
    if pending_history:
        added = {
            change["ref"]
            for change in impact_summary["changed_keys"]
            if change["kind"] == "metric" and change["change"] == "added"
        }
        impact_summary["promotions"].update(pending_history(added))
    if impact_summary["promotions"]:
        for ref, old in impact_summary["promotions"].items():
            item = assets[ref]
            if not dependencies_match(old, item.payload):
                issues.append(
                    BatchValidationIssue(
                        item.file_path,
                        "metrics",
                        "METRIC_DEPENDENCY_CHANGED",
                        f"{ref} 转正须保留已审业务依赖",
                    )
                )
        if issues:
            return BatchValidationResult(valid=False, issues=issues)
    else:
        del impact_summary["promotions"]
    if pending:
        impact_summary["pending_expansions"] = pending
    prepared_files.sort(key=lambda item: item.file_path)
    base_commits = {f.file_path: f.base_commit for f in prepared_files}
    entries = [{key: getattr(f, key) for key in _MANIFEST_FIELDS} for f in prepared_files]
    return BatchValidationResult(
        valid=True,
        prepared_files=prepared_files,
        base_commits=base_commits,
        manifest_sha256=manifest_digest(entries),
        manifest_version=manifest_version(entries),
        impact_summary=impact_summary,
        issues=[],
    )
