"""Full-tree Zone C batch overlay validation, reverse-dependency impact, and manifest."""

from __future__ import annotations

import difflib
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from semantica_agent.modules.semantics.validator import (
    DocumentResolver,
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
        {
            "file_path": item["file_path"],
            "operation": item["operation"],
            "content_sha256": item["content_sha256"],
            "base_commit": item["base_commit"],
        }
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
    baseline_files: dict[str, BaselineFileRecord],
    overlaid_docs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    old = build_assets(
        {path: rec.structured_doc for path, rec in baseline_files.items()}, include_yaml=False
    )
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
    return {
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
        "unedited_checked_files": sorted(
            baseline_files.keys() - {f.file_path for f in prepared_files}
        ),
        "changed_keys": changed_keys,
    }


def validate_zone_c_batch_overlay(
    *,
    baseline_files: dict[str, BaselineFileRecord],
    project_type: str,
    changes: list[BatchFileChangeInput],
    pending_history=None,
    allow_pending_expansions: bool = False,
    resolve_documents: DocumentResolver | None = None,
) -> BatchValidationResult:
    """Overlay full change batch onto baseline tree and validate changed + unedited peers."""
    issues: list[BatchValidationIssue] = []
    if not changes:
        return BatchValidationResult(
            valid=False,
            issues=[
                BatchValidationIssue(
                    file_path="",
                    path="files",
                    code="DISTILL_EMPTY_FILES",
                    message="Revision must include at least one file change",
                )
            ],
        )

    parsed_entries: list[tuple[str, str, dict[str, Any]]] = []
    seen_paths: set[str] = set()
    incoming_docs: dict[str, dict[str, Any]] = {}

    for idx, item in enumerate(changes):
        try:
            norm_path = validate_zone_c_path(item.file_path)
        except Exception as exc:  # noqa: BLE001
            issues.append(
                BatchValidationIssue(
                    file_path=item.file_path,
                    path=f"files[{idx}].file_path",
                    code="SEMANTIC_INVALID_PATH",
                    message=str(getattr(exc, "message", exc)),
                )
            )
            continue

        if norm_path in seen_paths:
            issues.append(
                BatchValidationIssue(
                    file_path=norm_path,
                    path=f"files[{idx}].file_path",
                    code="DISTILL_DUPLICATE_FILE_PATH",
                    message=f"Duplicate file_path '{norm_path}' in proposal revision",
                )
            )
            continue
        seen_paths.add(norm_path)

        op = item.operation
        if (
            op == "delete"
            and norm_path.endswith(".md")
            and norm_path in baseline_files
            and item.yaml_content in (None, "")
            and item.structured_doc is None
        ):
            parsed_entries.append((norm_path, op, {}))
            continue
        if norm_path.endswith(".md") and item.structured_doc is not None:
            issues.append(
                BatchValidationIssue(
                    norm_path, "$", "SEMANTIC_INVALID_MARKDOWN", "专题仅接受原始 Markdown"
                )
            )
            continue
        if op not in {"create", "update"}:
            issues.append(
                BatchValidationIssue(
                    file_path=norm_path,
                    path=f"files[{idx}].operation",
                    code="SEMANTIC_INVALID_OPERATION",
                    message=f"Unsupported file operation '{op}' for '{norm_path}'",
                )
            )
            continue

        exists_in_baseline = norm_path in baseline_files
        if op == "create" and exists_in_baseline:
            issues.append(
                BatchValidationIssue(
                    file_path=norm_path,
                    path=f"files[{idx}].operation",
                    code="SEMANTIC_FILE_ALREADY_EXISTS",
                    message=(
                        f"Cannot execute 'create' on existing file '{norm_path}'; use 'update'"
                    ),
                )
            )
            continue
        if op == "update" and not exists_in_baseline:
            issues.append(
                BatchValidationIssue(
                    file_path=norm_path,
                    path=f"files[{idx}].operation",
                    code="SEMANTIC_FILE_NOT_FOUND",
                    message=f"Cannot execute 'update' on non-existent file '{norm_path}'",
                )
            )
            continue

        if item.yaml_content is None and item.structured_doc is None:
            issues.append(
                BatchValidationIssue(
                    file_path=norm_path,
                    path=f"files[{idx}]",
                    code="SEMANTIC_INVALID_YAML",
                    message=f"File '{norm_path}' must provide yaml_content or structured_doc",
                )
            )
            continue

        yaml_doc: dict[str, Any] | None = None
        if item.yaml_content is not None:
            try:
                yaml_doc = load_zone_c(norm_path, item.yaml_content)
            except StrictYamlError as exc:
                issues.append(
                    BatchValidationIssue(
                        file_path=norm_path,
                        path=exc.path or "$",
                        code=exc.code,
                        message=exc.message,
                    )
                )
                continue

        if yaml_doc is not None and item.structured_doc is not None:
            if render_canonical_yaml(yaml_doc) != render_canonical_yaml(item.structured_doc):
                issues.append(
                    BatchValidationIssue(
                        file_path=norm_path,
                        path=f"files[{idx}]",
                        code="DISTILL_CONFLICTING_FILE_FORMATS",
                        message=f"yaml_content and structured_doc differ for '{norm_path}'",
                    )
                )
                continue

        raw_doc = yaml_doc if yaml_doc is not None else (item.structured_doc or {})
        incoming_docs[norm_path] = raw_doc
        parsed_entries.append((norm_path, op, raw_doc))

    if issues:
        return BatchValidationResult(valid=False, issues=issues)

    overlaid_docs: dict[str, dict[str, Any]] = {
        path: rec.structured_doc for path, rec in baseline_files.items()
    }
    overlaid_docs.update(incoming_docs)
    for path, op, _ in parsed_entries:
        if op == "delete":
            del overlaid_docs[path]
    for path in overlaid_docs:
        validate_zone_c_path(path)
    pending = [] if allow_pending_expansions else None
    for docs in (overlaid_docs, {p: r.structured_doc for p, r in baseline_files.items()}):
        for path, field_path, message in validate_tree(
            docs, project_type, pending_expansions=pending if docs is overlaid_docs else None
        ):
            issues.append(
                BatchValidationIssue(
                    path,
                    field_path,
                    "SEMANTIC_SCHEMA_VIOLATION",
                    message,
                    unedited_downstream=path not in incoming_docs,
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
            doc.get("markdown", "") if norm_path.endswith(".md") else render_canonical_yaml(doc)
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

    impact_summary = _compute_impact_summary(
        prepared_files=prepared_files,
        baseline_files=baseline_files,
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
        assets = build_assets(overlaid_docs, include_yaml=False)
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
    manifest_sha256 = manifest_digest(
        [
            {
                "file_path": f.file_path,
                "operation": f.operation,
                "content_sha256": f.content_sha256,
                "base_commit": f.base_commit,
            }
            for f in prepared_files
        ]
    )
    return BatchValidationResult(
        valid=True,
        prepared_files=prepared_files,
        base_commits=base_commits,
        manifest_sha256=manifest_sha256,
        manifest_version=MANIFEST_ALGORITHM_VERSION,
        impact_summary=impact_summary,
        issues=[],
    )
