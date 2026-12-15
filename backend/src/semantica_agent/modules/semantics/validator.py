"""Strict YAML parsing, schema verification, and cross-layer semantic validator for Zone C."""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from jsonschema import Draft202012Validator, ValidationError

from semantica_agent.core.errors import AppError

from .extensions import DimensionPaths, check_extensions
from .lifecycle import check_retirements, effective_tree, entries

ALLOWED_TOP_DIRS = frozenset(
    {"ontology", "semantic", "mappings", "overrides", "templates", "scenarios"}
)
LAYER_VERSION_MAP: dict[str, int] = {
    "ontology": 3,
    "mapping": 1,
    "semantic": 2,
    "scenario": 1,
}
DIR_EXPECTED_LAYER: dict[str, str] = {
    "ontology": "ontology",
    "mappings": "mapping",
    "semantic": "semantic",
    "scenarios": "scenario",
}

FORBIDDEN_VERIFICATION_KEYS = frozenset(
    {
        "verified",
        "is_verified",
        "validation_status",
        "approved",
        "certification",
        "self_certified",
    }
)
ONTOLOGY_FORBIDDEN_PHYSICAL_KEYS = frozenset(
    {
        "table_ref",
        "column",
        "columns",
        "maps_to",
        "maps_to_b_zone",
        "base_table_refs",
        "dataset",
        "datasets",
        "filter_predicate",
        "composite_keys",
        "join_keys",
        "joins",
    }
)
ONTOLOGY_FORBIDDEN_FORMULA_KEYS = frozenset(
    {
        "expression",
        "sql",
        "aggregation",
        "formula",
        "agg_formula",
        "dialect_expressions",
        "metric_variants",
    }
)

_THREE_PART_TABLE_RE = re.compile(r"\b[a-zA-Z_]\w*\.[a-zA-Z_]\w*\.[a-zA-Z_]\w*\b")
_AGG_TEXT_RE = re.compile(r"\b(?:SUM|COUNT|AVG|MIN|MAX|AGG)\s*\(", re.IGNORECASE)
_AGG_CALL_RE = re.compile(r"\bAGG\s*\(\s*([a-z][a-z0-9_]*)\s*\.\s*([a-z][a-z0-9_]*)\s*\)")
_ANY_AGG_RE = re.compile(r"\bAGG\s*\(")
_UNSAFE_SQL_RE = re.compile(
    r"(;|--|/\*|\*/|\b(?:SELECT|INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|UNION|WITH)\b)",
    re.IGNORECASE,
)
_STRING_LITERAL_RE = re.compile(r"'(?:[^'\\]|\\.)*'")
_PARAM_PLACEHOLDER_RE = re.compile(r":[a-zA-Z_][a-zA-Z0-9_]*")
_NUMERIC_AGG_CALL_RE = re.compile(
    r"\b(?:SUM|AVG)\s*\(\s*(?:DISTINCT\s+)?([a-zA-Z_][a-zA-Z0-9_]*)\s*\)",
    re.IGNORECASE,
)
_NON_NUMERIC_FIELD_TYPES = frozenset(
    {"string", "varchar", "text", "boolean", "bool", "date", "timestamp"}
)
_IDENT_RE = re.compile(r"\b([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)*)\b")

_ALLOWED_SQL_KEYWORDS = frozenset(
    {
        "SUM",
        "COUNT",
        "AVG",
        "MIN",
        "MAX",
        "ROUND",
        "COALESCE",
        "NULLIF",
        "ABS",
        "FLOOR",
        "CEIL",
        "CEILING",
        "CAST",
        "CASE",
        "WHEN",
        "THEN",
        "ELSE",
        "END",
        "AS",
        "AND",
        "OR",
        "NOT",
        "IS",
        "NULL",
        "IN",
        "BETWEEN",
        "LIKE",
        "ILIKE",
        "TRUE",
        "FALSE",
        "DISTINCT",
        "IF",
        "LEAST",
        "GREATEST",
        "OVER",
        "PARTITION",
        "BY",
        "ORDER",
        "DECIMAL",
        "NUMERIC",
        "INT",
        "INTEGER",
        "BIGINT",
        "DOUBLE",
        "FLOAT",
        "VARCHAR",
        "STRING",
        "BOOLEAN",
        "DATE",
        "TIMESTAMP",
        "ANY",
        "ALL",
        "DIV",
        "MOD",
    }
)


@dataclass(frozen=True)
class ValidationIssue:
    """Single structured validation error with field path, stable code, and message."""

    path: str
    code: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


@dataclass
class ValidationOutcome:
    """Result of validating a Zone C file payload."""

    valid: bool
    layer: str | None
    template_version: int | None
    issues: list[ValidationIssue]
    structured_doc: dict[str, Any] | None = None
    normalized_yaml: str | None = None


