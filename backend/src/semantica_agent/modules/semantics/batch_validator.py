"""Full-tree Zone C batch overlay validation, reverse-dependency impact, and manifest."""

from __future__ import annotations

import difflib
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from semantica_agent.modules.semantics.validator import (
    LAYER_VERSION_MAP,
    DocumentResolver,
    StrictYamlError,
    _build_layer_validator,
    load_strict_yaml,
    render_canonical_yaml,
    scenario_document_ids,
    validate_zone_c_document,
    validate_zone_c_path,
)

from .dependencies import downstream, index_dependencies
from .mapping_types import MappingAsset, build_assets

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
        return {k: v for k, v in summary.items() if k != "unedited_checked_files"}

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
    return {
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


def _target_ref(doc: dict[str, Any], path: str) -> str | None:
    section, _, raw_index = path.partition("[")
    index = raw_index.partition("]")[0]
    entries = doc.get(section)
    if isinstance(entries, list) and index.isdigit() and int(index) < len(entries):
        entry = entries[int(index)]
        if isinstance(entry, dict):
            return entry.get("ref")
    return None


def _downstream_issues(
    issues: list[BatchValidationIssue],
    baseline_files: dict[str, BaselineFileRecord],
    changed_paths: set[str],
    impact: dict[str, Any],
) -> list[BatchValidationIssue]:
    """Locate unchanged metric definitions whose bindings or atomic inputs failed validation."""
    broken = {i.target_ref for i in issues if i.target_ref}
    for kind in ("binding:", "metric:"):
        for edge in impact["reverse_dependencies"]:
            source = edge["source_ref"]
            target = edge["dependent_ref"]
            path = edge["dependent_file_path"]
            if (
                path in changed_paths
                or not source.startswith(kind)
                or source not in broken
                or target in broken
                or not target.startswith("metric:")
            ):
                continue
            metrics = baseline_files[path].structured_doc["metrics"]
            idx = next(i for i, m in enumerate(metrics) if m["ref"] == target)
            key = "depends_on_metrics" if kind == "metric:" else "supported_dimensions"
            issues.append(
                BatchValidationIssue(
                    file_path=path,
                    path=f"metrics[{idx}].{key}",
                    code="SEMANTIC_INVALID_DEPENDENCY",
                    target_ref=target,
                    message=f"{target} 依赖的 {source} 未通过校验",
                    unedited_downstream=True,
                )
            )
            broken.add(target)
    return issues


def validate_zone_c_batch_overlay(
    *,
    baseline_files: dict[str, BaselineFileRecord],
    project_type: str,
    changes: list[BatchFileChangeInput],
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

    parsed_entries: list[tuple[str, str, str | None, dict[str, Any] | None, dict[str, Any]]] = []
    seen_paths: set[str] = set()
    incoming_docs: dict[str, dict[str, Any]] = {}

    deleted = set()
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
        if op == "delete":
            baseline = baseline_files.get(norm_path)
            if not norm_path.startswith("scenarios/"):
                issues.append(
                    BatchValidationIssue(
                        norm_path,
                        f"files[{idx}].operation",
                        "SEMANTIC_DELETE_NOT_ENABLED",
                        "仅支持整份删除场景清单",
                    )
                )
            elif (
                not baseline
                or baseline.structured_doc.get("layer") != "scenario"
                or item.yaml_content
                or item.structured_doc
            ):
                issues.append(
                    BatchValidationIssue(
                        norm_path,
                        f"files[{idx}]",
                        "SEMANTIC_INVALID_OPERATION",
                        "删除须指定已有场景文件且不能携带正文",
                    )
                )
            else:
                deleted.add(norm_path)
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
                yaml_doc = load_strict_yaml(item.yaml_content)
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
        parsed_entries.append((norm_path, op, item.yaml_content, item.structured_doc, raw_doc))

    if issues:
        return BatchValidationResult(valid=False, issues=issues)

    overlaid_docs: dict[str, dict[str, Any]] = {
        path: rec.structured_doc for path, rec in baseline_files.items()
    }
    overlaid_docs.update(incoming_docs)
    for path in deleted:
        del overlaid_docs[path]

    # S04 locks the project after reading shared storage. Resolve the entire
    # overlay before per-file checks so no later file reads storage under that lock.
    cited_ids: set[str] = set()
    for path, doc in overlaid_docs.items():
        if (
            path.startswith("scenarios/")
            and doc.get("layer") == "scenario"
            and _build_layer_validator("scenario").is_valid(doc)
        ):
            cited_ids.update(scenario_document_ids(doc["scenarios"]))
    versions = resolve_documents(cited_ids) if cited_ids and resolve_documents else {}

    def resolved_versions(ids: set[str]) -> dict[str, str]:
        return {key: versions[key] for key in ids if key in versions}

    prepared_files: list[PreparedBatchFile] = []
    for path in sorted(deleted):
        rec = baseline_files[path]
        prepared_files.append(
            PreparedBatchFile(
                file_path=path,
                operation="delete",
                layer="scenario",
                template_version=1,
                base_commit=rec.commit_sha,
                yaml_content="",
                structured_doc={},
                content_sha256=hashlib.sha256(b"").hexdigest(),
                diff_text="".join(
                    difflib.unified_diff(
                        rec.yaml_content.splitlines(keepends=True),
                        [],
                        fromfile="a/" + path,
                        tofile="/dev/null",
                    )
                ),
            )
        )
    for norm_path, op, yaml_content, structured_doc, _raw in parsed_entries:
        val = validate_zone_c_document(
            file_path=norm_path,
            yaml_content=yaml_content,
            structured_doc=structured_doc,
            project_type=project_type,
            peer_docs=overlaid_docs,
            resolve_documents=resolved_versions,
        )
        if (
            not val.valid
            or val.normalized_yaml is None
            or val.structured_doc is None
            or val.layer is None
            or val.template_version is None
        ):
            for iss in val.issues:
                issues.append(
                    BatchValidationIssue(
                        file_path=norm_path,
                        path=iss.path,
                        code=iss.code,
                        message=iss.message,
                        unedited_downstream=False,
                    )
                )
            continue

        overlaid_docs[norm_path] = val.structured_doc
        baseline_rec = baseline_files.get(norm_path)
        old_yaml = baseline_rec.yaml_content if baseline_rec else ""
        base_commit = baseline_rec.commit_sha if baseline_rec else None
        canonical_yaml = val.normalized_yaml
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
                layer=val.layer,
                template_version=val.template_version,
                base_commit=base_commit,
                yaml_content=canonical_yaml,
                structured_doc=val.structured_doc,
                content_sha256=content_sha,
                diff_text=diff_text,
            )
        )

    # Full-tree guarantee: re-validate every UNEDITED baseline file against the overlaid tree
    changed_path_set = set(incoming_docs) | deleted
    for unedited_path, rec in sorted(baseline_files.items()):
        if unedited_path in changed_path_set:
            continue
        down_val = validate_zone_c_document(
            file_path=unedited_path,
            yaml_content=rec.yaml_content,
            project_type=project_type,
            peer_docs=overlaid_docs,
            resolve_documents=resolved_versions,
        )
        if not down_val.valid:
            for iss in down_val.issues:
                issues.append(
                    BatchValidationIssue(
                        file_path=unedited_path,
                        path=iss.path,
                        code=iss.code,
                        message=(
                            f"Unedited downstream file '{unedited_path}' broken by batch edit: "
                            f"{iss.message}"
                        ),
                        unedited_downstream=True,
                        target_ref=_target_ref(rec.structured_doc, iss.path),
                    )
                )

    # A caller-supplied historical baseline may itself be malformed. Only
    # build the graph for schema-valid documents, including replaced originals.
    if len(prepared_files) != len(changes) or any(
        issue.code
        in {
            "SEMANTIC_SCHEMA_VIOLATION",
            "SEMANTIC_UNKNOWN_FIELD",
            "SEMANTIC_UNKNOWN_TEMPLATE",
            "SEMANTIC_INVALID_YAML",
        }
        for issue in issues
    ):
        return BatchValidationResult(valid=False, issues=issues)

    for path in sorted(changed_path_set & baseline_files.keys()):
        doc = baseline_files[path].structured_doc
        layer = doc.get("layer")
        if (
            not isinstance(layer, str)
            or layer not in LAYER_VERSION_MAP
            or not _build_layer_validator(layer).is_valid(doc)
        ):
            issues.append(
                BatchValidationIssue(
                    file_path=path,
                    path="$",
                    code="SEMANTIC_SCHEMA_VIOLATION",
                    message="基线文件结构无效，无法比较引用变化",
                )
            )
            return BatchValidationResult(valid=False, issues=issues)

    impact_summary = _compute_impact_summary(
        prepared_files=prepared_files,
        baseline_files=baseline_files,
        overlaid_docs=overlaid_docs,
    )
    if versions:
        impact_summary["scenario_document_versions"] = versions
    if issues:
        return BatchValidationResult(
            valid=False,
            impact_summary=impact_summary,
            issues=_downstream_issues(issues, baseline_files, changed_path_set, impact_summary),
        )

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
        manifest_version="v2" if deleted else MANIFEST_ALGORITHM_VERSION,
        impact_summary=impact_summary,
        issues=[],
    )
