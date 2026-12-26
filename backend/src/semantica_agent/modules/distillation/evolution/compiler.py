"""Compile authorized typed operations into one validated, reviewable candidate."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlglot import exp, parse_one
from sqlglot.errors import SqlglotError

from semantica_agent.core.errors import AppError

from ...semantics.asset_operations import (
    DeclarePendingMetric,
    DefineDerivedMetric,
    PatchIntent,
    PromotePendingMetric,
    ReviseMetric,
    apply_operation,
    operation_paths,
)
from ...semantics.batch_validator import (
    BaselineFileRecord,
    BatchValidationIssue,
    BatchValidationResult,
)
from ...semantics.candidate_tree import CandidateTree, checked_path
from ...semantics.dependencies import index_dependencies
from ...semantics.mapping_types import build_assets
from ...semantics.native import LAYERS, TYPES, Invalid, location, preflight
from ...semantics.topics import parse_topic, sha
from ...semantics.validator import StrictYamlError, load_zone_c
from .semantic_diff import EvidenceOnlyEntry, SemanticDiffBundle, build_semantic_diff


@dataclass(frozen=True)
class PatchFootprint:
    file_set: frozenset[str]
    write_set: frozenset[str]
    read_set: frozenset[str]


@dataclass(frozen=True)
class NonInterferenceResult:
    compatible: bool
    code: str | None
    overlapping_files: tuple[str, ...]
    overlapping_writes: tuple[str, ...]
    cross_dependencies: tuple[str, ...]


def patches_non_interfering(a: PatchFootprint, b: PatchFootprint) -> NonInterferenceResult:
    files = a.file_set & b.file_set
    writes = a.write_set & b.write_set
    cross = (a.write_set & b.read_set) | (b.write_set & a.read_set)
    # Unknown upstreams cannot establish independence from another writer.
    for reader, writer in ((a, b), (b, a)):
        if writer.write_set:
            cross = cross.union(s for s in reader.read_set if s.startswith("unresolved:"))
    code = None
    if cross:
        code = "GROUP_CROSS_DEPENDENCY"
    elif writes:
        code = "WRITE_WRITE_CONFLICT"
    elif files:
        code = "FILE_OVERLAP"
    return NonInterferenceResult(
        code is None, code, tuple(sorted(files)), tuple(sorted(writes)), tuple(sorted(cross))
    )


@dataclass(frozen=True)
class CompiledPatchResult:
    valid: bool
    validation: BatchValidationResult
    footprint: PatchFootprint
    semantic_diff: SemanticDiffBundle
    promotion_checks: dict[str, dict[str, Any]]
    issues: list[BatchValidationIssue]


def _authorize(refs, old, existing, created, requested):
    for ref in sorted(refs):
        permitted = existing if ref in old else created
        if (permitted is not None and ref not in permitted) or (
            requested is not None and ref not in requested
        ):
            raise AppError.invalid("PATCH_UNAUTHORIZED_TARGET", ref)


def _safe_existing_refs(docs):
    """Read only identity slots before admission, never expressions or references to peers."""

    def rows(obj, key):
        values = obj.get(key) if isinstance(obj, dict) else None
        return [r for r in values if isinstance(r, dict)] if isinstance(values, list) else []

    def data(obj):
        extensions = rows(obj, "nonportable_extensions")
        return extensions[0].get("data") if extensions else None

    refs = set()

    def add(obj):
        if isinstance(obj, dict) and isinstance(obj.get("ref"), str):
            refs.add(obj["ref"])

    def annotations(obj):
        root = obj.get("annotations")
        return root.get("semantica") if isinstance(root, dict) else None

    for path, doc in docs.items():
        if not isinstance(doc, dict):
            continue
        if path.startswith("knowledge/"):
            add(doc)
        elif path.startswith("ontology/"):
            for c in rows(doc, "ontology"):
                add(annotations(c))
            for key in ("scenarios", "pending_metrics", "rules"):
                for row in rows(annotations(doc), key):
                    add(row)
        elif path.startswith("mappings/"):
            names = [
                d.get("name")
                for d in (doc.get("ontology_ref"), doc.get("semantic_model_ref"))
                if isinstance(d, dict)
            ]
            if len(names) == 2 and all(isinstance(v, str) for v in names):
                refs.add("mapping:" + ".".join(names))
            for key in ("bindings", "segments"):
                for row in rows(data(doc), key):
                    add(row)
        else:
            for join in rows(doc, "relationships"):
                add(data(join))
            for scope in [doc, *rows(doc, "datasets")]:
                for metric in rows(scope, "metrics"):
                    add(data(metric))
                if scope is doc or not all(isinstance(v.get("name"), str) for v in (doc, scope)):
                    continue
                name = doc["name"] + "." + scope["name"]
                refs.add("dataset:" + name)
                for field in rows(scope, "fields"):
                    if isinstance(field.get("name"), str):
                        refs.add("field:" + name + "." + field["name"])
    return refs


def _lookup_issues(docs, paths):
    """Diagnose malformed inputs only if lookup failed before overlay admission."""
    for path in sorted(paths):
        if path not in docs:
            continue
        layer = LAYERS[path.split("/")[0]]
        doc = docs[path]
        try:
            if layer == "knowledge":
                parsed = parse_topic(path, doc.get("markdown") if isinstance(doc, dict) else None)
                if parsed != doc:
                    raise Invalid("$", "专题内容与解析结果不一致")
            else:
                preflight(doc)
                TYPES[layer].model_validate(doc)
        except ValidationError as exc:
            for error in exc.errors(include_input=False):
                yield BatchValidationIssue(
                    path, location(error["loc"]), "SEMANTIC_SCHEMA_VIOLATION", error["msg"]
                )
        except Invalid as exc:
            yield BatchValidationIssue(path, exc.path, "SEMANTIC_SCHEMA_VIOLATION", str(exc))
        except (KeyError, IndexError, TypeError, AttributeError, ValueError) as exc:
            yield BatchValidationIssue(path, "$", "SEMANTIC_SCHEMA_VIOLATION", str(exc))


def _predicate_sources(dataset, text):
    for dialect in ("doris", "presto"):
        try:
            node = parse_one(text, read=dialect)
        except SqlglotError:
            continue
        return {f"field:{dataset}.{col.name}" for col in node.find_all(exp.Column) if not col.table}
    return {f"unresolved:{dataset}.predicate"}


def _upstream(assets, roots):
    index_dependencies(assets)
    for ref, asset in assets.items():
        if not asset.dataset or asset.kind not in {"binding", "segment", "metric"}:
            continue
        predicates = list(asset.payload.get("required_filters", []))
        if text := asset.payload.get("filter_predicate"):
            predicates.append(text)
        sources = set(asset.sources)
        for text in predicates:
            sources.update(_predicate_sources(asset.dataset, text))
        for source in sources - set(asset.sources):
            if source in assets:
                assets[source].reverse_refs.append(ref)
        asset.sources = sorted(sources)
    seen = set(roots)
    stack = list(seen & assets.keys())
    while stack:
        for source in assets[stack.pop()].sources:
            if source not in seen:
                seen.add(source)
                if source in assets:
                    stack.append(source)
    return seen


def _invalid(validation, writes, reads, checks):
    return CompiledPatchResult(
        False,
        validation,
        PatchFootprint(frozenset(), frozenset(writes), frozenset(reads - writes)),
        build_semantic_diff({}, {}, file_hashes={}),
        checks,
        validation.issues,
    )


def compile_evidence_only(
    baseline_files: Mapping[str, BaselineFileRecord],
    entries: list[EvidenceOnlyEntry],
    *,
    allowed_targets=None,
    allowed_file_paths=None,
) -> CompiledPatchResult:
    if not entries:
        raise AppError.invalid("EVIDENCE_ONLY_EMPTY", "纯证据事件不能为空")
    try:
        entries = [EvidenceOnlyEntry.model_validate(entry) for entry in entries]
    except ValidationError as exc:
        raise AppError.invalid("INVALID_EVIDENCE_ENTRY", "纯证据事件格式不正确") from exc
    CandidateTree(baseline_files)
    seen = set()
    for entry in entries:
        path = checked_path(entry.file_path)
        if allowed_file_paths is not None and path not in allowed_file_paths:
            raise AppError.invalid("PATCH_UNAUTHORIZED_PATH", path)
        if allowed_targets is not None and entry.ref not in allowed_targets:
            raise AppError.invalid("PATCH_UNAUTHORIZED_TARGET", entry.ref)
        key = (path, entry.ref, entry.evidence_id)
        if key in seen:
            raise AppError.invalid("DUPLICATE_EVIDENCE_ENTRY", entry.evidence_id)
        seen.add(key)
    try:
        for path in sorted({e.file_path for e in entries}):
            record = baseline_files.get(path)
            if record is None:
                raise AppError.invalid("SEMANTIC_ASSET_NOT_FOUND", path)
            parsed = load_zone_c(path, record.yaml_content)
            if parsed != record.structured_doc:
                raise AppError.invalid(
                    "SEMANTIC_SCHEMA_VIOLATION", f"{path}: 基线内容与结构化投影不一致"
                )
            if not path.endswith(".md"):
                preflight(parsed)
                TYPES[LAYERS[path.split("/")[0]]].model_validate(parsed)
        assets = build_assets(
            {p: f.structured_doc for p, f in baseline_files.items()}, include_yaml=False
        )
    except (
        KeyError,
        AttributeError,
        TypeError,
        ValueError,
        IndexError,
        StrictYamlError,
        ValidationError,
    ) as exc:
        raise AppError.invalid("SEMANTIC_SCHEMA_VIOLATION", "无法读取或核验基线资产") from exc
    for entry in entries:
        if entry.ref not in assets or assets[entry.ref].file_path != entry.file_path:
            raise AppError.invalid("SEMANTIC_ASSET_NOT_FOUND", entry.ref)
    hashes = {e.file_path: sha(baseline_files[e.file_path].yaml_content) for e in entries}
    diff = build_semantic_diff(assets, assets, file_hashes=hashes, evidence_only_entries=entries)
    footprint = PatchFootprint(frozenset(), frozenset(), frozenset(e.ref for e in entries))
    return CompiledPatchResult(True, BatchValidationResult(valid=True), footprint, diff, {}, [])


class SemanticPatchCompiler:
    compile_evidence_only = staticmethod(compile_evidence_only)

    def compile(
        self,
        baseline_files: Mapping[str, BaselineFileRecord],
        intent: PatchIntent,
        *,
        project_type="warehouse",
        allowed_targets: set[str] | None = None,
        allowed_new_refs: set[str] | None = None,
        allowed_file_paths: set[str] | None = None,
        pending_history=None,
        allow_pending_expansions: bool = False,
        evidence_only_entries: list[EvidenceOnlyEntry] | None = None,
    ) -> CompiledPatchResult:
        if evidence_only_entries:
            raise AppError.invalid("EVIDENCE_ONLY_MIXED_FORBIDDEN", "纯证据事件不可与文件变更混批")
        tree = CandidateTree(baseline_files)
        targets = set()
        for op in intent.operations:
            for path in operation_paths(op):
                targets.add(path)
                if allowed_file_paths is not None and path not in allowed_file_paths:
                    raise AppError.invalid("PATCH_UNAUTHORIZED_PATH", path)
        baseline = {p: f.structured_doc for p, f in baseline_files.items()}
        # Do not parse unrelated, potentially invalid peers before batch admission.
        restricted = allowed_targets is not None or allowed_new_refs is not None
        existing = (
            _safe_existing_refs({p: baseline[p] for p in targets & baseline.keys()})
            if restricted
            else {}
        )
        requested = (
            set(intent.authorized_targets) if intent.authorized_targets is not None else None
        )
        writes, reads = set(), set()
        checks = {}
        declared = set()
        for op in intent.operations:
            if isinstance(op, DeclarePendingMetric):
                declared.add(op.ref)
            if isinstance(op, PromotePendingMetric):
                try:
                    _authorize({op.ref}, existing, allowed_targets, allowed_new_refs, requested)
                except AppError as exc:
                    if exc.code == "PATCH_UNAUTHORIZED_TARGET":
                        issues = list(_lookup_issues(baseline, baseline.keys()))
                        if issues:
                            return _invalid(
                                BatchValidationResult(valid=False, issues=issues),
                                writes,
                                reads,
                                checks,
                            )
                    raise
                if op.ref in declared:
                    raise AppError.conflict("PROMOTION_MUTATED_PENDING", op.ref)
            try:
                effect = apply_operation(tree, op)
            except (KeyError, IndexError, TypeError, AttributeError):
                issues = list(_lookup_issues(baseline, baseline.keys()))
                if not issues:
                    raise
                return _invalid(
                    BatchValidationResult(valid=False, issues=issues), writes, reads, checks
                )
            except AppError as exc:
                if exc.code == "METRIC_DEPENDENCY_CHANGED" and isinstance(op, PromotePendingMetric):
                    issue = BatchValidationIssue(
                        op.semantic_model_file_path,
                        "metrics",
                        exc.code,
                        exc.message,
                        target_ref=op.ref,
                    )
                    return _invalid(
                        BatchValidationResult(valid=False, issues=[issue]), writes, reads, checks
                    )
                if exc.code in {
                    "PATCH_MISSING_METRIC_FIELDS",
                    "SEMANTIC_ASSET_NOT_FOUND",
                    "PENDING_METRIC_NOT_FOUND",
                }:
                    issues = list(_lookup_issues(baseline, baseline.keys()))
                    if issues:
                        return _invalid(
                            BatchValidationResult(valid=False, issues=issues),
                            writes,
                            reads,
                            checks,
                        )
                raise
            try:
                _authorize(
                    effect.written_refs, existing, allowed_targets, allowed_new_refs, requested
                )
            except AppError as exc:
                if exc.code == "PATCH_UNAUTHORIZED_TARGET":
                    issues = list(_lookup_issues(baseline, baseline.keys()))
                    if issues:
                        return _invalid(
                            BatchValidationResult(valid=False, issues=issues),
                            writes,
                            reads,
                            checks,
                        )
                raise
            if isinstance(op, (ReviseMetric, DefineDerivedMetric)) and any(
                getattr(op, key, None) is not None
                for key in (
                    "expression",
                    "required_filters",
                    "metric_variants",
                    "depends_on_metrics",
                    "unit",
                    "supported_dimensions",
                    "unsupported_dimensions",
                    "dimension_roles",
                )
            ):
                checks.pop(op.ref, None)
            writes.update(effect.written_refs)
            reads.update(effect.read_refs)
            checks.update(effect.promotion_checks)
        validation = tree.validate(
            project_type=project_type,
            pending_history=pending_history,
            allow_pending_expansions=allow_pending_expansions,
        )
        if not validation.valid:
            return _invalid(validation, writes, reads, checks)
        files = frozenset(f.file_path for f in validation.prepared_files)
        old = build_assets(baseline, include_yaml=False)
        candidate = baseline.copy()
        for file in validation.prepared_files:
            if file.operation == "delete":
                del candidate[file.file_path]
            else:
                candidate[file.file_path] = file.structured_doc
        new = build_assets(candidate, include_yaml=False)
        writes.update(item["ref"] for item in validation.impact_summary["changed_keys"])
        _authorize(writes, old, allowed_targets, allowed_new_refs, requested)
        roots = writes | reads
        reads.update(_upstream(old, roots), _upstream(new, roots))
        footprint = PatchFootprint(files, frozenset(writes), frozenset(reads - writes))
        hashes = {p: sha(f.yaml_content) for p, f in baseline_files.items()}
        hashes.update({f.file_path: f.content_sha256 for f in validation.prepared_files})
        diff = build_semantic_diff(
            old,
            new,
            file_hashes=hashes,
            promotion_checks=checks,
            promotions=validation.impact_summary.get("promotions", {}),
            validation=validation,
            baseline_docs=baseline,
            candidate_docs=candidate,
        )
        return CompiledPatchResult(True, validation, footprint, diff, checks, validation.issues)
