"""Copy-on-write Zone C overlay. Admission belongs exclusively to the batch validator."""

import re
from collections.abc import Mapping
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from typing import Any

from semantica_agent.core.errors import AppError

from .batch_validator import (
    BaselineFileRecord,
    BatchFileChangeInput,
    BatchValidationResult,
    validate_zone_c_batch_overlay,
)
from .native import Document, Invalid
from .topics import parse_topic
from .validator import render_canonical_yaml, validate_zone_c_path

type Doc = dict[str, Any]


def checked_path(path: str) -> str:
    validate_zone_c_path(path)
    if re.fullmatch(r"ontology/draft_[0-9a-f]+\.ontology\.yaml", path, re.I):
        raise AppError.invalid("DRAFT_PLACEHOLDER_FORBIDDEN", "禁止创建占位本体")
    return path


def _document(name, description):
    return Document(name=name, version="0.3.0.dev0", description=description).model_dump(
        exclude_none=True
    )


def new_ontology_doc(name: str, *, description: str | None = None) -> Doc:
    return dict(_document(name, description), ontology=[])


def new_semantic_model_doc(name: str, *, description: str | None = None) -> Doc:
    return dict(_document(name, description), datasets=[])


def new_mapping_doc(
    name: str, *, ontology_name: str, semantic_model_name: str, description: str | None = None
) -> Doc:
    return dict(
        _document(name, description),
        ontology_ref={"name": ontology_name},
        semantic_model_ref={"name": semantic_model_name},
        concept_mappings=[],
        nonportable_extensions=[
            dict(vendor_name="SEMANTICA", data=dict(schema_version=1, bindings=[], segments=[]))
        ],
    )


class CandidateTree:
    def __init__(self, baseline_files: Mapping[str, BaselineFileRecord]):
        self._baseline = dict(baseline_files)
        for path, record in self._baseline.items():
            if checked_path(path) != record.file_path:
                raise AppError.invalid("SEMANTIC_INVALID_PATH", "基线文件路径不一致")
        self._working_docs: dict[str, Doc] = {}
        self._operations: dict[str, str] = {}

    @classmethod
    def from_baseline_docs(cls, docs, *, commit_sha=None):
        return cls(
            {
                checked_path(p): BaselineFileRecord(
                    p,
                    d["markdown"] if p.endswith(".md") else render_canonical_yaml(d),
                    commit_sha,
                    d,
                )
                for p, d in docs.items()
            }
        )

    def has_file(self, path: str) -> bool:
        checked_path(path)
        return path in self._working_docs or (
            path in self._baseline and self._operations.get(path) != "delete"
        )

    def _require(self, path, *, create=False):
        if self.has_file(path) == create:
            if create:
                raise AppError.invalid("SEMANTIC_FILE_ALREADY_EXISTS", path)
            raise AppError.invalid("SEMANTIC_FILE_NOT_FOUND", path)

    def read_doc(self, path: str) -> Doc:
        self._require(path)
        return deepcopy(
            self._working_docs[path]
            if path in self._working_docs
            else self._baseline[path].structured_doc
        )

    def mutate_doc(self, path: str) -> Doc:
        self._require(path)
        if path.endswith(".md"):
            raise AppError.invalid("SEMANTIC_INVALID_PATH", "专题须通过 Markdown 更新")
        if path not in self._working_docs:
            self._working_docs[path] = self.read_doc(path)
            self._operations[path] = "update"
        return self._working_docs[path]

    def create_doc(self, path: str, doc: Doc) -> Doc:
        self._require(path, create=True)
        if path.endswith(".md"):
            raise AppError.invalid("SEMANTIC_INVALID_PATH", "专题须通过 Markdown 创建")
        self._working_docs[path] = deepcopy(doc)
        self._operations[path] = "create"
        return self._working_docs[path]

    def set_topic_markdown(self, path: str, markdown: str, *, create: bool = False) -> Doc:
        self._require(path, create=create)
        try:
            doc = parse_topic(path, markdown)
        except Invalid as exc:
            raise AppError.invalid("SEMANTIC_INVALID_MARKDOWN", str(exc)) from exc
        self._working_docs[path] = doc
        self._operations[path] = "update" if path in self._baseline else "create"
        return deepcopy(doc)

    def delete_doc(self, path: str) -> None:
        self._require(path)
        if path not in self._baseline:
            del self._working_docs[path], self._operations[path]
        elif path.endswith(".md"):
            self._working_docs.pop(path, None)
            self._operations[path] = "delete"
        else:
            raise AppError.invalid("SEMANTIC_INVALID_OPERATION", "仅允许删除专题")

    def find_ontology_by_name(self, name: str) -> Doc | None:
        for path in sorted(self._baseline.keys() | self._working_docs.keys()):
            if not path.startswith("ontology/") or not self.has_file(path):
                continue
            doc = (
                self._working_docs[path]
                if path in self._working_docs
                else self._baseline[path].structured_doc
            )
            if isinstance(doc, dict) and doc.get("name") == name:
                return deepcopy(doc)
        return None

    def original_pending(self, path: str, ref: str) -> Doc | None:
        record = self._baseline.get(checked_path(path))
        if record and isinstance(record.structured_doc, dict):
            ann = record.structured_doc.get("annotations")
            root = ann.get("semantica") if isinstance(ann, dict) else None
            if isinstance(root, dict):
                for item in root.get("pending_metrics") or []:
                    if isinstance(item, dict) and item.get("ref") == ref:
                        return deepcopy(item)
        return None

    @contextmanager
    def atomic_operation(self, paths: tuple[str, ...]):
        """Checkpoint only staged files this operation can touch. Baselines stay shared."""
        saved = {p: deepcopy(self._working_docs[p]) for p in paths if p in self._working_docs}
        operations = self._operations.copy()
        try:
            yield
        except BaseException:
            for path in paths:
                self._working_docs.pop(path, None)
            self._working_docs.update(saved)
            self._operations = operations
            raise

    def all_docs(self) -> dict[str, Doc]:
        return {
            p: self.read_doc(p)
            for p in sorted(self._baseline.keys() | self._working_docs.keys())
            if self.has_file(p)
        }

    def dirty_paths(self) -> tuple[str, ...]:
        return tuple(sorted(self._operations))

    def to_batch_changes(self) -> list[BatchFileChangeInput]:
        changes = []
        for path in self.dirty_paths():
            op = self._operations[path]
            doc = self._working_docs.get(path)
            if path.endswith(".md"):
                changes.append(
                    BatchFileChangeInput(path, op, yaml_content=doc["markdown"] if doc else None)
                )
            else:
                changes.append(BatchFileChangeInput(path, op, structured_doc=deepcopy(doc)))
        return changes

    def validate(
        self,
        *,
        project_type: str = "warehouse",
        pending_history=None,
        allow_pending_expansions: bool = False,
    ) -> BatchValidationResult:
        result = validate_zone_c_batch_overlay(
            baseline_files=self._baseline,
            project_type=project_type,
            changes=self.to_batch_changes(),
            pending_history=pending_history,
            allow_pending_expansions=allow_pending_expansions,
        )
        return replace(result, impact_summary=deepcopy(result.impact_summary))