class StrictYamlError(Exception):
    """Raised on syntax, multi-document, or duplicate-key YAML violations."""

    def __init__(self, *, code: str, path: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.path = path
        self.message = message


class StrictDuplicateKeyLoader(yaml.SafeLoader):
    """YAML SafeLoader that rejects duplicate mapping keys at every nesting depth."""


def _construct_strict_mapping(
    loader: StrictDuplicateKeyLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            line = getattr(key_node.start_mark, "line", 0) + 1
            raise StrictYamlError(
                code="SEMANTIC_DUPLICATE_KEY",
                path=f"line:{line}",
                message=f"Duplicate YAML key '{key}' detected at line {line}",
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


StrictDuplicateKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_strict_mapping,
)


class _MultilineSafeDumper(yaml.SafeDumper):
    """YAML dumper preserving multiline SQL formulas using literal block scalars (`|`)."""


def _str_representer(dumper: yaml.SafeDumper, data: str) -> yaml.ScalarNode:
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


_MultilineSafeDumper.add_representer(str, _str_representer)


def render_canonical_yaml(doc: dict[str, Any]) -> str:
    """Serialize structured Zone C asset to canonical YAML preserving multiline expressions."""
    return yaml.dump(
        doc,
        Dumper=_MultilineSafeDumper,
        sort_keys=False,
        allow_unicode=True,
        default_flow_style=False,
        width=120,
    )


@lru_cache(maxsize=1)
def load_assets_schema() -> dict[str, Any]:
    """Load the vendored JSON Schema (`assets.schema.yaml`)."""
    schema_path = Path(__file__).with_name("assets.schema.yaml")
    raw = yaml.safe_load(schema_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise RuntimeError("Bundled assets.schema.yaml did not parse into an object")
    return raw


def _build_layer_validator(layer: str) -> Draft202012Validator:
    schema = load_assets_schema()
    subschema = {
        "$schema": schema.get("$schema"),
        "$defs": schema["$defs"],
        "$ref": f"#/$defs/{layer}",
    }
    return Draft202012Validator(subschema)


def validate_zone_c_path(raw_path: str) -> str:
    """Validate and normalize a Zone C repository relative path."""
    if not isinstance(raw_path, str):
        raise AppError(
            status_code=422,
            code="SEMANTIC_INVALID_PATH",
            message="file_path must be a string",
        )
    cleaned = raw_path.strip()
    if not cleaned:
        raise AppError(
            status_code=422,
            code="SEMANTIC_INVALID_PATH",
            message="file_path cannot be empty",
        )
    if "\x00" in cleaned or any(ord(ch) < 32 for ch in cleaned):
        raise AppError(
            status_code=422,
            code="SEMANTIC_INVALID_PATH",
            message="file_path contains control characters",
        )
    if "\\" in cleaned or cleaned.startswith("/") or cleaned.endswith("/") or "//" in cleaned:
        raise AppError(
            status_code=422,
            code="SEMANTIC_INVALID_PATH",
            message=f"Illegal Zone C file path '{cleaned}'",
        )
    parts = cleaned.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise AppError(
            status_code=422,
            code="SEMANTIC_INVALID_PATH",
            message=f"Path traversal or empty segment is forbidden in '{cleaned}'",
        )
    if parts[0] not in ALLOWED_TOP_DIRS:
        allowed_txt = ", ".join(sorted(ALLOWED_TOP_DIRS))
        raise AppError(
            status_code=422,
            code="SEMANTIC_INVALID_PATH",
            message=f"Top-level directory '{parts[0]}' must be one of: {allowed_txt}",
        )
    if len(parts) < 2 or not (cleaned.endswith(".yaml") or cleaned.endswith(".yml")):
        raise AppError(
            status_code=422,
            code="SEMANTIC_INVALID_PATH",
            message="Zone C asset path must end with .yaml or .yml inside an allowed folder",
        )
    return cleaned


def require_writable_zone_c_path(raw_path: str) -> str:
    """Scenario v1 is restricted to the dedicated draft and manual review workflows."""
    path = validate_zone_c_path(raw_path)
    if path.startswith("scenarios/"):
        raise AppError(
            status_code=422,
            code="SCENARIO_VALIDATION_ONLY",
            message="业务场景须使用场景草稿或手工审校入口",
        )
    return path


def load_strict_yaml(yaml_content: str) -> dict[str, Any]:
    """Parse single-document YAML strictly, rejecting duplicate keys and multi-doc streams."""
    if not isinstance(yaml_content, str) or not yaml_content.strip():
        raise StrictYamlError(
            code="SEMANTIC_INVALID_YAML",
            path="$",
            message="YAML content cannot be empty",
        )
    try:
        docs = list(yaml.load_all(yaml_content, Loader=StrictDuplicateKeyLoader))
    except StrictYamlError:
        raise
    except yaml.YAMLError as exc:
        raise StrictYamlError(
            code="SEMANTIC_INVALID_YAML",
            path="$",
            message=f"Malformed YAML syntax: {exc}",
        ) from exc

    if len(docs) > 1:
        raise StrictYamlError(
            code="SEMANTIC_MULTI_DOC_NOT_ALLOWED",
            path="$",
            message="Each Zone C file must contain exactly one YAML document",
        )
    parsed = docs[0] if docs else None
    if not isinstance(parsed, dict):
        raise StrictYamlError(
            code="SEMANTIC_SCHEMA_VIOLATION",
            path="$",
            message="Top-level YAML value must be a mapping object",
        )
    return parsed


def _format_error_path(path_parts: list[Any] | tuple[Any, ...]) -> str:
    if not path_parts:
        return "$"
    out = ""
    for item in path_parts:
        if isinstance(item, int):
            out += f"[{item}]"
        else:
            out = f"{out}.{item}" if out else str(item)
    return out


def _scan_forbidden_keys(
    node: Any,
    *,
    path: str,
    forbidden_keys: frozenset[str],
    code: str,
    message_prefix: str,
    issues: list[ValidationIssue],
) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            child_path = f"{path}.{key}" if path != "$" else str(key)
            if str(key) in forbidden_keys:
                issues.append(
                    ValidationIssue(
                        path=child_path,
                        code=code,
                        message=f"{message_prefix}: forbidden key '{key}'",
                    )
                )
            _scan_forbidden_keys(
                value,
                path=child_path,
                forbidden_keys=forbidden_keys,
                code=code,
                message_prefix=message_prefix,
                issues=issues,
            )
    elif isinstance(node, list):
        for idx, item in enumerate(node):
            _scan_forbidden_keys(
                item,
                path=f"{path}[{idx}]",
                forbidden_keys=forbidden_keys,
                code=code,
                message_prefix=message_prefix,
                issues=issues,
            )


def _check_ontology_text_leaks(doc: dict[str, Any], issues: list[ValidationIssue]) -> None:
    concepts = doc.get("concepts")
    if not isinstance(concepts, list):
        return
    for idx, concept in enumerate(concepts):
        if not isinstance(concept, dict):
            continue
        base_path = f"concepts[{idx}]"
        text_fields: list[tuple[str, str]] = []
        for field_name in ("display_name", "description"):
            val = concept.get(field_name)
            if isinstance(val, str):
                text_fields.append((f"{base_path}.{field_name}", val))
        for b_idx, note in enumerate(concept.get("boundary_notes") or []):
            if isinstance(note, str):
                text_fields.append((f"{base_path}.boundary_notes[{b_idx}]", note))
        for r_idx, rel in enumerate(concept.get("relations") or []):
            if isinstance(rel, dict) and isinstance(rel.get("verbalizes"), str):
                text_fields.append(
                    (f"{base_path}.relations[{r_idx}].verbalizes", rel["verbalizes"])
                )

        for fld_path, text in text_fields:
            if _THREE_PART_TABLE_RE.search(text):
                issues.append(
                    ValidationIssue(
                        path=fld_path,
                        code="SEMANTIC_ONTOLOGY_FORBIDDEN_PHYSICAL",
                        message=(
                            "Ontology definitions must not reference 3-part physical table names"
                        ),
                    )
                )
            if _AGG_TEXT_RE.search(text):
                issues.append(
                    ValidationIssue(
                        path=fld_path,
                        code="SEMANTIC_ONTOLOGY_FORBIDDEN_FORMULA",
                        message="Ontology definitions must not embed SQL aggregate formulas",
                    )
                )


def _merge_project_symbols(
    *,
    current_path: str,
    current_doc: dict[str, Any],
    peer_docs: dict[str, dict[str, Any]],
) -> tuple[
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
    dict[str, dict[str, Any]],
]:
    """Build project-wide entity symbols excluding the prior copy of `current_path`."""
    concepts: dict[str, dict[str, Any]] = {}
    datasets: dict[str, dict[str, Any]] = {}
    metrics: dict[str, dict[str, Any]] = {}
    bindings: dict[str, dict[str, Any]] = {}

    ordered_docs = [
        (p, d) for p, d in sorted(peer_docs.items()) if p != current_path and isinstance(d, dict)
    ]
    ordered_docs.append((current_path, current_doc))

    for src_path, doc in ordered_docs:
        layer = doc.get("layer")
        if layer == "ontology" and isinstance(doc.get("concepts"), list):
            for c in doc["concepts"]:
                if isinstance(c, dict) and isinstance(c.get("ref"), str):
                    concepts[c["ref"]] = {**c, "_file_path": src_path}
        elif layer == "mapping":
            if isinstance(doc.get("datasets"), list):
                for ds in doc["datasets"]:
                    if isinstance(ds, dict) and isinstance(ds.get("name"), str):
                        datasets[ds["name"]] = {**ds, "_file_path": src_path}
            if isinstance(doc.get("concept_mappings"), list):
                for b in doc["concept_mappings"]:
                    if isinstance(b, dict) and isinstance(b.get("ref"), str):
                        bindings[b["ref"]] = {**b, "_file_path": src_path}
        elif layer == "semantic" and isinstance(doc.get("metrics"), list):
            for m in doc["metrics"]:
                if isinstance(m, dict) and isinstance(m.get("ref"), str):
                    metrics[m["ref"]] = {**m, "_file_path": src_path}
    return concepts, datasets, metrics, bindings


def _check_ontology_semantics(
    *,
    current_path: str,
    doc: dict[str, Any],
    peer_docs: dict[str, dict[str, Any]],
    concepts: dict[str, dict[str, Any]],
    issues: list[ValidationIssue],
) -> None:
    peer_concept_refs: set[str] = set()
    for path, pdoc in peer_docs.items():
        if path != current_path and isinstance(pdoc, dict) and pdoc.get("layer") == "ontology":
            for c in pdoc.get("concepts") or []:
                if isinstance(c, dict) and isinstance(c.get("ref"), str):
                    peer_concept_refs.add(c["ref"])

    seen_in_doc: set[str] = set()
    for idx, c in enumerate(doc.get("concepts") or []):
        if not isinstance(c, dict):
            continue
        ref = c.get("ref")
        if not isinstance(ref, str):
            continue
        if ref in seen_in_doc or ref in peer_concept_refs:
            issues.append(
                ValidationIssue(
                    path=f"concepts[{idx}].ref",
                    code="SEMANTIC_DUPLICATE_REF",
                    message=f"Duplicate concept ref '{ref}' in project",
                )
            )
        seen_in_doc.add(ref)

        if c.get("concept_type") == "EntityType":
            relations = c.get("relations") or []
            rel_by_name = {}
            for rel_idx, relation in enumerate(relations):
                if not isinstance(relation, dict) or relation.get("type") != "identified-by":
                    continue
                name = relation.get("name")
                if not isinstance(name, str):
                    continue
                if name in rel_by_name:
                    issues.append(
                        ValidationIssue(
                            path=f"concepts[{idx}].relations[{rel_idx}].name",
                            code="SEMANTIC_DUPLICATE_REF",
                            message="An identifier must resolve to exactly one relation",
                        )
                    )
                rel_by_name[name] = relation
            for id_idx, id_name in enumerate(c.get("identify_by") or []):
                rel = rel_by_name.get(id_name)
                if rel is None:
                    issues.append(
                        ValidationIssue(
                            path=f"concepts[{idx}].identify_by[{id_idx}]",
                            code="SEMANTIC_IDENTIFY_BY_TARGET_NOT_VALUE_TYPE",
                            message=(
                                f"identify_by '{id_name}' lacks matching 'identified-by' relation"
                            ),
                        )
                    )
                    continue
                target_ref = rel.get("target")
                target_concept = concepts.get(target_ref) if isinstance(target_ref, str) else None
                if target_concept is None or target_concept.get("concept_type") != "ValueType":
                    issues.append(
                        ValidationIssue(
                            path=f"concepts[{idx}].identify_by[{id_idx}]",
                            code="SEMANTIC_IDENTIFY_BY_TARGET_NOT_VALUE_TYPE",
                            message=(
                                f"identify_by '{id_name}' target '{target_ref}' "
                                "must resolve to a ValueType concept"
                            ),
                        )
                    )


_SQL_FUNCTIONS = frozenset(
    "SUM COUNT AVG MIN MAX ROUND COALESCE NULLIF "
    "ABS FLOOR CEIL CEILING CAST IF LEAST GREATEST".split()
)


def logical_fields(sql_text: str) -> set[str]:
    """Distinguish e.g. COUNT(field) from a logical field named count."""
    cleaned = _PARAM_PLACEHOLDER_RE.sub(" ", _STRING_LITERAL_RE.sub(" ", sql_text))
    names = set()
    for match in _IDENT_RE.finditer(cleaned):
        token = match.group()
        upper = token.upper()
        if upper in _SQL_FUNCTIONS:
            if cleaned[match.end() :].lstrip().startswith("("):
                continue
        elif upper in _ALLOWED_SQL_KEYWORDS:
            continue
        names.add(token)
    return names


# Restricted mapping predicates use scalar comparisons, joined by boolean operators.
_OPERAND = r"(?:'(?:(?:''|[^'\\])|\\.)*'|:?[a-zA-Z_]\w*|[-+]?\d+(?:\.\d+)?)"
_COMPARISON = re.compile(
    rf"{_OPERAND}\s*(?:"
    rf"(?:<>|!=|>=|<=|=|<|>|\b(?:NOT\s+)?I?LIKE\b)\s*{_OPERAND}"
    rf"|\bIS\s+(?:NOT\s+)?(?:NULL|TRUE|FALSE)\b"
    rf"|\b(?:NOT\s+)?BETWEEN\s+{_OPERAND}\s+AND\s+{_OPERAND}"
    rf"|\b(?:NOT\s+)?IN\s*\(\s*{_OPERAND}(?:\s*,\s*{_OPERAND})*\s*\))",
    re.I,
)
_BOOLEAN_TOKEN = re.compile(r"\b(?:AND|OR|NOT)\b|[()]", re.I)


def _valid_predicate(text: str) -> bool:
    text = text.strip()
    pos = depth = 0
    expect_term = True
    while pos < len(text):
        if text[pos].isspace():
            pos += 1
            continue
        if expect_term and (comparison := _COMPARISON.match(text, pos)):
            pos = comparison.end()
            expect_term = False
            continue
        op = _BOOLEAN_TOKEN.match(text, pos)
        if not op:
            return False
        token = op.group().upper()
        if expect_term and token in {"NOT", "("}:
            depth += int(token == "(")
        elif not expect_term and token == ")" and depth:
            depth -= 1
        elif not expect_term and token in {"AND", "OR"}:
            expect_term = True
        else:
            return False
        pos = op.end()
    return depth == 0 and not expect_term


def numeric_aggregate_fields(sql_text: str) -> set[str]:
    """Include arithmetic and nested calls inside SUM and AVG, ignoring quoted text."""
    cleaned = _STRING_LITERAL_RE.sub(" ", sql_text)
    names = set()
    depth = 0
    start = 0
    for match in re.finditer(r"\b(?:SUM|AVG)\s*\(|[()]", cleaned, re.I):
        token = match.group()
        if depth == 0:
            if token.endswith("(") and token != "(":
                depth = 1
                start = match.end()
        elif token.endswith("("):
            depth += 1
        else:
            depth -= 1
            if depth == 0:
                names.update(logical_fields(cleaned[start : match.start()]))
    return names


def identifier_fields(
    concept: dict[str, Any],
    dataset: dict[str, Any],
    bindings: dict[tuple[str, str, str], str],
    role: str = "default",
) -> list[str | None]:
    """Resolve ordered identifiers by explicit value binding, then logical field name."""
    targets = {
        r["name"]: r.get("target")
        for r in concept.get("relations") or []
        if isinstance(r, dict)
        and r.get("type") == "identified-by"
        and isinstance(r.get("name"), str)
    }
    fields = dataset.get("fields", {})
    return [
        bindings.get((dataset["name"], targets.get(key), role), key if key in fields else None)
        for key in concept.get("identify_by") or []
    ]


def active_default_join(join: dict[str, Any]) -> bool:
    return join.get("is_default_join") is True and "deprecated" not in join


def _check_mapping_semantics(
    *,
    current_path: str,
    doc: dict[str, Any],
    peer_docs: dict[str, dict[str, Any]],
    concepts: dict[str, dict[str, Any]],
    datasets: dict[str, dict[str, Any]],
    bindings: dict[str, dict[str, Any]],
    issues: list[ValidationIssue],
) -> None:
    default_join_counts: dict[tuple[str, str], int] = {}
    peer_dataset_names: set[str] = set()
    peer_binding_refs: set[str] = set()
    peer_join_refs: set[str] = set()
    peer_ds_concept_pairs: set[tuple[str, str, str]] = set()
    for path, pdoc in peer_docs.items():
        if path != current_path and isinstance(pdoc, dict) and pdoc.get("layer") == "mapping":
            for ds in pdoc.get("datasets") or []:
                if isinstance(ds, dict) and isinstance(ds.get("name"), str):
                    peer_dataset_names.add(ds["name"])
            for b in pdoc.get("concept_mappings") or []:
                if isinstance(b, dict):
                    if isinstance(b.get("ref"), str):
                        peer_binding_refs.add(b["ref"])
                    if isinstance(b.get("dataset"), str) and isinstance(b.get("concept_ref"), str):
                        peer_ds_concept_pairs.add(
                            (b["dataset"], b["concept_ref"], str(b.get("role_alias", "default")))
                        )
            for j in pdoc.get("joins") or []:
                if isinstance(j, dict) and isinstance(j.get("ref"), str):
                    peer_join_refs.add(j["ref"])
                    if (
                        active_default_join(j)
                        and isinstance(j.get("from"), str)
                        and isinstance(j.get("to"), str)
                    ):
                        default_join_counts[(j["from"], j["to"])] = 1

    local_datasets: dict[str, dict[str, Any]] = {}
    for idx, ds in enumerate(doc.get("datasets") or []):
        if not isinstance(ds, dict):
            continue
        name = ds.get("name")
        if isinstance(name, str):
            if name in local_datasets or name in peer_dataset_names:
                issues.append(
                    ValidationIssue(
                        path=f"datasets[{idx}].name",
                        code="SEMANTIC_DUPLICATE_DATASET",
                        message=f"Duplicate logical dataset '{name}'",
                    )
                )
            local_datasets[name] = ds
        fields = ds.get("fields") or {}
        if isinstance(fields, dict):
            for g_idx, g_field in enumerate(ds.get("grain") or []):
                if g_field not in fields:
                    issues.append(
                        ValidationIssue(
                            path=f"datasets[{idx}].grain[{g_idx}]",
                            code="SEMANTIC_UNKNOWN_DATASET_FIELD",
                            message=f"Grain field '{g_field}' is not declared in dataset fields",
                        )
                    )

    has_ontology_peers = any(
        isinstance(pdoc, dict) and pdoc.get("layer") == "ontology" for pdoc in peer_docs.values()
    )
    bound_fields = {
        (b["dataset"], b["concept_ref"], str(b.get("role_alias", "default"))): b["field"]
        for b in bindings.values()
        if all(isinstance(b.get(key), str) for key in ("dataset", "concept_ref", "field"))
    }
    seen_bindings: set[str] = set()
    seen_pairs: set[tuple[str, str, str]] = set(peer_ds_concept_pairs)
    for idx, b in enumerate(doc.get("concept_mappings") or []):
        if not isinstance(b, dict):
            continue
        b_ref = b.get("ref")
        if isinstance(b_ref, str):
            if b_ref in seen_bindings or b_ref in peer_binding_refs:
                issues.append(
                    ValidationIssue(
                        path=f"concept_mappings[{idx}].ref",
                        code="SEMANTIC_DUPLICATE_REF",
                        message=f"Duplicate binding ref '{b_ref}'",
                    )
                )
            seen_bindings.add(b_ref)

        ds_name = b.get("dataset")
        fld_name = b.get("field")
        concept_ref = b.get("concept_ref")
        ds_obj = datasets.get(ds_name) if isinstance(ds_name, str) else None
        if ds_obj is None:
            issues.append(
                ValidationIssue(
                    path=f"concept_mappings[{idx}].dataset",
                    code="SEMANTIC_UNKNOWN_DATASET",
                    message=f"Binding references unknown dataset '{ds_name}'",
                )
            )
        else:
            ds_fields = ds_obj.get("fields") or {}
            if isinstance(fld_name, str) and fld_name not in ds_fields:
                issues.append(
                    ValidationIssue(
                        path=f"concept_mappings[{idx}].field",
                        code="SEMANTIC_UNKNOWN_DATASET_FIELD",
                        message=f"Field '{fld_name}' is not declared in dataset '{ds_name}'",
                    )
                )

        if isinstance(ds_name, str) and isinstance(concept_ref, str):
            pair = (ds_name, concept_ref, str(b.get("role_alias", "default")))
            if pair in seen_pairs:
                issues.append(
                    ValidationIssue(
                        path=f"concept_mappings[{idx}].concept_ref",
                        code="SEMANTIC_DUPLICATE_BINDING",
                        message=f"Dataset '{ds_name}' already binds concept '{concept_ref}'",
                    )
                )
            seen_pairs.add(pair)

        pred = b.get("filter_predicate")
        if isinstance(pred, str) and _UNSAFE_SQL_RE.search(pred):
            issues.append(
                ValidationIssue(
                    path=f"concept_mappings[{idx}].filter_predicate",
                    code="SEMANTIC_UNSAFE_EXPRESSION",
                    message="filter_predicate contains disallowed SQL statement or comment tokens",
                )
            )
        elif isinstance(pred, str) and not _valid_predicate(pred):
            issues.append(
                ValidationIssue(
                    path=f"concept_mappings[{idx}].filter_predicate",
                    code="SEMANTIC_INVALID_PREDICATE",
                    message="请使用完整的比较条件，可用 AND、OR、NOT 和括号组合",
                )
            )
        elif isinstance(pred, str) and ds_obj is not None:
            _check_atomic_sql_identifiers(
                sql_text=pred,
                fld_path=f"concept_mappings[{idx}].filter_predicate",
                dataset_name=ds_name,
                datasets=datasets,
                issues=issues,
            )

        if isinstance(concept_ref, str) and concept_ref in concepts:
            c_obj = concepts[concept_ref]
            if c_obj.get("concept_type") == "EntityType":
                comp_keys = b.get("composite_keys")
                expected_len = len(c_obj.get("identify_by") or [])
                if not isinstance(comp_keys, list) or len(comp_keys) != expected_len:
                    issues.append(
                        ValidationIssue(
                            path=f"concept_mappings[{idx}].composite_keys",
                            code="SEMANTIC_COMPOSITE_KEYS_MISMATCH",
                            message=(
                                f"EntityType '{concept_ref}' requires {expected_len} "
                                "composite_keys aligned with identify_by"
                            ),
                        )
                    )
                elif ds_obj is not None:
                    ds_fields = ds_obj.get("fields") or {}
                    expected = identifier_fields(
                        c_obj, ds_obj, bound_fields, str(b.get("role_alias", "default"))
                    )
                    for k_idx, key_field in enumerate(comp_keys):
                        if expected[k_idx] is not None and key_field != expected[k_idx]:
                            issues.append(
                                ValidationIssue(
                                    path=f"concept_mappings[{idx}].composite_keys[{k_idx}]",
                                    code="SEMANTIC_COMPOSITE_KEYS_MISMATCH",
                                    message="Composite key order must match identify_by",
                                )
                            )
                        if key_field not in ds_fields:
                            issues.append(
                                ValidationIssue(
                                    path=f"concept_mappings[{idx}].composite_keys[{k_idx}]",
                                    code="SEMANTIC_COMPOSITE_KEYS_MISMATCH",
                                    message=(
                                        f"composite_keys item '{key_field}' is not in "
                                        f"dataset '{ds_name}' fields"
                                    ),
                                )
                            )
        elif has_ontology_peers and isinstance(concept_ref, str):
            issues.append(
                ValidationIssue(
                    path=f"concept_mappings[{idx}].concept_ref",
                    code="SEMANTIC_UNKNOWN_CONCEPT_REF",
                    message=f"Binding references unknown concept '{concept_ref}'",
                )
            )

    seen_joins: set[str] = set()
    for idx, j in enumerate(doc.get("joins") or []):
        if not isinstance(j, dict):
            continue
        j_ref = j.get("ref")
        if isinstance(j_ref, str):
            if j_ref in seen_joins or j_ref in peer_join_refs:
                issues.append(
                    ValidationIssue(
                        path=f"joins[{idx}].ref",
                        code="SEMANTIC_DUPLICATE_REF",
                        message=f"Duplicate join ref '{j_ref}'",
                    )
                )
            seen_joins.add(j_ref)

        src = j.get("from")
        dst = j.get("to")
        if src == dst and isinstance(src, str):
            issues.append(
                ValidationIssue(
                    path=f"joins[{idx}].to",
                    code="SEMANTIC_INVALID_JOIN",
                    message="Self-join on the same dataset name is disallowed",
                )
            )
        src_ds = datasets.get(src) if isinstance(src, str) else None
        dst_ds = datasets.get(dst) if isinstance(dst, str) else None
        if src_ds is None:
            issues.append(
                ValidationIssue(
                    path=f"joins[{idx}].from",
                    code="SEMANTIC_UNKNOWN_DATASET",
                    message=f"Join references unknown dataset '{src}'",
                )
            )
        if dst_ds is None:
            issues.append(
                ValidationIssue(
                    path=f"joins[{idx}].to",
                    code="SEMANTIC_UNKNOWN_DATASET",
                    message=f"Join references unknown dataset '{dst}'",
                )
            )
        if src_ds is not None and dst_ds is not None:
            src_fields = src_ds.get("fields") or {}
            dst_fields = dst_ds.get("fields") or {}
            pairs = list(j.get("join_keys") or [])
            if isinstance(j.get("partition_alignment"), dict):
                pairs.append(j["partition_alignment"])
            for side in ("from", "to"):
                keys = [
                    p[side] for p in pairs if isinstance(p, dict) and isinstance(p.get(side), str)
                ]
                if len(keys) != len(set(keys)):
                    issues.append(
                        ValidationIssue(
                            path=f"joins[{idx}].join_keys",
                            code="SEMANTIC_INVALID_JOIN",
                            message=f"Repeated '{side}' join key or partition",
                        )
                    )
            for p_idx, pair_obj in enumerate(j.get("join_keys") or []):
                if isinstance(pair_obj, dict):
                    if pair_obj.get("from") not in src_fields:
                        issues.append(
                            ValidationIssue(
                                path=f"joins[{idx}].join_keys[{p_idx}].from",
                                code="SEMANTIC_UNKNOWN_DATASET_FIELD",
                                message=f"Join key '{pair_obj.get('from')}' missing in '{src}'",
                            )
                        )
                    if pair_obj.get("to") not in dst_fields:
                        issues.append(
                            ValidationIssue(
                                path=f"joins[{idx}].join_keys[{p_idx}].to",
                                code="SEMANTIC_UNKNOWN_DATASET_FIELD",
                                message=f"Join key '{pair_obj.get('to')}' missing in '{dst}'",
                            )
                        )
            pa = j.get("partition_alignment")
            if isinstance(pa, dict):
                if pa.get("from") not in src_fields:
                    issues.append(
                        ValidationIssue(
                            path=f"joins[{idx}].partition_alignment.from",
                            code="SEMANTIC_UNKNOWN_DATASET_FIELD",
                            message=f"Partition key '{pa.get('from')}' missing in '{src}'",
                        )
                    )
                if pa.get("to") not in dst_fields:
                    issues.append(
                        ValidationIssue(
                            path=f"joins[{idx}].partition_alignment.to",
                            code="SEMANTIC_UNKNOWN_DATASET_FIELD",
                            message=f"Partition key '{pa.get('to')}' missing in '{dst}'",
                        )
                    )

        if active_default_join(j) and isinstance(src, str) and isinstance(dst, str):
            pair_key = (src, dst)
            default_join_counts[pair_key] = default_join_counts.get(pair_key, 0) + 1
            if default_join_counts[pair_key] > 1:
                issues.append(
                    ValidationIssue(
                        path=f"joins[{idx}].is_default_join",
                        code="SEMANTIC_MULTIPLE_DEFAULT_JOINS",
                        message=f"Multiple default joins declared for ({src} -> {dst})",
                    )
                )


def _check_atomic_sql_identifiers(
    *,
    sql_text: str,
    fld_path: str,
    dataset_name: str | None,
    datasets: dict[str, dict[str, Any]],
    issues: list[ValidationIssue],
) -> None:
    if _ANY_AGG_RE.search(sql_text):
        issues.append(
            ValidationIssue(
                path=fld_path,
                code="SEMANTIC_ATOMIC_FORBIDS_AGG",
                message="Dataset-scoped atomic metrics cannot invoke AGG(dataset.metric)",
            )
        )
    if _THREE_PART_TABLE_RE.search(sql_text):
        issues.append(
            ValidationIssue(
                path=fld_path,
                code="SEMANTIC_BARE_PHYSICAL_COLUMN",
                message="Semantic expression cannot reference 3-part physical table names",
            )
        )
    if dataset_name and dataset_name in datasets:
        ds_fields = datasets[dataset_name].get("fields") or {}
        logical_names = set(ds_fields.keys())
        physical_only = {
            meta.get("column")
            for lname, meta in ds_fields.items()
            if isinstance(meta, dict)
            and isinstance(meta.get("column"), str)
            and meta["column"] != lname
        }
        other_physical = set()
        for other_ds, other_obj in datasets.items():
            if other_ds != dataset_name:
                for lname, meta in (other_obj.get("fields") or {}).items():
                    if isinstance(meta, dict) and isinstance(meta.get("column"), str):
                        other_physical.add(meta["column"])
                    other_physical.add(lname)
        cleaned = _PARAM_PLACEHOLDER_RE.sub(" ", _STRING_LITERAL_RE.sub(" ", sql_text))
        for token in sorted(logical_fields(sql_text)):
            if "." in token:
                issues.append(
                    ValidationIssue(
                        path=fld_path,
                        code="SEMANTIC_BARE_PHYSICAL_COLUMN",
                        message=f"Qualified column reference '{token}' is disallowed in atomic SQL",
                    )
                )
                return
            if token in physical_only or (token in other_physical and token not in logical_names):
                issues.append(
                    ValidationIssue(
                        path=fld_path,
                        code="SEMANTIC_BARE_PHYSICAL_COLUMN",
                        message=(
                            f"Expression uses physical or foreign column '{token}' instead of "
                            f"logical field in dataset '{dataset_name}'"
                        ),
                    )
                )
                return
            if logical_names and token not in logical_names:
                issues.append(
                    ValidationIssue(
                        path=fld_path,
                        code="SEMANTIC_UNKNOWN_DATASET_FIELD",
                        message=(
                            f"Expression references unknown logical field '{token}' "
                            f"in dataset '{dataset_name}'"
                        ),
                    )
                )
                return

        for agg_field in _NUMERIC_AGG_CALL_RE.findall(cleaned):
            meta = ds_fields.get(agg_field)
            if isinstance(meta, dict):
                raw_type = str(meta.get("type") or "").strip().lower()
                ext_meta = meta.get("extended_metadata")
                default_agg = (
                    ext_meta.get("default_aggregation") if isinstance(ext_meta, dict) else None
                )
                if raw_type in _NON_NUMERIC_FIELD_TYPES or default_agg == "none":
                    reason = (
                        f"'{raw_type}' field"
                        if raw_type in _NON_NUMERIC_FIELD_TYPES
                        else "field with default_aggregation=none"
                    )
                    issues.append(
                        ValidationIssue(
                            path=fld_path,
                            code="SEMANTIC_INCOMPATIBLE_FIELD_TYPE",
                            message=(
                                f"Numeric aggregation cannot operate on {reason} "
                                f"'{agg_field}' in dataset '{dataset_name}'"
                            ),
                        )
                    )
                    return


def _check_derived_sql_and_deps(
    *,
    metric_idx: int,
    metric: dict[str, Any],
    metrics: dict[str, dict[str, Any]],
    issues: list[ValidationIssue],
) -> None:
    sql_entries: list[tuple[str, str]] = []
    expr = metric.get("expression") or {}
    if isinstance(expr, dict) and isinstance(expr.get("sql"), str):
        sql_entries.append((f"metrics[{metric_idx}].expression.sql", expr["sql"]))
    for d_idx, d_item in enumerate(expr.get("nonportable_dialects") or []):
        if isinstance(d_item, dict) and isinstance(d_item.get("expression"), str):
            sql_entries.append(
                (
                    f"metrics[{metric_idx}].expression.nonportable_dialects[{d_idx}].expression",
                    d_item["expression"],
                )
            )

    # Index metrics by (dataset, short_name)
    by_ds_short: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for m_ref, m_obj in metrics.items():
        if "__" in m_ref:
            short = m_ref.split("__", 1)[1]
            ds = m_obj.get("dataset")
            if isinstance(ds, str):
                by_ds_short.setdefault((ds, short), []).append(m_obj)

    resolved_agg_refs: set[str] = set()
    for fld_path, sql_text in sql_entries:
        if _THREE_PART_TABLE_RE.search(sql_text):
            issues.append(
                ValidationIssue(
                    path=fld_path,
                    code="SEMANTIC_BARE_PHYSICAL_COLUMN",
                    message="Derived expression cannot contain 3-part physical table names",
                )
            )
            continue

        # Strip matched AGG(dataset.short) calls and verify any remaining AGG( is caught.
        matched_pairs = _AGG_CALL_RE.findall(sql_text)
        stripped = _AGG_CALL_RE.sub(" 1 ", sql_text)
        if _ANY_AGG_RE.search(stripped):
            issues.append(
                ValidationIssue(
                    path=fld_path,
                    code="SEMANTIC_DERIVED_INVALID_AGG",
                    message="AGG(...) in derived metric must follow AGG(dataset.short_name)",
                )
            )
            continue

        # Check remaining non-AGG bare tokens (numbers/strings/operators/math funcs allowed)
        stripped_no_strings = _STRING_LITERAL_RE.sub(" ", stripped)
        for token in _IDENT_RE.findall(stripped_no_strings):
            if token.isdigit() or token.upper() in _ALLOWED_SQL_KEYWORDS:
                continue
            issues.append(
                ValidationIssue(
                    path=fld_path,
                    code="SEMANTIC_BARE_PHYSICAL_COLUMN",
                    message=(
                        f"Derived metric expression cannot reference bare column '{token}' "
                        "outside AGG(dataset.metric)"
                    ),
                )
            )
            break

        for ds_name, short_name in matched_pairs:
            candidates = by_ds_short.get((ds_name, short_name), [])
            if not candidates:
                # Could it match an existing derived metric or be missing?
                derived_hit = any(
                    m.get("scope") == "derived" and m.get("ref", "").endswith(f"__{short_name}")
                    for m in metrics.values()
                )
                issues.append(
                    ValidationIssue(
                        path=fld_path,
                        code=(
                            "SEMANTIC_DERIVED_NESTED_NOT_ALLOWED"
                            if derived_hit
                            else "SEMANTIC_DERIVED_UNKNOWN_DEPENDENCY"
                        ),
                        message=f"AGG({ds_name}.{short_name}) does not match an atomic metric",
                    )
                )
                continue
            if len(candidates) > 1:
                issues.append(
                    ValidationIssue(
                        path=fld_path,
                        code="SEMANTIC_DERIVED_AMBIGUOUS_REF",
                        message=f"AGG({ds_name}.{short_name}) matches multiple atomic metrics",
                    )
                )
                continue
            cand = candidates[0]
            if cand.get("scope") != "dataset":
                issues.append(
                    ValidationIssue(
                        path=fld_path,
                        code="SEMANTIC_DERIVED_NESTED_NOT_ALLOWED",
                        message=f"Derived metric cannot aggregate derived '{cand.get('ref')}'",
                    )
                )
                continue
            resolved_agg_refs.add(str(cand["ref"]))

    declared_deps = list(metric.get("depends_on_metrics") or [])
    declared_set = set(declared_deps)
    if resolved_agg_refs != declared_set:
        issues.append(
            ValidationIssue(
                path=f"metrics[{metric_idx}].depends_on_metrics",
                code="SEMANTIC_DEPENDS_ON_MISMATCH",
                message=(
                    f"depends_on_metrics {sorted(declared_set)} must match "
                    f"AGG(...) references {sorted(resolved_agg_refs)}"
                ),
            )
        )

    # Check dependency types (no nested derived) and cycle detection
    m_ref = str(metric.get("ref") or "")
    for dep_idx, dep_ref in enumerate(declared_deps):
        dep_obj = metrics.get(dep_ref)
        if dep_obj is None:
            issues.append(
                ValidationIssue(
                    path=f"metrics[{metric_idx}].depends_on_metrics[{dep_idx}]",
                    code="SEMANTIC_DERIVED_UNKNOWN_DEPENDENCY",
                    message=f"Unknown dependency metric '{dep_ref}'",
                )
            )
        elif dep_ref == m_ref:
            issues.append(
                ValidationIssue(
                    path=f"metrics[{metric_idx}].depends_on_metrics[{dep_idx}]",
                    code="SEMANTIC_DERIVED_CYCLE",
                    message=f"Self-dependency cycle detected on '{m_ref}'",
                )
            )
        elif dep_obj.get("scope") == "derived":
            # Check for cycle first so A -> B -> A is caught cleanly
            visited = {m_ref}
            stack = [dep_ref]
            found_cycle = False
            while stack:
                cur = stack.pop()
                if cur in visited:
                    found_cycle = True
                    break
                visited.add(cur)
                cur_obj = metrics.get(cur)
                if cur_obj:
                    stack.extend(cur_obj.get("depends_on_metrics") or [])
            issues.append(
                ValidationIssue(
                    path=f"metrics[{metric_idx}].depends_on_metrics[{dep_idx}]",
                    code=(
                        "SEMANTIC_DERIVED_CYCLE"
                        if found_cycle
                        else "SEMANTIC_DERIVED_NESTED_NOT_ALLOWED"
                    ),
                    message=(
                        f"Cycle across depends_on_metrics involving '{dep_ref}'"
                        if found_cycle
                        else f"Derived metric cannot depend on derived metric '{dep_ref}'"
                    ),
                )
            )

    # Dimension intersection & exclusion check
    derived_supported = list(metric.get("supported_dimensions") or [])
    if derived_supported and declared_deps and all(d in metrics for d in declared_deps):
        dep_effective_sets: list[set[str]] = []
        dep_excluded: set[str] = set()
        for dep_ref in declared_deps:
            dep_obj = metrics[dep_ref]
            sup = set(dep_obj.get("supported_dimensions") or [])
            unsup = set(dep_obj.get("unsupported_dimensions") or [])
            dep_excluded |= unsup
            dep_effective_sets.append(sup - unsup)
        allowed_intersection = (
            set.intersection(*dep_effective_sets) if dep_effective_sets else set()
        )
        for dim_idx, dim in enumerate(derived_supported):
            if dim in dep_excluded or dim not in allowed_intersection:
                issues.append(
                    ValidationIssue(
                        path=f"metrics[{metric_idx}].supported_dimensions[{dim_idx}]",
                        code="SEMANTIC_DERIVED_DIM_OUT_OF_INTERSECTION",
                        message=(
                            f"Derived dimension '{dim}' is outside the allowed intersection "
                            "of dependency supported_dimensions"
                        ),
                    )
                )


def _check_semantic_rules(
    *,
    current_path: str,
    doc: dict[str, Any],
    peer_docs: dict[str, dict[str, Any]],
    concepts: dict[str, dict[str, Any]],
    datasets: dict[str, dict[str, Any]],
    metrics: dict[str, dict[str, Any]],
    issues: list[ValidationIssue],
) -> None:
    has_ontology_peers = any(
        isinstance(pdoc, dict) and pdoc.get("layer") == "ontology" for pdoc in peer_docs.values()
    )
    peer_metric_refs: set[str] = set()
    for path, pdoc in peer_docs.items():
        if path != current_path and isinstance(pdoc, dict) and pdoc.get("layer") == "semantic":
            for m in pdoc.get("metrics") or []:
                if isinstance(m, dict) and isinstance(m.get("ref"), str):
                    peer_metric_refs.add(m["ref"])

    seen_in_doc: set[str] = set()
    for idx, metric in enumerate(doc.get("metrics") or []):
        if not isinstance(metric, dict):
            continue
        m_ref = metric.get("ref")
        if isinstance(m_ref, str):
            if m_ref in seen_in_doc or m_ref in peer_metric_refs:
                issues.append(
                    ValidationIssue(
                        path=f"metrics[{idx}].ref",
                        code="SEMANTIC_DUPLICATE_REF",
                        message=f"Duplicate metric ref '{m_ref}' in project",
                    )
                )
            seen_in_doc.add(m_ref)

        sup = set(metric.get("supported_dimensions") or [])
        unsup = set(metric.get("unsupported_dimensions") or [])
        if has_ontology_peers:
            for dim_idx, dim_ref in enumerate(metric.get("supported_dimensions") or []):
                if isinstance(dim_ref, str) and dim_ref not in concepts:
                    issues.append(
                        ValidationIssue(
                            path=f"metrics[{idx}].supported_dimensions[{dim_idx}]",
                            code="SEMANTIC_UNKNOWN_CONCEPT_REF",
                            message=(
                                f"Metric references unknown concept '{dim_ref}' "
                                "in supported_dimensions"
                            ),
                        )
                    )
        if sup & unsup:
            issues.append(
                ValidationIssue(
                    path=f"metrics[{idx}].unsupported_dimensions",
                    code="SEMANTIC_DIMENSION_CONFLICT",
                    message=(
                        "supported_dimensions and unsupported_dimensions cannot overlap: "
                        f"{sorted(sup & unsup)}"
                    ),
                )
            )

        expr = metric.get("expression") or {}
        if isinstance(expr, dict):
            sql_main = expr.get("sql")
            if isinstance(sql_main, str) and _UNSAFE_SQL_RE.search(sql_main):
                issues.append(
                    ValidationIssue(
                        path=f"metrics[{idx}].expression.sql",
                        code="SEMANTIC_UNSAFE_EXPRESSION",
                        message=(
                            "Metric SQL cannot contain comments, semicolons, or DML/DDL queries"
                        ),
                    )
                )
            seen_dialects: set[str] = set()
            for d_idx, d_item in enumerate(expr.get("nonportable_dialects") or []):
                if not isinstance(d_item, dict):
                    continue
                dialect = d_item.get("dialect")
                if isinstance(dialect, str):
                    if dialect in seen_dialects:
                        issues.append(
                            ValidationIssue(
                                path=f"metrics[{idx}].expression.nonportable_dialects[{d_idx}].dialect",
                                code="SEMANTIC_DUPLICATE_DIALECT",
                                message=f"Duplicate dialect override for '{dialect}'",
                            )
                        )
                    seen_dialects.add(dialect)
                d_sql = d_item.get("expression")
                if isinstance(d_sql, str) and _UNSAFE_SQL_RE.search(d_sql):
                    issues.append(
                        ValidationIssue(
                            path=(
                                f"metrics[{idx}].expression.nonportable_dialects[{d_idx}].expression"
                            ),
                            code="SEMANTIC_UNSAFE_EXPRESSION",
                            message="Dialect expression contains disallowed SQL tokens",
                        )
                    )

        for f_idx, req_f in enumerate(metric.get("required_filters") or []):
            if isinstance(req_f, str) and _UNSAFE_SQL_RE.search(req_f):
                issues.append(
                    ValidationIssue(
                        path=f"metrics[{idx}].required_filters[{f_idx}]",
                        code="SEMANTIC_UNSAFE_EXPRESSION",
                        message="required_filters entry contains disallowed SQL tokens",
                    )
                )

        for v_idx, var in enumerate(metric.get("metric_variants") or []):
            if isinstance(var, dict) and isinstance(var.get("sql"), str):
                if _UNSAFE_SQL_RE.search(var["sql"]):
                    issues.append(
                        ValidationIssue(
                            path=f"metrics[{idx}].metric_variants[{v_idx}].sql",
                            code="SEMANTIC_UNSAFE_EXPRESSION",
                            message="metric_variants SQL contains disallowed tokens",
                        )
                    )

        scope = metric.get("scope")
        if scope == "dataset":
            ds_name = metric.get("dataset")
            for f_idx, req_f in enumerate(metric.get("required_filters") or []):
                if isinstance(req_f, str):
                    _check_atomic_sql_identifiers(
                        sql_text=req_f,
                        fld_path=f"metrics[{idx}].required_filters[{f_idx}]",
                        dataset_name=ds_name if isinstance(ds_name, str) else None,
                        datasets=datasets,
                        issues=issues,
                    )
            if isinstance(expr, dict):
                if isinstance(expr.get("sql"), str):
                    _check_atomic_sql_identifiers(
                        sql_text=expr["sql"],
                        fld_path=f"metrics[{idx}].expression.sql",
                        dataset_name=ds_name if isinstance(ds_name, str) else None,
                        datasets=datasets,
                        issues=issues,
                    )
                for d_idx, d_item in enumerate(expr.get("nonportable_dialects") or []):
                    if isinstance(d_item, dict) and isinstance(d_item.get("expression"), str):
                        _check_atomic_sql_identifiers(
                            sql_text=d_item["expression"],
                            fld_path=(
                                f"metrics[{idx}].expression.nonportable_dialects[{d_idx}].expression"
                            ),
                            dataset_name=ds_name if isinstance(ds_name, str) else None,
                            datasets=datasets,
                            issues=issues,
                        )
            for v_idx, var in enumerate(metric.get("metric_variants") or []):
                if isinstance(var, dict) and isinstance(var.get("sql"), str):
                    _check_atomic_sql_identifiers(
                        sql_text=var["sql"],
                        fld_path=f"metrics[{idx}].metric_variants[{v_idx}].sql",
                        dataset_name=ds_name if isinstance(ds_name, str) else None,
                        datasets=datasets,
                        issues=issues,
                    )
        elif scope == "derived":
            _check_derived_sql_and_deps(
                metric_idx=idx,
                metric=metric,
                metrics=metrics,
                issues=issues,
            )


def _scenario_schema_issues(error: ValidationError) -> list[ValidationIssue]:
    """Locate invalid keys/items without embedding input or entire arrays in errors."""
    path = list(error.absolute_path)
    value = error.instance
    if error.validator == "additionalProperties":
        return [
            ValidationIssue(
                _format_error_path([*path, key]), "SEMANTIC_UNKNOWN_FIELD", "场景清单不支持此字段"
            )
            for key in value
            if key not in error.schema["properties"]
        ]
    if error.validator == "required":
        return [
            ValidationIssue(
                _format_error_path([*path, key]), "SEMANTIC_SCHEMA_VIOLATION", "缺少必填字段"
            )
            for key in error.validator_value
            if key not in value
        ]
    if error.validator == "uniqueItems":
        duplicates = []
        seen = set()
        for i, item in enumerate(value):
            if path[-1] == "document_refs" and isinstance(item, dict):
                item = item.get("doc_id")
                suffix = [i, "doc_id"]
            else:
                suffix = [i]
            if isinstance(item, str):
                if item in seen:
                    duplicates.append(
                        ValidationIssue(
                            _format_error_path(path + suffix),
                            "SEMANTIC_DUPLICATE_REF",
                            "列表内不能重复",
                        )
                    )
                seen.add(item)
        if duplicates:
            return duplicates
    return [
        ValidationIssue(
            _format_error_path(path),
            "SEMANTIC_SCHEMA_VIOLATION",
            "字段类型、格式或取值不符合场景清单规范",
        )
    ]


DocumentResolver = Callable[[set[str]], dict[str, str]]


def scenario_document_ids(scenarios: list[dict[str, Any]]) -> set[str]:
    """Collect cited IDs from schema-valid scenario entries."""
    return {item["doc_id"] for entry in scenarios for item in entry.get("document_refs", [])}


def _check_scenarios(
    scenarios: list[dict[str, Any]],
    resolve_documents: DocumentResolver | None,
    current_path: str,
    peers: dict[str, dict[str, Any]],
    concepts: dict[str, Any],
    metrics: dict[str, Any],
    issues: list[ValidationIssue],
) -> None:
    existing = {
        entry["ref"]
        for path, peer in peers.items()
        if path != current_path
        and peer.get("layer") == "scenario"
        and isinstance(peer.get("scenarios"), list)
        for entry in peer["scenarios"]
        if isinstance(entry, dict) and isinstance(entry.get("ref"), str)
    }

    def unresolved(path: str) -> None:
        issues.append(
            ValidationIssue(path, "SEMANTIC_UNRESOLVED_REF", "当前项目和版本中无法解析该引用")
        )

    ids = scenario_document_ids(scenarios)
    versions = resolve_documents(ids) if ids and resolve_documents else {}
    for i, entry in enumerate(scenarios):
        base = f"scenarios[{i}]"
        if entry["ref"] in existing:
            issues.append(
                ValidationIssue(f"{base}.ref", "SEMANTIC_DUPLICATE_REF", "场景稳定键在项目内重复")
            )
        existing.add(entry["ref"])
        for j, item in enumerate(entry.get("document_refs", [])):
            if item["doc_id"] not in versions:
                unresolved(f"{base}.document_refs[{j}].doc_id")
        for j, ref in enumerate(entry.get("concept_refs", [])):
            if ref not in concepts:
                unresolved(f"{base}.concept_refs[{j}]")
        grouped: set[str] = set()
        for group_index, group in enumerate(entry.get("metric_groups", [])):
            for j, ref in enumerate(group["metrics"]):
                grouped.add(ref)
                if ref not in metrics:
                    unresolved(f"{base}.metric_groups[{group_index}].metrics[{j}]")
        for j, ref in enumerate(entry.get("overview_metrics", [])):
            if ref not in grouped:
                issues.append(
                    ValidationIssue(
                        f"{base}.overview_metrics[{j}]",
                        "SEMANTIC_INVALID_OVERVIEW",
                        "概览只能选择已分组指标",
                    )
                )


def validate_zone_c_document(
    *,
    file_path: str,
    yaml_content: str | None = None,
    structured_doc: dict[str, Any] | None = None,
    project_type: str = "warehouse",
    peer_docs: dict[str, dict[str, Any]] | None = None,
    resolve_documents: DocumentResolver | None = None,
) -> ValidationOutcome:
    """Validate path, strict YAML, closed JSON Schema, and cross references."""
    normalized_path = validate_zone_c_path(file_path)
    issues: list[ValidationIssue] = []

    if yaml_content is not None:
        try:
            doc = load_strict_yaml(yaml_content)
        except StrictYamlError as exc:
            return ValidationOutcome(
                valid=False,
                layer=None,
                template_version=None,
                issues=[ValidationIssue(path=exc.path, code=exc.code, message=exc.message)],
            )
    elif isinstance(structured_doc, dict):
        doc = structured_doc
    else:
        return ValidationOutcome(
            valid=False,
            layer=None,
            template_version=None,
            issues=[
                ValidationIssue(
                    path="$",
                    code="SEMANTIC_INVALID_YAML",
                    message="Either yaml_content or structured_doc must be provided",
                )
            ],
        )

    layer = doc.get("layer")
    tpl_ver = doc.get("template_version")
    if not isinstance(layer, str) or layer not in LAYER_VERSION_MAP:
        return ValidationOutcome(
            valid=False,
            layer=layer if isinstance(layer, str) else None,
            template_version=tpl_ver if isinstance(tpl_ver, int) else None,
            issues=[
                ValidationIssue(
                    path="layer",
                    code="SEMANTIC_UNKNOWN_TEMPLATE",
                    message="Expected layer ontology, mapping, semantic or scenario",
                )
            ],
            structured_doc=doc,
        )

    expected_ver = LAYER_VERSION_MAP[layer]
    if not isinstance(tpl_ver, int) or isinstance(tpl_ver, bool) or tpl_ver != expected_ver:
        return ValidationOutcome(
            valid=False,
            layer=layer,
            template_version=tpl_ver if isinstance(tpl_ver, int) else None,
            issues=[
                ValidationIssue(
                    path="template_version",
                    code="SEMANTIC_UNKNOWN_TEMPLATE",
                    message=f"Layer '{layer}' requires template_version {expected_ver}",
                )
            ],
            structured_doc=doc,
        )

    top_dir = normalized_path.split("/", 1)[0]
    expected_dir_layer = DIR_EXPECTED_LAYER.get(top_dir)
    if expected_dir_layer is not None and expected_dir_layer != layer:
        issues.append(
            ValidationIssue(
                path="layer",
                code="SEMANTIC_LAYER_PATH_MISMATCH",
                message=f"Directory '{top_dir}/' only accepts layer '{expected_dir_layer}'",
            )
        )

    if layer == "scenario" and top_dir != "scenarios" and expected_dir_layer is None:
        issues.append(
            ValidationIssue(
                "layer", "SEMANTIC_LAYER_PATH_MISMATCH", "场景清单须放在 scenarios/ 目录"
            )
        )
    if project_type == "knowledge_only" and layer == "mapping":
        issues.append(
            ValidationIssue(
                path="layer",
                code="SEMANTIC_PURE_KNOWLEDGE_FORBIDS_MAPPING",
                message="Pure knowledge projects do not allow physical Mapping v1 definitions",
            )
        )

    _scan_forbidden_keys(
        doc,
        path="$",
        forbidden_keys=FORBIDDEN_VERIFICATION_KEYS,
        code="SEMANTIC_SELF_DECLARED_VERIFICATION",
        message_prefix="Author-declared verification/approval status is forbidden",
        issues=issues,
    )
    if layer == "ontology":
        _scan_forbidden_keys(
            doc,
            path="$",
            forbidden_keys=ONTOLOGY_FORBIDDEN_PHYSICAL_KEYS,
            code="SEMANTIC_ONTOLOGY_FORBIDDEN_PHYSICAL",
            message_prefix="Ontology v3 forbids embedded physical bindings/tables",
            issues=issues,
        )
        _scan_forbidden_keys(
            doc,
            path="$",
            forbidden_keys=ONTOLOGY_FORBIDDEN_FORMULA_KEYS,
            code="SEMANTIC_ONTOLOGY_FORBIDDEN_FORMULA",
            message_prefix="Ontology v3 forbids embedded SQL or metric formulas",
            issues=issues,
        )
        _check_ontology_text_leaks(doc, issues)

    # Closed Schema verification via Draft202012Validator
    validator = _build_layer_validator(layer)
    seen_schema_msgs: set[tuple[str, str]] = set()
    for err in sorted(validator.iter_errors(doc), key=lambda e: list(e.absolute_path)):
        if layer == "scenario":
            issues.extend(_scenario_schema_issues(err))
            continue
        err_path = _format_error_path(list(err.absolute_path))
        if err.validator == "additionalProperties":
            code = "SEMANTIC_UNKNOWN_FIELD"
        else:
            code = "SEMANTIC_SCHEMA_VIOLATION"
        key_pair = (err_path, err.message)
        if key_pair not in seen_schema_msgs:
            seen_schema_msgs.add(key_pair)
            issues.append(ValidationIssue(path=err_path, code=code, message=err.message))

    if seen_schema_msgs:
        return ValidationOutcome(
            valid=False,
            layer=layer,
            template_version=expected_ver,
            issues=issues,
            structured_doc=doc,
            normalized_yaml=yaml_content or render_canonical_yaml(doc),
        )

    # Cross-layer & intra-layer semantic verification
    all_peers = peer_docs or {}
    original_doc = doc
    standalone = all_peers.get(normalized_path) != doc
    tree = {**all_peers, normalized_path: doc}

    def report(path, field, code, message):
        if path == normalized_path or standalone:
            issues.append(
                ValidationIssue(
                    field if path == normalized_path else path + "." + field,
                    "SEMANTIC_" + code,
                    message,
                )
            )

    effective = effective_tree(tree, report)
    if not issues and any("deprecated" in entry for *_, entry in entries(effective)):
        check_retirements(effective, report)
    all_peers = {p: d for p, d in effective.items() if p != normalized_path}
    doc = effective[normalized_path]
    concepts, datasets, metrics, bindings = _merge_project_symbols(
        current_path=normalized_path,
        current_doc=doc,
        peer_docs=all_peers,
    )
    if layer == "ontology":
        _check_ontology_semantics(
            current_path=normalized_path,
            doc=doc,
            peer_docs=all_peers,
            concepts=concepts,
            issues=issues,
        )
    elif layer == "mapping":
        _check_mapping_semantics(
            bindings=bindings,
            current_path=normalized_path,
            doc=doc,
            peer_docs=all_peers,
            concepts=concepts,
            datasets=datasets,
            issues=issues,
        )
    elif layer == "semantic":
        _check_semantic_rules(
            current_path=normalized_path,
            doc=doc,
            peer_docs=all_peers,
            concepts=concepts,
            datasets=datasets,
            metrics=metrics,
            issues=issues,
        )

    elif layer == "scenario" and not issues:
        _check_scenarios(
            doc["scenarios"],
            resolve_documents,
            normalized_path,
            all_peers,
            concepts,
            metrics,
            issues,
        )

    if not issues:
        paths = DimensionPaths(
            bindings.values(),
            (entry for _, kind, _, entry in entries(effective) if kind == "joins"),
        )
        check_extensions(doc, concepts, datasets, metrics, paths, issues)
        # A single binding edit can invalidate a grouping in an unchanged metric file.
        if layer == "mapping" and standalone:
            for path, peer in all_peers.items():
                if peer.get("layer") == "semantic" and _build_layer_validator("semantic").is_valid(
                    peer
                ):
                    downstream = []
                    check_extensions(peer, concepts, datasets, metrics, paths, downstream)
                    for issue in downstream:
                        issues.append(
                            ValidationIssue(path + "." + issue.path, issue.code, issue.message)
                        )

    doc = original_doc
    # Deduplicate issues preserving order
    deduped: list[ValidationIssue] = []
    seen_issue_keys: set[tuple[str, str, str]] = set()
    for issue in issues:
        k = (issue.path, issue.code, issue.message)
        if k not in seen_issue_keys:
            seen_issue_keys.add(k)
            deduped.append(issue)

    canonical_yaml = (
        render_canonical_yaml(doc) if (not deduped or yaml_content is None) else yaml_content
    )
    return ValidationOutcome(
        valid=len(deduped) == 0,
        layer=layer,
        template_version=expected_ver,
        issues=deduped,
        structured_doc=doc,
        normalized_yaml=canonical_yaml,
    )
