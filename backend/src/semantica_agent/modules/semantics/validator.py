"""Strict YAML parsing, schema verification, and cross-layer semantic validator for Zone C."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass
from typing import Any

import sqlglot
import yaml
from sqlglot import exp

from semantica_agent.core.errors import AppError

from .native import LAYERS, SUFFIXES, Invalid, validate_tree
from .topics import TOPIC, parse_topic

LAYER_VERSION_MAP = dict.fromkeys(LAYERS.values(), 1)
_UNSAFE_SQL_RE = re.compile(
    r"(;|--|/\*|\*/|\b(?:SELECT|INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|TRUNCATE|UNION|WITH)\b)",
    re.IGNORECASE,
)
_STRING_LITERAL_RE = re.compile(r"'(?:[^'\\]|\\.)*'")
_PARAM_PLACEHOLDER_RE = re.compile(r":[a-zA-Z_][a-zA-Z0-9_]*")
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

    def compose_node(self, parent, index):
        if self.check_event(yaml.AliasEvent):
            raise StrictYamlError(code="SEMANTIC_INVALID_YAML", path="$", message="禁止 YAML 别名")
        return super().compose_node(parent, index)


def _construct_strict_mapping(
    loader: StrictDuplicateKeyLoader,
    node: yaml.MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, str):
            raise StrictYamlError(
                code="SEMANTIC_INVALID_YAML", path="$", message="YAML 键必须是字符串"
            )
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


def validate_zone_c_path(raw_path: str) -> str:
    if isinstance(raw_path, str):
        if TOPIC.fullmatch(raw_path):
            return raw_path
        directory, _, name = raw_path.partition("/")
        if directory in SUFFIXES and re.fullmatch(
            rf"[a-zA-Z][a-zA-Z0-9_]*\.{SUFFIXES[directory]}\.yaml", name
        ):
            return raw_path
    raise AppError(
        status_code=422,
        code="SEMANTIC_INVALID_PATH",
        message=f"只支持原生本体、语义模型、独立映射或专题路径: {raw_path}",
    )


require_writable_zone_c_path = validate_zone_c_path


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
    except (
        yaml.YAMLError,
        TypeError,
        ValueError,
        RecursionError,
        OverflowError,
        KeyError,
        AttributeError,
        IndexError,
    ) as exc:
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


_SQL_FUNCTIONS = frozenset(
    "SUM COUNT AVG MIN MAX ROUND COALESCE NULLIF "
    "ABS FLOOR CEIL CEILING CAST IF LEAST GREATEST".split()
)


_SINGLE_SUM = re.compile(r"\s*SUM\s*\(\s*([a-zA-Z_]\w*)\s*\)\s*", re.I)


def logical_fields(sql_text: str) -> set[str]:
    """Distinguish e.g. COUNT(field) from a logical field named count."""
    # The admitted SUM argument is a field even when it is also a SQL keyword.
    aggregate = _SINGLE_SUM.fullmatch(sql_text)
    if aggregate:
        return {aggregate[1]}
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
    """Check value-position inputs of numeric aggregate expressions."""
    if aggregate := _SINGLE_SUM.fullmatch(sql_text):
        return {aggregate[1]}
    try:
        tree = sqlglot.parse_one(sql_text, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return _numeric_fields_fallback(sql_text)

    def condition(node):
        return isinstance(node.parent, (exp.If, exp.Case)) and node.arg_key == "this"

    cleaned = _STRING_LITERAL_RE.sub(" ", sql_text)
    fields = set()
    for aggregate in tree.find_all(exp.Sum, exp.Avg, exp.Min, exp.Max, exp.Count):
        if isinstance(aggregate, (exp.Min, exp.Max, exp.Count)) and not aggregate.find(
            exp.Add, exp.Sub, exp.Mul, exp.Div, exp.Neg, exp.Nullif, exp.Coalesce, exp.Case, exp.If
        ):
            continue
        for node in aggregate.walk(prune=condition):
            if condition(node):
                continue
            if isinstance(node, exp.Column):
                fields.add(".".join(part.name for part in node.parts))
            elif isinstance(node, exp.Func) and not node.args:
                token = node.sql(dialect="doris").strip().removesuffix("()").lower()
                if re.fullmatch(r"[a-z_][a-z0-9_]*", token) and re.search(
                    rf"\b{re.escape(token)}\b(?!\s*\()", cleaned, re.I
                ):
                    fields.add(token)
    return fields


def _numeric_fields_fallback(sql_text: str) -> set[str]:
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


def load_zone_c(path: str, content: str) -> dict[str, Any]:
    validate_zone_c_path(path)
    if not path.endswith(".md"):
        return load_strict_yaml(content)
    try:
        return parse_topic(path, content)
    except Invalid as exc:
        raise StrictYamlError(
            code="SEMANTIC_INVALID_MARKDOWN", path=exc.path, message=str(exc)
        ) from exc


def validate_zone_c_document(
    *,
    file_path: str,
    yaml_content: str | None = None,
    structured_doc: dict[str, Any] | None = None,
    project_type: str = "warehouse",
    peer_docs: dict[str, dict[str, Any]] | None = None,
    pending_history=None,
) -> ValidationOutcome:
    """Validate path, strict YAML, closed JSON Schema, and cross references."""
    normalized_path = validate_zone_c_path(file_path)
    issues: list[ValidationIssue] = []

    if normalized_path.endswith(".md") and (structured_doc is not None or yaml_content is None):
        return ValidationOutcome(
            False,
            "knowledge",
            1,
            [ValidationIssue("$", "SEMANTIC_INVALID_MARKDOWN", "专题仅接受原始 Markdown")],
        )
    if yaml_content is not None:
        try:
            doc = load_zone_c(normalized_path, yaml_content)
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

    layer = LAYERS[normalized_path.split("/")[0]]
    docs = {**(peer_docs or {}), normalized_path: doc}
    for path in docs:
        validate_zone_c_path(path)
    for path, field, message in validate_tree(docs, project_type):
        issues.append(ValidationIssue(field, "SEMANTIC_SCHEMA_VIOLATION", f"{path}: {message}"))
    if (
        not issues
        and structured_doc is not None
        and render_canonical_yaml(doc) != render_canonical_yaml(structured_doc)
    ):
        issues.append(
            ValidationIssue("$", "DISTILL_CONFLICTING_FILE_FORMATS", "表单和 YAML 内容不同")
        )
    if not issues and layer == "semantic" and pending_history:
        from .mapping_types import build_assets
        from .promotions import dependencies_match

        before = build_assets(peer_docs or {}, include_yaml=False)
        after = build_assets({normalized_path: doc}, include_yaml=False)
        added = {ref for ref, item in after.items() if item.kind == "metric" and ref not in before}
        for ref, original in pending_history(added).items():
            if not dependencies_match(original, after[ref].payload):
                issues.append(
                    ValidationIssue(
                        "metrics", "METRIC_DEPENDENCY_CHANGED", f"{ref} 转正须保留已审业务依赖"
                    )
                )
    if issues:
        return ValidationOutcome(False, layer, 1, issues)
    return ValidationOutcome(
        True,
        layer,
        1,
        [],
        doc,
        yaml_content if layer == "knowledge" else render_canonical_yaml(doc),
    )
