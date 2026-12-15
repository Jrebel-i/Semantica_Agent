"""Full-tree Zone C batch overlay validation, reverse-dependency impact, and v1 manifest."""

from __future__ import annotations

import difflib
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from semantica_agent.modules.semantics.validator import (
    StrictYamlError,
    load_strict_yaml,
    render_canonical_yaml,
    validate_zone_c_document,
    validate_zone_c_path,
)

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
    """Outcome of full-tree overlay validation with sorted 4-field v1 manifest & impact."""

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


def frozen_manifest_matches(entries: list[dict[str, Any]], expected_sha256: str) -> bool:
    """Verify the stored canonical YAML bytes as well as the hashes covered by manifest v1."""
    for item in entries:
        content = item.get("yaml_content")
        if not isinstance(content, str) or (
            hashlib.sha256(content.encode("utf-8")).hexdigest() != item.get("content_sha256")
        ):
            return False
    return compute_manifest_sha256_v1(entries) == expected_sha256


def parse_doc_safely(yaml_content: str) -> dict[str, Any]:
    """Parse baseline YAML into dict when valid; returns empty dict otherwise."""
    try:
        return load_strict_yaml(yaml_content)
    except StrictYamlError:
        return {}


def _extract_doc_refs(doc: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Return ref -> (kind, file_local_summary) within a structured document."""
    refs: dict[str, tuple[str, str]] = {}
    layer = doc.get("layer")
    if layer == "ontology":
        for c in doc.get("concepts") or []:
            if isinstance(c, dict) and isinstance(c.get("ref"), str):
                refs[c["ref"]] = ("concept", str(c.get("display_name") or ""))
    elif layer == "mapping":
        if isinstance(doc.get("ref"), str):
            refs[doc["ref"]] = ("mapping", doc["ref"])
        for ds in doc.get("datasets") or []:
            if isinstance(ds, dict) and isinstance(ds.get("name"), str):
                refs[f"dataset:{ds['name']}"] = ("dataset", ds["name"])
    elif layer == "semantic":
        for m in doc.get("metrics") or []:
            if isinstance(m, dict) and isinstance(m.get("ref"), str):
                refs[m["ref"]] = ("metric", str(m.get("display_name") or ""))
    return refs


def _compute_impact_summary(
    *,
    prepared_files: list[PreparedBatchFile],
    baseline_files: dict[str, BaselineFileRecord],
    overlaid_docs: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    changed_paths = {f.file_path for f in prepared_files}
    touched_concepts: set[str] = set()
    touched_datasets: set[str] = set()
    touched_metrics: set[str] = set()
    changed_keys: list[dict[str, str]] = []

    for f in prepared_files:
        doc = f.structured_doc
        new_refs = _extract_doc_refs(doc)
        old_rec = baseline_files.get(f.file_path)
        old_refs = _extract_doc_refs(old_rec.structured_doc) if old_rec else {}

        for ref in sorted(set(new_refs) | set(old_refs)):
            if ref not in old_refs:
                kind = new_refs[ref][0]
                change = "added"
            elif ref not in new_refs:
                kind = old_refs[ref][0]
                change = "removed"
            else:
                kind = new_refs[ref][0]
                change = "modified"
            changed_keys.append(
                {"file_path": f.file_path, "ref": ref, "kind": kind, "change": change}
            )
            if kind == "concept":
                touched_concepts.add(ref)
            elif kind == "dataset":
                touched_datasets.add(ref.split(":", 1)[1])
            elif kind == "metric":
                touched_metrics.add(ref)

    affected_metrics: set[str] = set(touched_metrics)
    affected_entities: set[str] = (
        touched_concepts | {f"dataset:{ds}" for ds in touched_datasets} | touched_metrics
    )
    reverse_dependencies: list[dict[str, str]] = []

    def _add_rev_dep(src_ref: str, dep_ref: str, dep_path: str, rel: str) -> None:
        item = {
            "source_ref": src_ref,
            "dependent_ref": dep_ref,
            "dependent_file_path": dep_path,
            "relationship": rel,
        }
        if item not in reverse_dependencies:
            reverse_dependencies.append(item)

    # First pass: direct dependents on touched concepts / datasets / atomic metrics
    for path, doc in sorted(overlaid_docs.items()):
        if not isinstance(doc, dict):
            continue
        layer = doc.get("layer")
        if layer == "mapping":
            for cb in doc.get("concept_mappings") or []:
                if isinstance(cb, dict) and cb.get("concept_ref") in touched_concepts:
                    b_ref = str(cb.get("ref") or path)
                    _add_rev_dep(cb["concept_ref"], b_ref, path, "concept_binding")
                    if isinstance(cb.get("dataset"), str):
                        touched_datasets.add(cb["dataset"])
                        affected_entities.add(b_ref)
        elif layer == "semantic":
            for m in doc.get("metrics") or []:
                if not isinstance(m, dict) or not isinstance(m.get("ref"), str):
                    continue
                m_ref = m["ref"]
                ds = m.get("dataset")
                if isinstance(ds, str) and ds in touched_datasets:
                    affected_metrics.add(m_ref)
                    affected_entities.add(m_ref)
                    _add_rev_dep(f"dataset:{ds}", m_ref, path, "dataset_metric")
                for dim in m.get("supported_dimensions") or []:
                    if dim in touched_concepts:
                        affected_metrics.add(m_ref)
                        affected_entities.add(m_ref)
                        _add_rev_dep(dim, m_ref, path, "supported_dimension")
                for dep in m.get("depends_on_metrics") or []:
                    if dep in touched_metrics:
                        affected_metrics.add(m_ref)
                        affected_entities.add(m_ref)
                        _add_rev_dep(dep, m_ref, path, "derived_metric")

    # Second pass: transitively affected derived metrics depending on newly affected metrics
    for path, doc in sorted(overlaid_docs.items()):
        if not isinstance(doc, dict) or doc.get("layer") != "semantic":
            continue
        for m in doc.get("metrics") or []:
            if not isinstance(m, dict) or not isinstance(m.get("ref"), str):
                continue
            m_ref = m["ref"]
            for dep in m.get("depends_on_metrics") or []:
                if dep in affected_metrics:
                    affected_metrics.add(m_ref)
                    affected_entities.add(m_ref)
                    _add_rev_dep(dep, m_ref, path, "derived_metric")

    unedited_checked = sorted(p for p in baseline_files if p not in changed_paths)
    return {
        "affected_metrics": sorted(affected_metrics),
        "affected_entities": sorted(affected_entities),
        "reverse_dependencies": reverse_dependencies,
        "unedited_checked_files": unedited_checked,
        "changed_keys": changed_keys,
    }


def validate_zone_c_batch_overlay(
    *,
    baseline_files: dict[str, BaselineFileRecord],
    project_type: str,
    changes: list[BatchFileChangeInput],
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
            issues.append(
                BatchValidationIssue(
                    file_path=norm_path,
                    path=f"files[{idx}].operation",
                    code="SEMANTIC_DELETE_NOT_ENABLED",
                    message=(
                        f"File deletion for '{norm_path}' is not enabled until deletion contract "
                        "and manifest version are explicitly activated"
                    ),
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

    prepared_files: list[PreparedBatchFile] = []
    for norm_path, op, yaml_content, structured_doc, _raw in parsed_entries:
        val = validate_zone_c_document(
            file_path=norm_path,
            yaml_content=yaml_content,
            structured_doc=structured_doc,
            project_type=project_type,
            peer_docs=overlaid_docs,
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
    changed_path_set = set(incoming_docs.keys())
    for unedited_path, rec in sorted(baseline_files.items()):
        if unedited_path in changed_path_set:
            continue
        down_val = validate_zone_c_document(
            file_path=unedited_path,
            yaml_content=rec.yaml_content,
            project_type=project_type,
            peer_docs=overlaid_docs,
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
                    )
                )

    if issues:
        return BatchValidationResult(valid=False, issues=issues)

    prepared_files.sort(key=lambda item: item.file_path)
    base_commits = {f.file_path: f.base_commit for f in prepared_files}
    manifest_sha256 = compute_manifest_sha256_v1(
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
    impact_summary = _compute_impact_summary(
        prepared_files=prepared_files,
        baseline_files=baseline_files,
        overlaid_docs=overlaid_docs,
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
