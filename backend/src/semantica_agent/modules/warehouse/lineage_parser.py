"""Pure static B2 lineage & B3 redacted ETL SQL parser, resolver, and graph builder.

SECURITY INVARIANT: This module performs static text analysis only. It NEVER imports
`subprocess`, `os.system`, `eval`, or `exec`, and NEVER executes any exported task scripts
or DDL/DML statements.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict, deque
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from functools import lru_cache
from heapq import merge
from typing import Any

from semantica_agent.modules.warehouse.parser import (
    ParsedZoneBTable,
    map_positional_rows,
    parse_export_list,
)

_TASK_HEADER_ALIASES: dict[str, str] = {
    "source": "source_system",
    "id": "task_id",
    "version": "version_id",
    "name": "task_name",
    "type": "task_type",
    "script": "task_src",
    "sql": "task_src",
    "conf": "task_conf",
    "upstream_task_ids": "upstream_tasks",
    "target_table": "output_table_name",
    "cron": "schedule_cron",
}

_LINEAGE_HASH_VERSION = "b2-v2"
_AST_HASH_VERSION = "b3-ast-v2"
_REDACT_SALT = "b3-redact-v1"

_SECRET_KV_RE = re.compile(
    r"(?i)\b((?:[a-zA-Z0-9_]*_)?(?:"
    r"password|passwd|pwd|secret|token|api_key|apikey|access_key|secret_key|"
    r"x-agent-key|authorization"
    r")(?:_[a-zA-Z0-9_]*)?)\b(\s*[:=]\s*)"
    r"""(?:'((?:''|\\.|[^'\\])*)'|"((?:""|\\.|[^"\\])*)"|([^\s,;)'"]+))"""
)
_BEARER_RE = re.compile(r"(?i)\bBearer\s+([A-Za-z0-9._~+/=-]{6,})")
_SECRET_TOKEN_RE = re.compile(r"\b(?:sk-[A-Za-z0-9]{8,}|ghp_[A-Za-z0-9]{8,}|ak_[A-Za-z0-9]{8,})\b")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_CN_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_CN_IDCARD_RE = re.compile(r"^\d{17}[0-9Xx]$")
_LONG_DIGITS_RE = re.compile(r"^\d{12,}$")
_COMMENT_PII_RE = re.compile(
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"
    r"|(?<!\d)\d{17}[0-9Xx](?!\d)"
    r"|(?<!\d)1[3-9]\d{9}(?!\d)"
    r"|(?<!\d)\d{12,}(?!\d)"
)
_SECRET_KEY_EQ_TAIL = re.compile(
    r"(?i)\b(?P<key>(?:[a-zA-Z0-9_]*_)?(?:"
    r"password|passwd|pwd|secret|token|api_key|apikey|access_key|secret_key|"
    r"x-agent-key|authorization"
    r")(?:_[a-zA-Z0-9_]*)?)\b\s*[:=]\s*$"
)
_SECRET_VAL_HEAD = re.compile(
    r"""^\s*(?:[rR]?'((?:''|\\.|[^'\\])*)'|[rR]?"((?:""|\\.|[^"\\])*)"|([^\s,;)'"]+))"""
)
_PY_WS = r"(?:\s|#[^\n]*)*"
_SPARK_SQL_CALL_RE = re.compile(rf"\bspark{_PY_WS}\.{_PY_WS}sql{_PY_WS}\(", re.IGNORECASE)

_VAR_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")
_DOLLAR_BRACE_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.:-]*)\}")
_DOLLAR_SIMPLE_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
_CMD_SUBST_RE = re.compile(r"\$\([^)]*\)|`[^`]*`")
_MACRO_RE = re.compile(r"(\$\{[A-Za-z_][A-Za-z0-9_.:-]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\{\{[^}]+\}\})")
_SET_MACRO_RE = re.compile(r"(?im)^\s*SET\s+([A-Za-z0-9_.]+)\s*=\s*([^;\n]+)")

_TEMP_VIEW_CALL_RE = re.compile(
    rf"create(?:OrReplace)?(?P<global_view>Global)?TempView{_PY_WS}\({_PY_WS}"
    rf"(?:name{_PY_WS}={_PY_WS})?"
    rf"""(?:[rRuUbB]{{0,2}})(?P<quote>["'])(?P<view>[a-z_]\w*)(?P=quote){_PY_WS},?{_PY_WS}\)""",
    re.IGNORECASE,
)
_LIVY_START_RE = re.compile(r"""submit_sql_and_wait\s*(?:\(\s*)?""", re.IGNORECASE)
_BEELINE_RE = re.compile(r"""^\s*beeline\b(.*)$""", re.IGNORECASE)
_MYSQL_RE = re.compile(r"""^\s*mysql\b(.*)$""", re.IGNORECASE)
_HEREDOC_START_RE = re.compile(r"""<<-?\s*['"]?([A-Za-z_][A-Za-z0-9_]*)['"]?""")
_EXEC_FLAG_DOUBLE_RE = re.compile(r"""(?:-e|--execute(?:=|\s+))\s*"((?:\\.|[^"\\])*)" """, re.X)
_EXEC_FLAG_SINGLE_RE = re.compile(r"""(?:-e|--execute(?:=|\s+))\s*'([^']*)'""")

_CTE_HEAD_RE = re.compile(r"^\s*WITH\s+", re.IGNORECASE)
_CTE_ENTRY_RE = re.compile(r"\s*([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(", re.IGNORECASE)
_PARENS = re.compile(r"[()]")
_CLAUSE_RE = re.compile(r"`[^`]*`|[(),]|\b(?:SELECT|FROM)\b", re.IGNORECASE)
_NEXT_CTE = re.compile(r"\s*,")
_SIMPLE_COLUMN = re.compile(r"(?:([a-zA-Z_][a-zA-Z0-9_]*)\.)?([a-zA-Z_][a-zA-Z0-9_]*)")
_WHITESPACE = re.compile(r"\s+")
_INSERT_TGT_RE = re.compile(
    r"^\s*INSERT\s+(?:OVERWRITE|INTO)\s+(?:TABLE\s+)?(?P<target>[a-zA-Z0-9_$.`]+)"
    r"(?:\s*\((?P<columns>[^)]+)\))?(?:\s+PARTITION\s*\([^)]+\))?\s+(?P<query>WITH\b|SELECT\b)",
    re.IGNORECASE | re.DOTALL,
)
_CREATE_TGT_RE = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:EXTERNAL\s+|TEMP(?:ORARY)?\s+)?TABLE|"
    r"(?P<temporary>(?:GLOBAL\s+)?TEMP(?:ORARY)?\s+)?VIEW)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?(?P<target>[a-zA-Z0-9_$.`]+)\s*(?:\((?P<columns>[^)]*)\))?"
    r"\s*AS\s+(?P<query>WITH\b|SELECT\b)",
    re.IGNORECASE | re.DOTALL,
)
_CREATE_TEMP_VIEW_HEADER_RE = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?P<temporary>(?:GLOBAL\s+)?TEMP(?:ORARY)?\s+)VIEW\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?(?P<target>[a-zA-Z0-9_$.`]+)\b",
    re.IGNORECASE,
)
_MERGE_RE = re.compile(
    r"^\s*MERGE\s+INTO\s+([a-zA-Z0-9_$.`]+)(?:\s+(?:AS\s+)?[a-zA-Z0-9_`]+)?\s+"
    r"USING\s+(?:\((.+)\)|([a-zA-Z0-9_$.`]+))(?:\s+(?:AS\s+)?([a-zA-Z0-9_`]+))?\s+ON\s+(.+?)"
    r"(?:\s+WHEN\s+|$)",
    re.IGNORECASE | re.DOTALL,
)
_SUBQUERY = re.compile(r"\(\s*(?=SELECT\b|WITH\b)", re.I)
_FROM_TOKENS = re.compile(
    r"`[^`]*`|[(),]|\b(?:FROM|WHERE|GROUP|HAVING|ORDER|LIMIT|UNION|QUALIFY)\b", re.I
)
_DERIVED_SOURCE = re.compile(r"(?:\b(?:FROM|JOIN)|,)\s*\(\s*(?=SELECT\b|WITH\b)", re.I)
_DERIVED_ALIAS = re.compile(r"\s*(?:AS\s+)?`?([a-zA-Z_]\w*)`?", re.I)
_RELATION_PREFIX = re.compile(r"\b(?:FROM|JOIN)\s+|,\s*", re.I)
_RELATION_NAME = re.compile(
    r"([a-zA-Z0-9_$.`${}~-]+)(?:"
    r"\s+(?P<explicit_as>AS)(?:\s*(?=`)|\s+)(`[^`]+`|[a-zA-Z_][a-zA-Z0-9_]*)"
    r"|\s+(`[^`]+`|(?!(?:FROM|JOIN|LEFT|RIGHT|FULL|CROSS|INNER|OUTER|WHERE|ON|USING|UNION|GROUP|ORDER|LIMIT)\b)"
    r"[a-zA-Z_][a-zA-Z0-9_]*))?",
    re.IGNORECASE,
)
_SQL_KEYWORDS = frozenset(
    {
        "SELECT",
        "FROM",
        "WHERE",
        "JOIN",
        "LEFT",
        "RIGHT",
        "INNER",
        "OUTER",
        "FULL",
        "CROSS",
        "ON",
        "GROUP",
        "ORDER",
        "HAVING",
        "LIMIT",
        "UNION",
        "ALL",
        "AS",
        "AND",
        "OR",
        "NOT",
        "IN",
        "IS",
        "NULL",
        "CASE",
        "WHEN",
        "THEN",
        "ELSE",
        "END",
        "DISTINCT",
        "WITH",
        "OVER",
        "PARTITION",
        "BY",
        "ASC",
        "DESC",
        "CAST",
        "TRUE",
        "FALSE",
        "LATERAL",
        "VIEW",
        "EXPLODE",
        "SET",
        "USING",
        "INTO",
        "VALUES",
        "MATCHED",
        "UPDATE",
        "INSERT",
    }
)
_SQL_START_VERBS = frozenset({"SELECT", "WITH", "INSERT", "CREATE", "MERGE", "SET", "USE", "DROP"})


@dataclass(frozen=True, slots=True)
class ExtractedStatement:
    """Single static SQL statement extracted from Spark SQL or Shell script with locator."""

    statement_index: int
    start_line: int
    end_line: int
    dialect: str
    extractor: str
    raw_sql: str
    redacted_sql: str
    redaction_count: int
    macros: list[str]


@dataclass(frozen=True, slots=True)
class TableRefResolution:
    """Strict project/snapshot verification outcome for a raw table reference."""

    raw_ref: str
    normalized_ref: str
    table_fqn: str | None
    status: str  # Snapshot resolution or a task-local temporary_view / cte.
    jump_allowed: bool
    warning_code: str | None
    warning_message: str | None
    candidates: list[str] = field(default_factory=list)

    @classmethod
    def resolved(cls, raw: str, fqn: str) -> TableRefResolution:
        return cls(
            raw_ref=raw,
            normalized_ref=fqn,
            table_fqn=fqn,
            status="resolved",
            jump_allowed=True,
            warning_code=None,
            warning_message=None,
        )


@dataclass(frozen=True, slots=True)
class ColumnProjection:
    """Parsed column-level lineage projection from SQL statement."""

    target_column: str
    source_raw_ref: str | None
    source_column: str | None
    expression_redacted: str
    parse_status: str  # parsed | unknown


@dataclass(frozen=True, slots=True)
class ParsedSqlStatement:
    """Static parse result for a single SQL statement."""

    statement_index: int
    start_line: int
    end_line: int
    dialect: str
    extractor: str
    redacted_sql: str
    parse_status: str  # parsed | unknown
    target_raw_ref: str | None
    source_raw_refs: list[str]
    projections: list[ColumnProjection]
    join_conditions: list[str]
    filter_predicates: list[str]
    macros: list[str]
    is_star_projection: bool
    ast_hash: str | None
    can_prove_synonym: bool
    can_prove_online_join: bool
    diagnostics: list[dict[str, Any]]
    direct_inputs: list[tuple[str, str]] = field(default_factory=list)
    cte_edges: list[tuple[str, str, str]] = field(default_factory=list)
    is_data_statement: bool = False
    predicate_scopes: list = field(default_factory=list)
    alias_bindings: list[tuple[str, str]] = field(default_factory=list)
    outer_ctes: set[str] = field(default_factory=set)


@dataclass(frozen=True, slots=True)
class ParsedTaskRecord:
    """Parsed Zone B ETL task snapshot keyed by source/project/task_id/version."""

    task_identity_key: str
    source_system: str
    source_project_name: str
    task_id: str
    version_id: str
    task_name: str
    task_type: str
    dialect: str
    parse_status: str
    output_table_raw: str | None
    output_table_fqn: str | None
    upstream_task_ids: list[str]
    resolved_variables: dict[str, str]
    unresolved_variables: list[str]
    temp_views: dict[str, list[str]]
    b3_statements: list[dict[str, Any]]
    b3_redacted_sql: str
    diagnostics: list[dict[str, Any]]
    raw_static_hash: str
    etl_ast_hash: str | None
    modified_time_raw: str | None
    schedule_cron: str | None


@dataclass(frozen=True, slots=True)
class LineageEdgeRecord:
    """Canonical directed table or column lineage edge before DB persistence."""

    task_identity_key: str | None
    edge_level: str  # table | column
    evidence_source: str  # declared_schedule | sql_table_inferred | sql_column_inferred | merge
    source_raw_ref: str
    source_table_fqn: str | None
    source_column: str | None
    target_raw_ref: str
    target_table_fqn: str | None
    target_column: str | None
    expression_redacted: str | None
    parse_status: str  # parsed | unknown
    source_resolution_status: str
    target_resolution_status: str
    resolution_warning: str | None
    statement_index: int | None
    proves_join_key_uniqueness: bool = False
    proves_synonym_field: bool = False
    proves_online_join: bool = False

    @property
    def source_kind(self) -> str:
        return _endpoint_kind(self.source_resolution_status)

    @property
    def target_kind(self) -> str:
        return _endpoint_kind(self.target_resolution_status)


def _endpoint_kind(status: str) -> str:
    if status in {"temporary_view", "cte", "conflict", "external"}:
        return status
    return {"resolved": "physical", "out_of_snapshot": "external", "ambiguous": "conflict"}.get(
        status, "unresolved"
    )


def internal_endpoint(edge, side):
    for key in (side + "_kind", side + "_resolution_status"):
        if edge.get(key) in {"temporary_view", "cte"}:
            return True
    # Older bundles used this exact warning for a non-jumpable view target.
    return side == "target" and edge.get("resolution_warning") == "Temporary SQL view"


def _local_ref(name, role):
    return TableRefResolution(name, name, None, role, False, None, None)


def _inferred_edge(
    task_key: str,
    source: TableRefResolution,
    target: TableRefResolution,
    statement: ParsedSqlStatement | None = None,
    projection: ColumnProjection | None = None,
) -> LineageEdgeRecord:
    level = "column" if projection else "table"
    return LineageEdgeRecord(
        task_identity_key=task_key,
        edge_level=level,
        evidence_source=f"sql_{level}_inferred" if statement else "merge_onself",
        source_raw_ref=source.normalized_ref,
        source_table_fqn=source.table_fqn,
        source_column=projection.source_column if projection else None,
        target_raw_ref=target.normalized_ref,
        target_table_fqn=target.table_fqn,
        target_column=projection.target_column if projection else None,
        expression_redacted=projection.expression_redacted if projection else None,
        parse_status=projection.parse_status if projection else "parsed",
        source_resolution_status=source.status,
        target_resolution_status=target.status,
        resolution_warning=source.warning_message or target.warning_message,
        statement_index=statement.statement_index if statement else None,
    )


def _warning(code, message, **details):
    return {"code": code, "severity": "warning", **details, "message": message}


def unique_diagnostics(diagnostics):
    first = {}
    for entry in diagnostics:
        first.setdefault(_sha256_json(entry), entry)
    return list(first.values())


def edge_fields(edge) -> dict[str, Any]:
    """The B2 evidence shared by parsed records, stored rows and the API graph."""
    return dict(
        statement_index=edge.statement_index,
        edge_level=edge.edge_level,
        evidence_source=edge.evidence_source,
        source_raw_ref=edge.source_raw_ref,
        source_table_fqn=edge.source_table_fqn,
        source_column=edge.source_column,
        target_raw_ref=edge.target_raw_ref,
        target_table_fqn=edge.target_table_fqn,
        target_column=edge.target_column,
        expression_redacted=edge.expression_redacted,
        parse_status=edge.parse_status,
        source_resolution_status=edge.source_resolution_status,
        target_resolution_status=edge.target_resolution_status,
        resolution_warning=edge.resolution_warning,
    )


@dataclass(frozen=True, slots=True)
class TableLineageBundle:
    """Per-table materialized B2/B3 artifacts and summary hashes."""

    table_fqn: str
    lineage_collected: bool
    lineage_hash: str
    etl_ast_hash: str | None
    raw_static_hash: str
    b2_lineage_json: str
    b3_etl_sql: str
    statement_count: int
    edge_count: int
    has_cycle: bool
    diagnostics: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class ParsedZoneBLineageResult:
    """Complete Zone B B2/B3 parse output across all tasks and tables in a batch."""

    tasks: list[ParsedTaskRecord]
    edges: list[LineageEdgeRecord]
    table_bundles: dict[str, TableLineageBundle]
    batch_diagnostics: list[dict[str, Any]]


def _sha256_json(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )
    return hashlib.sha256(encoded).hexdigest()


def _redact_token(raw_val: str) -> str:
    digest = hashlib.sha256(f"{_REDACT_SALT}:{raw_val}".encode()).hexdigest()[:8]
    return f"<REDACTED:{digest}>"


def _is_sensitive_literal(val: str) -> bool:
    text = val.strip()
    return bool(
        _EMAIL_RE.fullmatch(text)
        or _CN_PHONE_RE.fullmatch(text)
        or _CN_IDCARD_RE.fullmatch(text)
        or _LONG_DIGITS_RE.fullmatch(text)
        or _SECRET_TOKEN_RE.fullmatch(text)
    )


def redact_sql_and_extract_literals(sql: str) -> tuple[str, int]:
    """Redact credentials and PII inside SQL while keeping deterministic tags."""

    def _kv_sub(match: re.Match[str]) -> str:
        # The final participating group is the value without its optional quotes.
        start, end = match.span(match.lastindex)
        return (
            match.string[match.start() : start]
            + _redact_token(match.string[start:end])
            + match.string[end : match.end()]
        )

    def _lit_sub(match: re.Match[str]) -> str:
        nonlocal count
        start = 2 if match[0][0] in "rR" else 1
        inner = match[0][start:-1]
        if _is_sensitive_literal(inner):
            count += 1
            return f"{match[0][:start]}{_redact_token(inner)}{match[0][-1]}"
        return match[0]

    def _redact_segment(segment: str, *, in_comment: bool) -> str:
        nonlocal count
        part, bearers = _BEARER_RE.subn(lambda m: f"Bearer {_redact_token(m[1])}", segment)
        count += bearers
        if ":" in part or "=" in part:
            part, replacements = _SECRET_KV_RE.subn(_kv_sub, part)
            count += replacements
        part, secret_tokens = _SECRET_TOKEN_RE.subn(lambda m: _redact_token(m[0]), part)
        count += secret_tokens
        if in_comment:
            part, pii = _COMMENT_PII_RE.subn(lambda m: _redact_token(m[0]), part)
            count += pii
        elif "'" in part or '"' in part:
            part = _STRINGS.sub(_lit_sub, part)
        return part

    count = 0
    if "--" in sql or "/*" in sql:
        pieces, start, secret_state = [], 0, None

        def _append_code(segment: str) -> None:
            nonlocal count, secret_state
            if not segment:
                return
            if secret_state and segment.strip():
                if secret_state == "auth" and re.fullmatch(r"\s*Bearer\s*", segment, re.IGNORECASE):
                    pieces.append(segment)
                    secret_state = "bearer"
                    return
                if not (secret_state == "auth" and _BEARER_RE.match(segment.lstrip())):
                    if val_m := _SECRET_VAL_HEAD.match(segment):
                        s, e = val_m.span(val_m.lastindex)
                        segment = segment[:s] + _redact_token(segment[s:e]) + segment[e:]
                        count += 1
                secret_state = None
            trailing_bearer = bool(re.search(r"(?i)\bBearer\s*$", segment))
            eq_match = _SECRET_KEY_EQ_TAIL.search(segment)
            pieces.append(_redact_segment(segment, in_comment=False))
            if segment.strip():
                if trailing_bearer:
                    secret_state = "bearer"
                elif eq_match:
                    secret_state = (
                        "auth" if eq_match.group("key").lower().endswith("authorization") else "kv"
                    )

        for pos, stop, quoted, _ in _sql_tokens(sql):
            if not quoted:
                _append_code(sql[start:pos])
                pieces.append(_redact_segment(sql[pos:stop], in_comment=True))
                start = stop
        _append_code(sql[start:])
        out = "".join(pieces)
    else:
        out = _redact_segment(sql, in_comment=False)
    return out, count


def _extract_statement(index, start, end, dialect, extractor, sql) -> ExtractedStatement:
    redacted, count = redact_sql_and_extract_literals(sql)
    macros = list(dict.fromkeys(_MACRO_RE.findall(redacted)))
    return ExtractedStatement(index, start, end, dialect, extractor, sql, redacted, count, macros)


def _canonical_task_header(raw_col: str) -> str:
    cleaned = str(raw_col).strip().lower()
    return _TASK_HEADER_ALIASES.get(cleaned, cleaned)


def map_task_rows_by_headers(
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Map task JSON positional arrays via header names, diagnosing missing columns & short rows."""
    norm_headers = [_canonical_task_header(c) for c in columns]
    diagnostics: list[dict[str, Any]] = []
    header_set = set(norm_headers)
    required_missing: list[str] = []
    if "task_name" not in header_set:
        required_missing.append("task_name")
    if "task_src" not in header_set and "task_conf" not in header_set:
        required_missing.append("task_src|task_conf")
    if required_missing:
        diagnostics.append(
            _warning(
                "MISSING_TASK_COLUMNS",
                f"Task export missing required columns: {', '.join(required_missing)}",
            )
        )

    mapped, short_rows = map_positional_rows(norm_headers, rows, task=True)
    return mapped, diagnostics + short_rows


def _normalize_task_rows(rows):
    return [
        {_canonical_task_header(k): v for k, v in item.items()}
        for item in rows
        if isinstance(item, dict)
    ]


def decode_tasks_json_bytes(raw_bytes: bytes) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Decode UTF-8 BOM compatible DTB task export JSON into normalized row dicts."""
    text = raw_bytes.decode("utf-8-sig")
    payload = json.loads(text)
    if isinstance(payload, list):
        return _normalize_task_rows(payload), []
    if not isinstance(payload, dict):
        return [], [
            {
                "code": "INVALID_TASK_PAYLOAD",
                "severity": "error",
                "message": "Task JSON payload must be an object or array",
            }
        ]
    inner = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    raw_cols = inner.get("columns")
    raw_rows = inner.get("data", inner.get("rows"))
    if isinstance(raw_cols, list) and isinstance(raw_rows, list):
        col_names = [
            str(c.get("name")) if isinstance(c, dict) and c.get("name") is not None else str(c)
            for c in raw_cols
        ]
        if raw_rows and isinstance(raw_rows[0], dict):
            _, col_diags = map_task_rows_by_headers(col_names, [])
            return _normalize_task_rows(raw_rows), col_diags
        return map_task_rows_by_headers(col_names, raw_rows)
    if isinstance(raw_rows, list):
        return _normalize_task_rows(raw_rows), []
    return [], []


def canonicalize_task_type(raw_type: object) -> tuple[str, dict[str, Any] | None]:
    """Normalize DTB task types (`1/shell`, `2/merge_onself`, `3/spark`) cleanly."""
    text = str(raw_type).strip().lower() if raw_type is not None else ""
    if text in {"1", "shell", "bash", "sh"}:
        return "shell", None
    if text in {"2", "merge_onself", "merge onself", "merge-onself"}:
        return "merge_onself", None
    if text in {"3", "spark", "spark sql", "spark_sql", "spark-sql"}:
        return "spark", None
    message = (
        f"Unsupported task_type '{raw_type}'; marked as unknown without executing"
        if text
        else "Task has missing task_type; marked as unknown"
    )
    return "unknown", _warning("UNKNOWN_TASK_TYPE", message)


def _optional_text(value: object) -> str | None:
    return str(value).strip() if value not in (None, "") else None


def decode_merge_onself_conf(
    raw_conf: object,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Decode potentially multi-encoded (up to 4 JSON string layers) `task_conf`."""

    def failed(reason):
        return None, None, _warning("TASK_CONF_PARSE_FAILED", f"Merge-onself task_conf {reason}")

    if raw_conf is None or (isinstance(raw_conf, str) and not raw_conf.strip()):
        return failed("is empty; parse marked as unknown")
    current: Any = raw_conf
    for _ in range(4):
        if not isinstance(current, str):
            break
        try:
            current = json.loads(current)
        except json.JSONDecodeError:
            return failed("contains malformed JSON; marked as unknown")
    if not isinstance(current, dict):
        return failed("did not decode to a JSON object within 4 layers; marked as unknown")

    params = current.get("params") if isinstance(current.get("params"), dict) else {}
    raw_table = params.get("table") or current.get("table")
    if not isinstance(raw_table, str) or not raw_table.strip():
        return (
            None,
            current,
            _warning(
                "TASK_CONF_MISSING_TABLE",
                "Merge-onself task_conf lacks params.table or top-level table",
            ),
        )
    table_ref = raw_table.strip()
    parts = sum(bool(part) for part in table_ref.split("."))
    if parts in (1, 2):
        catalog = str(params.get("catalog") or current.get("catalog") or "").strip()
        if parts == 1:
            db = str(params.get("database") or current.get("database") or "").strip()
            if not db:
                return table_ref, current, None
            table_ref = f"{db}.{table_ref}"
        if catalog:
            table_ref = f"{catalog}.{table_ref}"
    return table_ref, current, None


def _strip_matching_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in {"'", '"'}:
        return s[1:-1]
    return s


def _expand_variables_static(
    text: str,
    variables: dict[str, str],
    *,
    depth: int = 0,
) -> tuple[str, list[str], bool]:
    """Recursively expand `$VAR` and `${VAR:-default}` without ever executing commands."""
    if depth >= 10 or ("$" not in text and "`" not in text):
        return text, [], False
    unresolved: dict[str, None] = {}

    def redact_command(match: re.Match[str]) -> str:
        # SQL backtick identifiers are plain names, not command previews.
        if re.fullmatch(r"`[\w.]+`", match[0]):
            return match[0]
        token = _redact_token(match[0])
        unresolved[token] = None
        return token

    def expand(match: re.Match[str]) -> str:
        name, has_default, default = match[1].partition(":-")
        if name in variables:
            value, nested, _ = _expand_variables_static(variables[name], variables, depth=depth + 1)
            unresolved.update(dict.fromkeys(nested))
            return value
        if has_default:
            return default
        unresolved[match[0]] = None
        return match[0]

    text = _CMD_SUBST_RE.sub(redact_command, text)
    has_cmd_subst = bool(unresolved)
    text = _DOLLAR_BRACE_RE.sub(expand, text)
    text = _DOLLAR_SIMPLE_RE.sub(expand, text)
    return text, list(unresolved), has_cmd_subst


def _join_shell_continuations(raw_lines):
    """Iterate logical lines with the line number of the first physical line."""
    lines = iter(enumerate(raw_lines, 1))
    for number, text in lines:
        parts = []
        while text.endswith("\\"):
            parts.append(text[:-1] + " ")
            _, text = next(lines, (0, ""))
        yield number, "".join(parts) + text if parts else text


# The optional final backslash belongs to an unfinished quoted argument.
_QUOTED_ARGUMENT = re.compile(
    r"""'((?:[^'\\]++|\\.)*+\\?)'?|"((?:[^"\\]++|\\.)*+\\?)"?""", re.DOTALL
)
# Quoted tokens and comments are opaque both to statement splitting and to the
# structural parser. Doubled quotes produce adjacent opaque tokens.
_RAW_STRING = r"""\b[rR](?:'[^']*+'|"[^"]*+")"""
_STRINGS = re.compile(
    _RAW_STRING + r"""|(?:'(?:[^'\\]++|\\.)*+'|"(?:[^"\\]++|\\.)*+")""", re.DOTALL
)
_OPAQUE = re.compile(_RAW_STRING + r"|`[^`]*+`?|" + _QUOTED_ARGUMENT.pattern, re.DOTALL)
_BOUNDARY = re.compile(r"--[^\n]*|/\*|" + _OPAQUE.pattern, re.DOTALL)
_SPARK_API = re.compile(
    rf"""\bspark{_PY_WS}\.{_PY_WS}(?:read{_PY_WS}\.{_PY_WS})?table{_PY_WS}\({_PY_WS}(?:[rRuUbB]{{0,2}})["']([\w.`]+)["']{_PY_WS},?{_PY_WS}\)"""
    rf"""|\b(?:spark{_PY_WS}\.{_PY_WS}read{_PY_WS}\.{_PY_WS})?option{_PY_WS}\({_PY_WS}["']dbtable["']{_PY_WS},{_PY_WS}["']([\w.`]+)["']{_PY_WS},?{_PY_WS}\)"""
    rf"""|\bspark{_PY_WS}\.{_PY_WS}sql{_PY_WS}\({_PY_WS}(?:sqlQuery{_PY_WS}={_PY_WS})?((?:[rRfF]{{1,2}})?'''(?:[^'\\{{}}]|\\.|'(?!''))*'''|(?:[rRfF]{{1,2}})?\"\"\"(?:[^\"\\{{}}]|\\.|\"(?!\"\"))*\"\"\"|(?:[uUbB])?'''(?:[^'\\]|\\.|'(?!''))*'''|(?:[uUbB])?\"\"\"(?:[^\"\\]|\\.|\"(?!\"\"))*\"\"\"|(?:[rR])'(?:[^']*+)'|(?:[rR])"(?:[^"]*+)"|(?:[fF])'(?:[^'\\{{}}]|\\.)*+'|(?:[fF])"(?:[^"\\{{}}]|\\.)*+"|(?:[uUbB])?'(?:[^'\\]++|\\.)*+'|(?:[uUbB])?"(?:[^"\\]++|\\.)*+"){_PY_WS},?{_PY_WS}\)"""
    r"|\.\s*" + _TEMP_VIEW_CALL_RE.pattern + r"|#[^\n]*|" + _OPAQUE.pattern,
    re.IGNORECASE | re.DOTALL,
)
_SPARK_VIEW_SUFFIX = re.compile(
    r"\s*\.\s*(?:load\(\s*\)\s*\.\s*)?"
    r"""(?:select\(\s*(?P<columns>["'][a-z_]\w*["'](?:\s*,\s*["'][a-z_]\w*["'])*)\s*\)\s*\.\s*)?"""
    + _TEMP_VIEW_CALL_RE.pattern, re.I
)
_BLOCK_DELIMITER = re.compile(r"/\*|\*/")
_NON_SPACE = re.compile(r"\S")


def _sql_tokens(sql):
    """Yield opaque token spans, keeping nested block comments together."""
    cursor = 0
    valid = True
    while token := _BOUNDARY.search(sql, cursor):
        pos, cursor = token.span()
        if sql[pos] == "/":
            depth = 1
            for marker in _BLOCK_DELIMITER.finditer(sql, cursor):
                depth += 1 if marker[0] == "/*" else -1
                if depth == 0:
                    cursor = marker.end()
                    break
            else:
                valid, cursor = False, len(sql)
        yield pos, cursor, sql[pos] not in "/-", valid


def _without_comments(sql, *, locate=False, preserve_offsets=False):
    """Separate comments from code. Keep exact offsets for the line locator."""
    if "--" not in sql and "/*" not in sql:
        return sql, True
    pieces, start, valid = [], 0, True
    for pos, cursor, quoted, complete in _sql_tokens(sql):
        valid = valid and complete
        if locate:
            gap = ("~" if quoted else " ") * (cursor - pos)
        elif quoted:
            continue
        elif preserve_offsets:
            gap = re.sub(r"[^\n]", " ", sql[pos:cursor])
        elif sql[pos - 1 : pos].isspace() or sql[cursor : cursor + 1].isspace():
            gap = ""
        else:
            gap = " "
        pieces.extend((sql[start:pos], gap))
        start = cursor
    pieces.append(sql[start:])
    return "".join(pieces), valid


def _blank_token(match):
    return "~" * len(match[0])


def _collect_temp_views_from_text(text: str):
    """Track literal view registrations, including those with unprovable receivers."""
    if not _TEMP_VIEW_CALL_RE.search(text) and not _SPARK_SQL_CALL_RE.search(text):
        return
    # Blank comments only, retaining offsets and the arguments of actual calls.
    text, _ = _without_comments(text, preserve_offsets=True)
    consumed = 0
    for call in _SPARK_API.finditer(text):
        if call.start() < consumed:
            continue
        if call["view"]:
            # Consume the receiver with its registration, without exposing arbitrary
            # host-language expressions as an additional B3 SQL statement.
            start = max(
                consumed,
                text.rfind(";", consumed, call.start()) + 1,
                text.rfind("\n", consumed, call.start()) + 1,
            )
            consumed = call.end()
            yield start, consumed, call[0], "spark_temp_view"
            continue
        if not any(call.group(1, 2, 3)):
            continue
        suffix = _SPARK_VIEW_SUFFIX.match(text, call.end())
        if call[3]:
            lit = call[3]
            idx = 0
            while idx < len(lit) and lit[idx] in "rRuUbBfF":
                idx += 1
            raw = any(ch in "rR" for ch in lit[:idx])
            inner_lit = lit[idx:]
            quote = inner_lit[0]
            delim = 3 if inner_lit.startswith(quote * 3) else 1
            body = inner_lit[delim:-delim]
            query = body if raw else body.replace("\\" + quote, quote)
        else:
            query = f"SELECT * FROM {call[1] or call[2]}"
        if suffix:
            consumed = suffix.end()
            if suffix["columns"]:
                columns = re.sub(r"""['"]""", "", suffix["columns"])
                query = f"SELECT {columns} FROM ({query}) AS spark_input"
            scope = "GLOBAL " if suffix["global_view"] else ""
            definition = f"CREATE {scope}TEMP VIEW {suffix['view']} AS {query}"
            yield call.start(), suffix.end(), definition, "spark_temp_view"
        elif call[3]:
            consumed = call.end()
            yield call.start(), consumed, query, "spark_sql_call"


def _spark_statements(text):
    cursor = 0
    line = 1
    for start, stop, definition, kind in _collect_temp_views_from_text(text):
        for first, last, sql in split_sql_statements(text[cursor:start]):
            yield line + first - 1, line + last - 1, sql, "spark_sql"
        line += text.count("\n", cursor, start)
        end = line + text.count("\n", start, stop)
        yield line, end, definition, kind
        cursor, line = stop, end
    for first, last, sql in split_sql_statements(text[cursor:]):
        yield line + first - 1, line + last - 1, sql, "spark_sql"


def split_sql_statements(sql: str) -> list[tuple[int, int, str]]:
    """Split at unquoted semicolons. Keep comments, but locate the first code line."""
    if "\n" not in sql:
        if ";" not in sql and "--" not in sql and "/*" not in sql:
            return [(1, 1, text)] if (text := sql.strip()) else []
        if not any(ch in sql for ch in "'\"`-/"):
            return [(1, 1, text) for part in sql.split(";") if (text := part.strip())]

    code, valid = _without_comments(sql, locate=True)
    if ";" in code and ("'" in code or '"' in code or "`" in code):
        code = _OPAQUE.sub(_blank_token, code)
    statements = []
    cursor, line = 0, 1
    for part in code.split(";"):
        stop = cursor + len(part)
        end = line + sql.count("\n", cursor, stop)
        if candidate := sql[cursor:stop].strip():
            first = _NON_SPACE.search(part)
            start = line + sql.count("\n", cursor, cursor + first.start()) if first else end
            if first or (not valid and stop == len(sql)):
                statements.append((start, end, candidate))
        cursor, line = stop + 1, end
    return statements


def _extract_livy_sql_arg(line: str) -> str | None:
    """Extract the SQL string or variable argument passed to `submit_sql_and_wait` safely."""
    m = _LIVY_START_RE.search(line)
    if not m:
        return None
    rest = line[m.end() :].strip()
    if not rest:
        return None
    if quoted := _QUOTED_ARGUMENT.match(rest):
        value = quoted[1] if quoted[1] is not None else quoted[2]
        # Preserve SQL escapes such as \' inside a double-quoted Shell argument.
        return re.sub(rf"\\([{rest[0]}\\])", r"\1", value)
    # Unquoted variable or call form like submit_sql_and_wait $SQL or submit_sql_and_wait($SQL)
    token = rest.rstrip(") ").partition(",")[0].strip()
    return _strip_matching_quotes(token)


def extract_shell_statements(
    script: str,
) -> tuple[
    list[ExtractedStatement],
    dict[str, str],
    list[str],
    dict[str, list[str]],
    list[dict[str, Any]],
]:
    """Extract SQL statements, static variables, temp views, and diagnostics from Shell scripts.

    NEVER executes any script or subshell command. One shared output feeds both B2 & B3.
    """
    statements, variables, unresolved, views, diagnostics = _extract_shell(script)
    if any("view" in s.redacted_sql.lower() for s in statements):
        _parse_script(statements, views)
    # The public Shell extractor only returns submitted SQL, never Spark API calls.
    submitted = [s for s in statements if s.extractor != "spark_temp_view"]
    if len(submitted) != len(statements):
        submitted = [replace(s, statement_index=i) for i, s in enumerate(submitted, 1)]
    return submitted, variables, unresolved, views, diagnostics


def _extract_shell(script):
    variables: dict[str, str] = {}
    unresolved_all: dict[str, None] = {}
    diagnostics: list[dict[str, Any]] = []
    extracted: list[ExtractedStatement] = []

    raw_lines = script.splitlines()

    def _record_unresolved(items: Sequence[str], line_no: int) -> None:
        for tok in items:
            if tok not in unresolved_all:
                unresolved_all[tok] = None
                diagnostics.append(
                    _warning(
                        "UNRESOLVED_VARIABLE",
                        f"Shell variable or command substitution '{tok}' at line {line_no} "
                        "could not be statically resolved and was never executed",
                        line=line_no,
                        variable=tok,
                    )
                )

    def emit(
        sql: str,
        line: int,
        dialect: str,
        extractor: str,
        *,
        heredoc_end: int | None = None,
    ) -> None:
        expanded, unresolved, _ = _expand_variables_static(sql, variables)
        _record_unresolved(unresolved, line)
        for start, end, statement, kind in _spark_statements(expanded):
            first = line if heredoc_end is None else line + start
            last = line if heredoc_end is None else min(heredoc_end, line + end)
            extracted.append(
                _extract_statement(
                    len(extracted) + 1,
                    first,
                    last,
                    dialect,
                    kind if kind == "spark_temp_view" else extractor,
                    statement,
                )
            )

    logical_lines = _join_shell_continuations(raw_lines)
    skip_until = 0
    for line_no, line_text in logical_lines:
        if line_no <= skip_until:
            continue
        stripped = line_text.strip()
        if not stripped or stripped.startswith("#"):
            continue

        if heredoc := _HEREDOC_START_RE.search(stripped):
            # Heredoc contents retain their physical newlines and backslashes.
            stop = line_no
            while stop < len(raw_lines) and raw_lines[stop].strip() != heredoc[1]:
                stop += 1
            skip_until = min(stop + 1, len(raw_lines))
            command = stripped.lower()
            if _MYSQL_RE.match(stripped) or "mysql" in command:
                dialect, extractor = "mysql", "shell_mysql_heredoc"
            elif "beeline" in command:
                dialect, extractor = "hive", "shell_beeline_heredoc"
            elif "submit_sql_and_wait" in command:
                dialect, extractor = "spark", "shell_livy_heredoc"
            else:
                dialect, extractor = "sql", "shell_heredoc"

            emit(
                "\n".join(raw_lines[line_no:stop]),
                line_no,
                dialect,
                extractor,
                heredoc_end=skip_until,
            )
            continue

        # Multi-line assignment check (`VAR="...\n..."`)
        assign_m = _VAR_ASSIGN_RE.match(stripped)
        if (
            assign_m
            and "submit_sql_and_wait" not in stripped
            and not _SPARK_SQL_CALL_RE.search(stripped)
            and "tempview" not in stripped.lower()
        ):
            var_name = assign_m.group(1)
            raw_rhs = assign_m.group(2)
            quote_char = raw_rhs[0] if raw_rhs and raw_rhs[0] in {"'", '"'} else None
            if quote_char and not (len(raw_rhs) >= 2 and raw_rhs.endswith(quote_char)):
                # Collect until closing quote in logical_lines
                acc = [raw_rhs]
                for _, next_text in logical_lines:
                    acc.append(next_text)
                    if next_text.rstrip().endswith(quote_char):
                        break
                raw_rhs = "\n".join(acc)

            unquoted = _strip_matching_quotes(raw_rhs)
            if quote_char == "'":
                variables[var_name] = unquoted
            else:
                expanded_val, unres, _ = _expand_variables_static(unquoted, variables)
                _record_unresolved(unres, line_no)
                variables[var_name] = expanded_val
            # Mask before expansion into other variables or SQL drops the key context.
            value = variables[var_name]
            if _SECRET_KV_RE.match(f"{var_name}=x") or _is_sensitive_literal(value):
                variables[var_name] = _redact_token(value)
            continue

        spark_chunk, spark_end = stripped, line_no
        has_spark_start = bool(
            "tempview" in stripped.lower()
            or _SPARK_SQL_CALL_RE.search(stripped)
            or re.search(r"\bspark\s*\.\s*sql\b", stripped, re.IGNORECASE)
        )
        if has_spark_start:
            acc = [stripped]
            in_triple: str | None = None

            def _scan_py_line(line_s: str, cur_triple: str | None) -> tuple[int, str | None]:
                delta, pos, n = 0, 0, len(line_s)
                while pos < n:
                    if cur_triple:
                        end_t = line_s.find(cur_triple, pos)
                        if end_t == -1:
                            return delta, cur_triple
                        pos = end_t + 3
                        cur_triple = None
                        continue
                    ch = line_s[pos]
                    if ch == "#":
                        break
                    if line_s[pos : pos + 3] in ("'''", '"""'):
                        cur_triple = line_s[pos : pos + 3]
                        pos += 3
                        continue
                    if ch in ("'", '"'):
                        pos += 1
                        while pos < n:
                            if line_s[pos] == "\\" and pos + 1 < n:
                                pos += 2
                                continue
                            if line_s[pos] == ch:
                                pos += 1
                                break
                            pos += 1
                        continue
                    if ch == "(":
                        delta += 1
                    elif ch == ")":
                        delta -= 1
                    pos += 1
                return delta, cur_triple

            depth_p, in_triple = _scan_py_line(stripped, None)
            if depth_p > 0 or in_triple is not None:
                for next_no, next_text in logical_lines:
                    if next_no <= line_no:
                        continue
                    acc.append(next_text)
                    d_next, in_triple = _scan_py_line(next_text, in_triple)
                    depth_p += d_next
                    spark_end = next_no
                    if depth_p <= 0 and in_triple is None:
                        break
                spark_chunk = "\n".join(acc)
                skip_until = max(skip_until, spark_end)

        spark_items = list(_collect_temp_views_from_text(spark_chunk))
        cursor = 0
        for s_start, s_stop, definition, kind in spark_items:
            gap = spark_chunk[cursor:s_start]
            if _SPARK_SQL_CALL_RE.search(gap):
                extracted.append(
                    _extract_statement(
                        len(extracted) + 1, line_no, spark_end, "spark", "spark_sql", gap.strip()
                    )
                )
            extracted.append(
                _extract_statement(
                    len(extracted) + 1, line_no, spark_end, "spark", kind, definition
                )
            )
            cursor = s_stop
        tail_gap = spark_chunk[cursor:]
        if _SPARK_SQL_CALL_RE.search(tail_gap):
            extracted.append(
                _extract_statement(
                    len(extracted) + 1, line_no, spark_end, "spark", "spark_sql", tail_gap.strip()
                )
            )
        sql_candidate = _extract_livy_sql_arg(stripped)
        if sql_candidate is not None:
            emit(sql_candidate, line_no, "spark", "shell_livy")
        else:
            for pattern, dialect, extractor in (
                (_BEELINE_RE, "hive", "shell_beeline"),
                (_MYSQL_RE, "mysql", "shell_mysql_e"),
            ):
                if match := pattern.match(stripped):
                    args = match[1]
                    chunks = _EXEC_FLAG_DOUBLE_RE.findall(
                        args + " "
                    ) + _EXEC_FLAG_SINGLE_RE.findall(args)
                    for chunk in chunks:
                        emit(chunk, line_no, dialect, extractor)
                    break
    safe_vars = {k: redact_sql_and_extract_literals(v)[0] for k, v in variables.items()}
    return extracted, safe_vars, list(unresolved_all), {}, diagnostics


def _sql_structure(sql):
    """Return equal-length display and matching text, or reject an unfinished token."""
    text, valid = _without_comments(sql)
    if not valid:
        return None
    shape = text = text.strip()
    if "'" in text or '"' in text:
        shape = _STRINGS.sub(_blank_token, text)
        if "'" in shape or '"' in shape:
            return None
    if "`" in shape and ("``" in shape or "`" in re.sub(r"`[a-zA-Z0-9_.$-]+`", "", shape)):
        return None
    depth = 0
    if "(" in shape or ")" in shape:
        for token in _PARENS.findall(shape):
            depth += 1 if token == "(" else -1
            if depth < 0:
                return None
    return None if depth else (text, shape)


def _extract_ctes(sql, text, offset):
    """Extract CTE bodies from display text using offsets in the structural mask."""
    head = _CTE_HEAD_RE.match(sql)
    if not head:
        return {}, sql
    cursor = head.end()
    cte_names = {}
    while True:
        entry = _CTE_ENTRY_RE.match(sql, cursor)
        if not entry or (name := entry[1].lower()) in cte_names:
            return None
        depth = 1
        # _sql_structure has already checked every parenthesis pair.
        for close in _PARENS.finditer(sql, entry.end()):
            depth += 1 if close[0] == "(" else -1
            if not depth:
                break
        cte_names[name] = text[offset + entry.end() : offset + close.start()]
        cursor = close.end()
        if not (comma := _NEXT_CTE.match(sql, cursor)):
            break
        cursor = comma.end()
    return cte_names, sql[cursor:].strip()


def _projection_bounds(sql):
    start = None
    commas = []
    depth = 0
    for match in _CLAUSE_RE.finditer(sql):
        token = match[0]
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        elif not depth:
            if start is None and token.upper() == "SELECT":
                start = match.end()
            elif start is not None:
                if token == ",":
                    commas.append(match.start())
                elif token.upper() == "FROM":
                    return start, commas, match.start()
    return start, commas, len(sql)


def _from_commas(shape):
    """Only top-level relation separators count, never function or ORDER BY commas."""
    if "," not in shape:
        return set()
    positions = set()
    depth, in_from = 0, False
    for match in _FROM_TOKENS.finditer(shape):
        token = match[0].upper()
        if token == "(":
            depth += 1
        elif token == ")":
            depth -= 1
        elif not depth and not token.startswith("`"):
            if token == ",":
                if in_from:
                    positions.add(match.start())
            else:
                in_from = token == "FROM"
    return positions


def _table_references(shape, commas):
    for prefix in _RELATION_PREFIX.finditer(shape):
        if prefix[0].startswith(",") and prefix.start() not in commas:
            continue
        if relation := _RELATION_NAME.match(shape, prefix.end()):
            alias = relation[3] or relation[4]
            if relation["explicit_as"] and alias and not alias.startswith("`"):
                alias = f"`{alias}`"
            yield prefix.start(), relation[1], alias


def _subquery_end(shape, start):
    # _sql_structure has already validated the paired parentheses.
    level = 1
    for token in _PARENS.finditer(shape, start):
        level += 1 if token[0] == "(" else -1
        if not level:
            return token.start()


def _predicates(pattern, shape, text):
    return [
        _WHITESPACE.sub(" ", text[match.start(1) : match.end(1)].strip())
        for match in re.finditer(pattern, shape, flags=re.IGNORECASE | re.DOTALL)
    ]


def _parse_projection_item(
    expr_str: str,
    *,
    explicit_target_col: str | None,
    alias_to_table: dict[str, str],
    default_source_table: str | None,
) -> tuple[list[ColumnProjection], bool]:
    """Extract target column & source `(table, column)` pairs from a SELECT projection."""
    text = expr_str.strip()
    if text == "*" or text.endswith(".*"):
        return [], True

    # A plain column has no expression alias, literal or function to scan.
    if direct := _SIMPLE_COLUMN.fullmatch(text):
        prefix, column = direct.groups()
        if column.upper() not in _SQL_KEYWORDS and (
            not prefix or prefix.upper() not in _SQL_KEYWORDS
        ):
            source = (
                alias_to_table.get(prefix, alias_to_table.get(prefix.lower()))
                if prefix
                else default_source_table
            )
            target = column if explicit_target_col is None else explicit_target_col
            if not target:
                return [], False
            return [
                ColumnProjection(
                    target, source, column if prefix or source else None, text, "parsed"
                )
            ], False

    target_col = explicit_target_col
    value_expr = text
    as_m = re.match(
        r"^(.+?)\s+AS\s+([a-zA-Z_`\"][a-zA-Z0-9_`\"]*)\s*$",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if as_m:
        value_expr = as_m.group(1).strip()
        target_col = target_col or as_m.group(2).strip('`" ')
    else:
        # Handle `expr alias` only when trailing token isn't closing a function or keyword
        sp_m = re.match(r"^(.+?)\s+([a-zA-Z_`\"][a-zA-Z0-9_`\"]*)\s*$", text, re.DOTALL)
        if sp_m and sp_m.group(2).upper() not in _SQL_KEYWORDS:
            lhs = sp_m.group(1).strip()
            if lhs and lhs[-1] not in {"(", ",", "+", "-", "*", "/"}:
                value_expr = lhs
                target_col = target_col or sp_m.group(2).strip('`" ')

    # A valid alias cannot leave a dangling quote in its expression.
    stripped_lits = _STRINGS.sub(" ", value_expr)
    if '"' in stripped_lits:
        value_expr, target_col = text, explicit_target_col
        stripped_lits = _STRINGS.sub(" ", text)

    if target_col is None:
        tail_col_m = re.match(
            r"^(?:[a-zA-Z0-9_$.`]+\.)?([a-zA-Z_][a-zA-Z0-9_]*)$",
            value_expr.strip("` "),
        )
        if tail_col_m:
            target_col = tail_col_m.group(1)

    if not target_col:
        return [], False

    # Find qualified column references inside expression (e.g. `o.amount` or `hive.db.tbl.col`)
    dotted_refs = re.findall(
        r"\b([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)+)\b",
        stripped_lits,
    )
    pairs: dict[tuple[str | None, str | None], None] = {}
    for full_path in dotted_refs:
        prefix, col = full_path.rsplit(".", 1)
        if prefix.upper() not in _SQL_KEYWORDS and col.upper() not in _SQL_KEYWORDS:
            source = alias_to_table.get(prefix, alias_to_table.get(prefix.lower()))
            pairs[source, col] = None

    if not pairs and default_source_table:
        # Bare column names can be attributed only to a single physical source.
        func_names = set(re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", stripped_lits))
        for col in re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\b", stripped_lits):
            if col.upper() not in _SQL_KEYWORDS and col not in func_names:
                pairs[default_source_table, col] = None
    if not pairs:
        pairs[default_source_table, None] = None

    return [
        ColumnProjection(
            target_column=target_col,
            source_raw_ref=source,
            source_column=col,
            expression_redacted=value_expr,
            parse_status="parsed",
        )
        for source, col in pairs
    ], False


def _create_target(prefix):
    name = prefix["target"].replace("`", "")
    if prefix["temporary"] and prefix["temporary"].upper().startswith("GLOBAL"):
        return "global_temp." + name
    return name


class _ViewColumns(dict):
    """Named dependencies can be partial. Star expansion needs every position."""

    ordered = False


def _ordered_columns(table):
    if not table:
        return []
    positions = [c["seq_no"] for c in table.columns]
    if len(positions) > 1 and (None in positions or len(set(positions)) != len(positions)):
        return []
    return [c["column_name"] for c in table.columns]


def _star_positions(refs, view_columns, temp_map, catalog):
    """Expand in relation order, including repeated instances of the same view."""
    positions = []
    for ref in refs:
        if ref in temp_map:
            fields = view_columns.get(ref)
            if not fields or not fields.ordered:
                return []
            positions.extend(fields.values())
        elif ref:
            table = catalog.tables_by_fqn.get(catalog.resolve(ref).table_fqn)
            if not (columns := _ordered_columns(table)):
                return []
            positions.extend([(ref, col)] for col in columns)
        else:
            return []
    return positions


def parse_sql_statement_static(
    *,
    statement_index: int,
    start_line: int,
    end_line: int,
    dialect: str,
    extractor: str,
    raw_sql: str,
    temp_views: dict[str, list[str]] | None = None,
) -> ParsedSqlStatement:
    """Statically parse a single SQL statement into dependencies, column projections & AST hash."""
    statement = _extract_statement(
        statement_index, start_line, end_line, dialect, extractor, raw_sql
    )
    return _parse_statement(statement, temp_views)


def _parse_statement(
    statement: ExtractedStatement,
    temp_views,
    temporary=None,
    view_columns=None,
    cte=None,
    depth=0,
    catalog=None,
    visible_ctes=frozenset(),
) -> ParsedSqlStatement:
    direct_inputs = {}
    cte_edges = []
    definitions = {}
    used_ctes = set()
    predicate_scopes = []

    def record_scope(role, inner):
        predicate_scopes.append(
            (
                role,
                sorted(inner.source_raw_refs),
                inner.alias_bindings,
                [
                    (p.target_column, p.source_raw_ref, p.source_column)
                    for p in inner.projections
                ],
                inner.is_star_projection,
                inner.join_conditions,
                inner.filter_predicates,
                inner.predicate_scopes,
            )
        )

    is_data_statement = False
    statement_index = statement.statement_index
    redacted_sql = statement.redacted_sql
    macros = statement.macros
    if assignments := _SET_MACRO_RE.findall(redacted_sql):
        macros = [*macros, *dict.fromkeys(f"SET {k}={v.strip()}" for k, v in assignments)]
    target_raw_ref: str | None = None
    temporary_view = False
    alias_bindings_out: dict[str, str] = {}
    diags: list[dict[str, Any]] = []

    def result(
        *,
        target=None,
        sources=(),
        projections=(),
        joins=(),
        filters=(),
        kind=None,
        has_star=None,
        failed=False,
    ):
        if sources and "~" in cleaned and any("~" in source for source in sources):
            return _fail(f"Statement {statement_index} has an unsupported quoted table")
        # Walk the ordered WITH scope backwards, following only live dependencies.
        if definitions and not failed:
            joins, filters = list(joins), list(filters)
            for name in reversed(definitions):
                if name not in used_ctes:
                    continue
                used_ctes.remove(name)
                inner = definitions[name]
                if inner is None:
                    return _fail(f"Statement {statement_index} has an unsupported CTE reference")
                # Only free references cross a nested WITH boundary.
                used_ctes.update(inner.outer_ctes)
                cte_edges.extend(inner.cte_edges)
                cte_edges.extend((raw, role, name) for raw, role in inner.direct_inputs)
                diags.extend(inner.diagnostics)
                record_scope(("cte", name), inner)
                joins.extend(inner.join_conditions)
                filters.extend(inner.filter_predicates)
        digest = None
        if not failed and cte is None:
            ast = {
                "version": _AST_HASH_VERSION,
                "dialect": statement.dialect.lower(),
                "macros": sorted(macros),
                "target": target,
                "sources": sorted(sources),
                "projections": [
                    {
                        "target_col": p.target_column,
                        "src": p.source_raw_ref,
                        "src_col": p.source_column,
                        "expr": _WHITESPACE.sub(" ", p.expression_redacted),
                    }
                    for p in projections
                ],
                "joins": list(joins),
                "filters": list(filters),
            }
            if predicate_scopes:
                ast["predicate_scopes"] = predicate_scopes
            # B3 v2 distinguishes SET/USE, MERGE and SELECT by key presence.
            if kind is not None:
                ast["statement_kind"] = kind
            if has_star is not None:
                ast["has_star"] = has_star
            digest = _sha256_json(ast)
        return ParsedSqlStatement(
            statement_index=statement_index,
            start_line=statement.start_line,
            end_line=statement.end_line,
            dialect=statement.dialect,
            extractor=statement.extractor,
            redacted_sql=redacted_sql,
            parse_status="unknown" if failed else "parsed",
            target_raw_ref=target,
            source_raw_refs=list(sources),
            projections=list(projections),
            join_conditions=list(joins),
            filter_predicates=list(filters),
            macros=macros,
            is_star_projection=bool(has_star),
            ast_hash=digest,
            can_prove_synonym=False,
            can_prove_online_join=False,
            diagnostics=diags,
            direct_inputs=list(direct_inputs),
            cte_edges=cte_edges,
            outer_ctes=used_ctes,
            is_data_statement=is_data_statement,
            predicate_scopes=predicate_scopes,
            alias_bindings=sorted(alias_bindings_out.items()),
        )

    def _fail(msg: str) -> ParsedSqlStatement:
        diags.append(
            _warning(
                "SQL_PARSE_FAILED",
                msg,
                statement_index=statement_index,
                start_line=statement.start_line,
            )
        )
        return result(failed=True, target=target_raw_ref if temporary_view else None)

    if statement.extractor == "spark_temp_view":
        # The API registration is known even when the SQL receiver is malformed.
        if redacted_sql.startswith("."):
            registration = _TEMP_VIEW_CALL_RE.search(redacted_sql)
            if registration:
                scope = "global_temp." if registration["global_view"] else ""
                target_raw_ref = scope + registration["view"]
        elif definition := _CREATE_TGT_RE.match(redacted_sql) or _CREATE_TEMP_VIEW_HEADER_RE.match(
            redacted_sql
        ):
            target_raw_ref = _create_target(definition)
        if target_raw_ref:
            temporary_view = True
            if temporary is not None:
                temporary.add(statement_index)
            if redacted_sql.startswith("."):
                is_data_statement = True
                return _fail(f"Statement {statement_index} has an unknown Spark view receiver")
    elif definition := _CREATE_TEMP_VIEW_HEADER_RE.match(redacted_sql):
        target_raw_ref = _create_target(definition)
        temporary_view = True
        if temporary is not None:
            temporary.add(statement_index)

    if _SPARK_SQL_CALL_RE.search(redacted_sql):
        is_data_statement = True
    if not (parts := _sql_structure(redacted_sql)):
        return _fail(
            f"Statement {statement_index} has invalid or unsupported delimiters; marked unknown"
        )
    text, cleaned = parts
    if not cleaned:
        return _fail(f"Statement {statement_index} is empty after stripping comments")
    if not temporary_view and (definition := _CREATE_TEMP_VIEW_HEADER_RE.match(cleaned)):
        target_raw_ref = _create_target(definition)
        temporary_view = True
        if temporary is not None:
            temporary.add(statement_index)

    first_word_m = re.match(r"^\s*([a-zA-Z]+)", cleaned)
    first_word = first_word_m.group(1).upper() if first_word_m else ""
    is_data_statement = (
        is_data_statement
        or first_word in {"SELECT", "WITH", "INSERT", "MERGE", "UPDATE", "DELETE", "VALUES"}
        or bool(_SPARK_SQL_CALL_RE.search(cleaned))
    )
    if first_word not in _SQL_START_VERBS:
        return _fail(
            f"Statement {statement_index} starts with unsupported token '{first_word}'; "
            "marked unknown"
        )

    # Pure SET / USE configuration statement contributes macro context without failing parse
    if first_word in {"SET", "USE"}:
        return result(kind=first_word)

    explicit_target_cols: list[str] = []
    prefix = _INSERT_TGT_RE.match(cleaned) if first_word == "INSERT" else None
    if first_word == "CREATE":
        prefix = _CREATE_TGT_RE.match(cleaned)
        is_data_statement = bool(prefix and not prefix["temporary"])
    mrg_m = _MERGE_RE.match(cleaned) if first_word == "MERGE" else None
    query = cleaned[prefix.start("query") :] if prefix else cleaned
    if mrg_m and mrg_m[2]:
        query = mrg_m[2]
    offset = mrg_m.start(2) if mrg_m and mrg_m[2] else len(cleaned) - len(query)
    if not (ctes := _extract_ctes(query, text, offset)):
        return _fail(f"Statement {statement_index} has an unsupported CTE; marked unknown")
    cte_names, main_query = ctes
    if first_word == "WITH" and (prefix := _INSERT_TGT_RE.match(main_query)):
        main_query = main_query[prefix.start("query") :]
    if prefix:
        if first_word == "CREATE":
            target_raw_ref = _create_target(prefix)
            temporary_view = bool(prefix["temporary"])
        else:
            target_raw_ref = prefix["target"].replace("`", "")
        if temporary_view and temporary is not None:
            temporary.add(statement_index)
        if (first_word != "CREATE" or temporary_view) and prefix["columns"]:
            start, end = prefix.span("columns")
            offset = len(cleaned) - len(prefix.string)
            columns = text[offset + start : offset + end]
            explicit_target_cols = [c.strip('`" ') for c in columns.split(",") if c.strip()]
    elif mrg_m:
        target_raw_ref = mrg_m[1].replace("`", "")
    elif first_word in {"INSERT", "CREATE", "MERGE", "WITH"} and re.search(
        r"\b(?:INTO|TABLE|VIEW|OVERWRITE)\s+~", cleaned, re.I
    ):
        return _fail(f"Statement {statement_index} has an unsupported quoted target")

    temp_map = temp_views or {}
    outer_columns = view_columns
    sources: dict[str, None] = {}
    # A WITH clause has a private, ordered scope. Each body sees only earlier
    # definitions. Share the SQL view projection rules, including star handling.
    if cte_names:
        if depth >= 64:
            return _fail(f"Statement {statement_index} exceeds the supported CTE nesting depth")
        temp_map = temp_map.copy()
        view_columns = dict(view_columns or {})
        for name in cte_names:
            temp_map.pop(name, None)
            view_columns.pop(name, None)
        visible_ctes = set(visible_ctes).difference(cte_names)
        for name, body in cte_names.items():
            inner = _parse_statement(
                replace(statement, redacted_sql=body),
                temp_map,
                view_columns=view_columns,
                cte=name,
                catalog=catalog,
                depth=depth + 1,
                visible_ctes=visible_ctes,
            )
            if (
                inner.parse_status != "parsed"
                or name not in view_columns
                or any(s.lower() in cte_names for s in inner.source_raw_refs)
            ):
                definitions[name] = None
                view_columns[name] = {}
                temp_map[name] = []
            else:
                definitions[name] = inner
                temp_map[name] = inner.source_raw_refs
            visible_ctes.add(name)

    alias_to_table: dict[str, str] = {}
    expanded_views: set[str] = set()
    logical_inputs = []
    explicit_aliases = {}

    def _add_physical_source(raw_tbl: str, alias: str | None = None) -> None:
        cleaned_tbl = raw_tbl.replace("`", "")
        if not cleaned_tbl or cleaned_tbl.upper() in _SQL_KEYWORDS:
            return
        if view_columns and cleaned_tbl not in temp_map and cleaned_tbl.lower() in view_columns:
            cleaned_tbl = cleaned_tbl.lower()
        if view_columns is not None:
            logical_inputs.append(cleaned_tbl)
        if not cleaned_tbl.startswith("@derived"):
            role = "physical"
            if cleaned_tbl in visible_ctes:
                role = "cte"
                used_ctes.add(cleaned_tbl)
            elif cleaned_tbl in temp_map:
                role = "temporary_view"
            direct_inputs[cleaned_tbl, role] = None
        source = cleaned_tbl
        quoted_alias = bool(alias and alias.startswith("`") and alias.endswith("`"))
        bare_alias = alias[1:-1] if quoted_alias else alias
        valid_alias = (
            bare_alias.lower()
            if bare_alias and (quoted_alias or bare_alias.upper() not in _SQL_KEYWORDS)
            else None
        )
        short = cleaned_tbl.split(".")[-1].lower()
        key = cleaned_tbl.lower()
        if cleaned_tbl in temp_map:
            resolved_views = temp_map[cleaned_tbl]
            if cleaned_tbl not in expanded_views:
                sources.update(dict.fromkeys(resolved_views))
                expanded_views.add(cleaned_tbl)
            if resolved_views and (not view_columns or cleaned_tbl not in view_columns):
                source = resolved_views[-1]
            # An explicit alias hides the implicit view name in SQL scope.
            if not valid_alias:
                alias_to_table[short] = source
                alias_to_table[key] = source
        else:
            sources[cleaned_tbl] = None
            if not valid_alias:
                alias_to_table.setdefault(short, source)
                alias_to_table.setdefault(key, source)
        if valid_alias:
            explicit_aliases[valid_alias] = source

    if mrg_m:
        if mrg_m.group(3):
            _add_physical_source(mrg_m.group(3), mrg_m.group(4))
        elif mrg_m.group(2):
            for _, sub_tbl, sub_alias in _table_references(main_query, _from_commas(main_query)):
                _add_physical_source(sub_tbl, sub_alias)
        join_conditions = [_WHITESPACE.sub(" ", text[mrg_m.start(5) : mrg_m.end(5)].strip())]
        return result(target=target_raw_ref, sources=sources, joins=join_conditions)

    start, commas, end = _projection_bounds(main_query)
    if start is None:
        return _fail(
            f"Statement {statement_index} lacks a valid SELECT clause; parse marked as unknown"
        )
    # The mask preserves offsets. Read actual expressions only from the redacted text.
    main_text = text[len(cleaned) - len(main_query) :]
    scalar_inputs = {}
    scalar_expressions = {}
    scalar_sources = {}
    inner_joins, inner_filters = [], []

    def parse_subquery(body, name, columns, role):
        inner = _parse_statement(
            replace(statement, redacted_sql=body),
            temp_map,
            view_columns=columns,
            cte=name,
            depth=depth + 1,
            catalog=catalog,
            visible_ctes=visible_ctes,
        )
        if inner.parse_status != "parsed" or name not in columns:
            return None
        direct_inputs.update(dict.fromkeys(inner.direct_inputs))
        used_ctes.update(inner.outer_ctes)
        cte_edges.extend(inner.cte_edges)
        diags.extend(inner.diagnostics)
        inner_joins.extend(inner.join_conditions)
        inner_filters.extend(inner.filter_predicates)
        record_scope(role, inner)
        return inner

    if cte == "@scalar":
        if commas:
            return _fail(f"Statement {statement_index} has a multi-column scalar subquery")
        explicit_target_cols = [cte]
    raw_items = []
    for stop in [*commas, end]:
        item = main_text[start:stop].strip()
        shape = main_query[start:stop]
        if "(" in shape and _SUBQUERY.search(shape):
            if depth >= 64:
                return _fail(
                    f"Statement {statement_index} exceeds the supported query nesting depth"
                )
            # Only the enclosing expression can bind outer aliases. Resolve each
            # scalar separately, then attach its proven dependencies by position.
            idx = len(raw_items)
            scalar_expressions[idx] = item
            parts, cursor, ordinal = [], 0, 0
            while sub := _SUBQUERY.search(shape, cursor):
                close = _subquery_end(shape, sub.end())
                body = main_text[start + sub.end() : start + close]
                role = ("scalar", idx, ordinal)
                ordinal += 1
                inner = parse_subquery(body, "@scalar", dict(view_columns or {}), role)
                if inner is None:
                    return _fail(f"Statement {statement_index} has an unsupported scalar subquery")
                scalar_sources.update(dict.fromkeys(inner.source_raw_refs))
                scalar_inputs.setdefault(idx, []).extend(inner.projections)
                parts.extend((main_text[start + cursor : start + sub.start()], "(NULL)"))
                cursor = close + 1
            parts.append(main_text[start + cursor : stop])
            item = "".join(parts).strip()
        if not raw_items:
            item = re.sub(r"^DISTINCT\s+", "", item, flags=re.IGNORECASE).strip()
        if not item:
            return _fail(f"Statement {statement_index} has an invalid or empty SELECT list")
        raw_items.append(item)
        start = stop + 1

    tail = main_query[end:]
    if tail and not tail[4:].strip():
        return _fail(f"Statement {statement_index} has empty FROM clause; marked unknown")
    # A derived table has a private projection scope. Mask its body so its
    # aliases cannot also bind directly to expressions in the outer SELECT.
    derived_inputs = []
    relation_commas = _from_commas(tail)
    if "(" in tail and _DERIVED_SOURCE.search(tail):
        if depth >= 64:
            return _fail(f"Statement {statement_index} exceeds the supported query nesting depth")
        view_columns = dict(view_columns or {})
        temp_map = temp_map.copy()
        cursor = 0
        while derived := _DERIVED_SOURCE.search(tail, cursor):
            if (
                tail[: derived.start()].count("(") != tail[: derived.start()].count(")")
                or (derived[0].startswith(",") and derived.start() not in relation_commas)
            ):
                cursor = derived.end()
                continue
            close = _subquery_end(tail, derived.end())
            alias = _DERIVED_ALIAS.match(tail, close + 1)
            name = f"@derived{depth}_{cursor}"
            body = main_text[end + derived.end() : end + close]
            role = ("derived", len(derived_inputs))
            inner = parse_subquery(body, name, view_columns, role)
            if inner is None:
                return _fail(f"Statement {statement_index} has an unsupported derived table")
            temp_map[name] = inner.source_raw_refs
            alias_name = alias[1] if alias and alias[1].upper() not in _SQL_KEYWORDS else None
            derived_inputs.append((derived.start(), name, alias_name))
            cursor = close + 1
            tail = tail[: derived.start()] + " " * (cursor - derived.start()) + tail[cursor:]
    if "(" in tail and _SUBQUERY.search(tail):
        if depth >= 64:
            return _fail(f"Statement {statement_index} exceeds the supported query nesting depth")
        cursor, ordinal = 0, 0
        while sub := _SUBQUERY.search(tail, cursor):
            close = _subquery_end(tail, sub.end())
            body = main_text[end + sub.end() : end + close]
            role = ("predicate", ordinal)
            ordinal += 1
            inner = parse_subquery(body, f"@pred{depth}_{ordinal}", dict(view_columns or {}), role)
            if inner is None:
                return _fail(f"Statement {statement_index} has an unsupported predicate subquery")
            scalar_sources.update(dict.fromkeys(inner.source_raw_refs))
            tail = (
                tail[: sub.start()]
                + "("
                + " " * (close - sub.start() - 1)
                + ")"
                + tail[close + 1 :]
            )
            cursor = close + 1
    for _, tbl_ref, alias in merge(derived_inputs, _table_references(tail, relation_commas)):
        _add_physical_source(tbl_ref, alias)
    alias_to_table.update(explicit_aliases)
    for alias_key, bound in alias_to_table.items():
        alias_bindings_out[alias_key] = (
            sorted(temp_map[bound]) if bound in temp_map else bound
        )
    through_view = view_columns and any(ref in view_columns for ref in logical_inputs)
    default_inputs = logical_inputs if through_view else sources
    default_source = next(iter(default_inputs)) if len(default_inputs) == 1 else None
    sources.update(scalar_sources)

    if (
        temporary_view
        and any(s.lower() == target_raw_ref.lower() for s in sources)
        and not (catalog and catalog.resolve(target_raw_ref).table_fqn)
    ):
        return _fail(f"Statement {statement_index} refers to its own temporary view")

    tail_text = main_text[end:]
    join_conditions = _predicates(
        r"\bON\s+(.+?)(?=\b(?:LEFT|RIGHT|INNER|OUTER|FULL|CROSS|JOIN|WHERE|GROUP|HAVING|ORDER|LIMIT)\b|$)",
        tail,
        tail_text,
    )
    filter_predicates = _predicates(
        r"\b(?:WHERE|HAVING)\s+(.+?)(?=\b(?:GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|UNION)\b|$)",
        tail,
        tail_text,
    )
    join_conditions.extend(inner_joins)
    filter_predicates.extend(inner_filters)
    all_projections: list[ColumnProjection] = []
    has_star = False
    outputs = {} if temporary_view or cte else None
    for idx, expr in enumerate(raw_items):
        explicit_col = explicit_target_cols[idx] if idx < len(explicit_target_cols) else None
        item_projs, item_star = _parse_projection_item(
            expr,
            explicit_target_col=explicit_col,
            alias_to_table=alias_to_table,
            default_source_table=default_source,
        )
        if item_star:
            has_star = True
            if through_view and outputs is None and len(raw_items) == 1 and prefix and catalog:
                non_additive_join = expr == "*" and bool(
                    re.search(r"\b(?:USING\s*\(|NATURAL\b|SEMI\b|ANTI\b)", tail, re.I)
                )
                refs = logical_inputs if expr == "*" else [alias_to_table.get(expr[:-2].lower())]
                positions = (
                    []
                    if non_additive_join
                    else _star_positions(refs, view_columns, temp_map, catalog)
                )
                if positions and first_word in {"INSERT", "WITH"}:
                    target = catalog.tables_by_fqn.get(catalog.resolve(target_raw_ref).table_fqn)
                    names = explicit_target_cols or _ordered_columns(target)
                    if len(names) == len(positions) and len(set(names)) == len(names):
                        for name, dependencies in zip(names, positions, strict=True):
                            for source, column in dependencies:
                                all_projections.append(
                                    ColumnProjection(name, source, column, expr, "parsed")
                                )
        if outputs is not None and item_projs:
            name = item_projs[0].target_column.lower()
            outputs[name] = outputs.get(name, 0) + 1
        if idx in scalar_inputs and item_projs:
            target = item_projs[0].target_column
            expression = scalar_expressions[idx]
            proven = [p for p in scalar_inputs[idx] if p.source_raw_ref and p.source_column]
            all_projections.extend(
                replace(p, target_column=target, expression_redacted=expression) for p in proven
            )
            item_projs = [
                replace(p, expression_redacted=expression)
                for p in item_projs if p.source_column or not proven
            ]
        if not through_view:
            all_projections.extend(item_projs)
            continue
        for item in item_projs:
            if item.source_raw_ref not in view_columns:
                all_projections.append(item)
                continue
            fields = view_columns[item.source_raw_ref]
            for source, column in fields.get(item.source_column, [(None, None)]):
                all_projections.append(
                    ColumnProjection(
                        item.target_column,
                        source,
                        column,
                        item.expression_redacted,
                        "parsed" if source and column else "unknown",
                    )
                )

    star_bound = has_star and len(raw_items) == 1 and bool(all_projections)
    if outputs is not None:
        mismatch = explicit_target_cols and (
            has_star or len(explicit_target_cols) != len(raw_items)
        )
        if mismatch or any(n > 1 for n in outputs.values()):
            all_projections = [
                replace(p, source_raw_ref=None, source_column=None, parse_status="unknown")
                if mismatch or outputs[p.target_column.lower()] > 1
                else p
                for p in all_projections
            ]
        if outer_columns is not None:
            fields = _ViewColumns()
            for p in all_projections:
                if p.source_raw_ref and p.source_column:
                    dependencies = fields.setdefault(p.target_column, [])
                    dependencies.append((p.source_raw_ref, p.source_column))
            fields.ordered = not has_star and len(fields) == len(raw_items)
            # A star can forward proven input bindings but cannot create new ones.
            if (
                has_star
                and len(raw_items) == 1
                and not explicit_target_cols
                and len(logical_inputs) == 1
            ):
                source = next(iter(logical_inputs))
                if raw_items == ["*"] or alias_to_table.get(raw_items[0][:-2].lower()) == source:
                    if source in view_columns:
                        fields = view_columns[source]
                    elif catalog and source not in temp_map:
                        table = catalog.tables_by_fqn.get(catalog.resolve(source).table_fqn)
                        if table:
                            for column in table.columns:
                                key = column["column_name"]
                                fields[key] = [(source, key)]
                            fields.ordered = bool(_ordered_columns(table))
                star_bound = bool(fields)
            outer_columns[cte or target_raw_ref.lower()] = fields

    if has_star and not star_bound:
        diags.append(
            {
                "code": "STAR_PROJECTION_COLUMN_UNKNOWN",
                "severity": "info",
                "statement_index": statement_index,
                "message": (
                    f"Statement {statement_index} uses SELECT *; table lineage recorded while "
                    "wildcard column mappings remain unknown without full physical expansion"
                ),
            }
        )

    return result(
        target=target_raw_ref,
        sources=sources,
        projections=all_projections,
        joins=join_conditions,
        filters=filter_predicates,
        has_star=has_star,
    )


def _parse_script(extracted, temp_views, catalog=None):
    """A SQL view becomes visible only after its own defining statement."""
    parsed, temporary, view_columns = [], set(), {}
    for statement in extracted:
        stmt = _parse_statement(statement, temp_views, temporary, view_columns, catalog=catalog)
        parsed.append(stmt)
        if stmt.statement_index in temporary and stmt.target_raw_ref:
            name = stmt.target_raw_ref.lower()
            temp_views[name] = stmt.source_raw_refs.copy()
            if stmt.parse_status != "parsed":
                view_columns[name] = {}
    return parsed, temporary


class SnapshotRefCatalog:
    """Lookup index over current project & current snapshot tables for safe reference resolution."""

    def __init__(self, tables: Sequence[ParsedZoneBTable]) -> None:
        self.known_fqns: set[str] = set()
        self.tables_by_fqn: dict[str, ParsedZoneBTable] = {}
        self.by_db_table: dict[str, list[str]] = {}
        self.by_short_name: dict[str, list[str]] = {}

        for tbl in tables:
            self.known_fqns.add(tbl.table_fqn)
            self.tables_by_fqn[tbl.table_fqn] = tbl
            db_tbl = f"{tbl.database_name}.{tbl.table_name}".lower()
            self.by_db_table.setdefault(db_tbl, []).append(tbl.table_fqn)
            self.by_short_name.setdefault(tbl.table_name.lower(), []).append(tbl.table_fqn)

    def resolve_for_task(self, raw_ref: str, diagnostics: list[dict]) -> TableRefResolution:
        ref = self.resolve(raw_ref)
        if ref.warning_code:
            diagnostics.append(_warning(ref.warning_code, ref.warning_message))
        return ref

    def resolve(self, raw_ref: str) -> TableRefResolution:
        """Strictly resolve raw table ref against snapshot without guessing on ambiguity."""
        cleaned = raw_ref.strip("`\"' ")
        parts = [p.strip() for p in cleaned.split(".") if p.strip()]

        def unavailable(
            code: str,
            message: str,
            *,
            status: str = "unresolved",
            normalized: str = cleaned,
            candidates: list[str] | None = None,
        ) -> TableRefResolution:
            return TableRefResolution(
                raw_ref=raw_ref,
                normalized_ref=normalized,
                table_fqn=None,
                status=status,
                jump_allowed=False,
                warning_code=code,
                warning_message=message,
                candidates=candidates or [],
            )

        if not parts:
            return unavailable("REF_UNRESOLVED", "Empty table reference cannot be resolved")
        if any("$" in p or "{" in p for p in parts):
            return unavailable(
                "REF_UNRESOLVED_VARIABLE",
                f"Reference '{cleaned}' contains unresolved variable placeholder; "
                "jump disabled and original reference preserved",
            )

        if len(parts) >= 3:
            fqn = ".".join(parts[:3])
            if fqn not in self.known_fqns:
                return unavailable(
                    "REF_OUT_OF_SNAPSHOT",
                    f"Table '{fqn}' is outside current project snapshot; "
                    "preserving raw reference without jump",
                    status="out_of_snapshot",
                    normalized=fqn,
                )
        else:
            short = len(parts) == 1
            index = self.by_short_name if short else self.by_db_table
            matches = sorted(set(index.get(".".join(parts).lower(), [])))
            if not matches:
                label = "Table" if short else "Reference"
                return unavailable(
                    "REF_UNRESOLVED",
                    f"{label} '{cleaned}' was not found in current project snapshot",
                )
            if len(matches) > 1:
                choices = ", ".join(matches)
                return unavailable(
                    "REF_CATALOG_AMBIGUOUS",
                    f"Short reference '{cleaned}' is ambiguous across ({choices}); "
                    "refusing candidate jump"
                    if short
                    else f"Reference '{cleaned}' matches multiple catalogs ({choices}); "
                    "cross-catalog jump is blocked to avoid table confusion",
                    status="ambiguous",
                    candidates=matches,
                )
            fqn = matches[0]
        return TableRefResolution.resolved(raw_ref, fqn)


def render_task_sql(task_id, version_id, statements):
    return "\n\n".join(
        f"-- [{s['source_system']}:{s['source_project_name']}] task={task_id} v{version_id} "
        f"({s['extractor']} L{s['start_line']}-L{s['end_line']} status={s['parse_status']})\n"
        f"{s['redacted_sql']}"
        for s in statements
    )


def _task_key(base: str, used: dict[str, int]) -> str:
    """Reserve every emitted key, including suffixes a real version might contain."""
    limit = 384  # ZoneBTaskSnapshot.task_identity_key
    if len(base) > limit:
        base = "long:" + _sha256_json(base)
    n = used.get(base, 0)
    while True:
        suffix = f"#dup{n}" if n else ""
        key = base[: limit - len(suffix)] + suffix
        n += 1
        if key not in used:
            used[key] = 1
            used[base] = n
            return key


def parse_zone_b_lineage(
    *,
    project_id: str,
    raw_task_rows: Sequence[dict[str, Any]],
    parsed_tables: Sequence[ParsedZoneBTable],
    include_lineage: bool = True,
    header_diagnostics: Sequence[dict[str, Any]] = (),
) -> ParsedZoneBLineageResult:
    """Parse DTB task metadata rows into immutable B2 lineage edges and redacted B3 SQL."""
    batch_diags: list[dict[str, Any]] = list(header_diagnostics)

    if not include_lineage:
        disabled_diag = {
            "code": "LINEAGE_COLLECTION_DISABLED",
            "severity": "info",
            "message": "DTB lineage collection is disabled for this batch (include_lineage=false)",
        }
        batch_diags.append(disabled_diag)
        bundles: dict[str, TableLineageBundle] = {}
        disabled_hash = _sha256_json({"version": _LINEAGE_HASH_VERSION, "disabled": True})
        for tbl in parsed_tables:
            b2_doc = {
                "layer": "zone_b_b2",
                "schema_version": 1,
                "lineage_collected": False,
                "table_fqn": tbl.table_fqn,
                "edges": [],
                "diagnostics": [disabled_diag],
            }
            bundles[tbl.table_fqn] = TableLineageBundle(
                table_fqn=tbl.table_fqn,
                lineage_collected=False,
                lineage_hash=disabled_hash,
                etl_ast_hash=None,
                raw_static_hash=_sha256_json({"table_fqn": tbl.table_fqn, "tasks": []}),
                b2_lineage_json=json.dumps(b2_doc, sort_keys=True, ensure_ascii=False, indent=2),
                b3_etl_sql="",
                statement_count=0,
                edge_count=0,
                has_cycle=False,
                diagnostics=[disabled_diag],
            )
        return ParsedZoneBLineageResult(
            tasks=[],
            edges=[],
            table_bundles=bundles,
            batch_diagnostics=batch_diags,
        )

    # Index Excel-declared output_task_id -> table_fqn (priority over task.output_table_name)
    catalog = SnapshotRefCatalog(parsed_tables)
    excel_fqns_by_task_id: dict[str, list[str]] = {}
    for tbl in parsed_tables:
        if tbl.output_task_id:
            excel_fqns_by_task_id.setdefault(tbl.output_task_id.strip(), []).append(tbl.table_fqn)

    # First pass: parse tasks independently without ever merging by task_name
    normalized_rows = _normalize_task_rows(raw_task_rows)

    # Detect same task_id with tied modified_time across multiple versions
    versions_by_task_id: dict[str, list[tuple[str, str]]] = {}
    for r in normalized_rows:
        tid_raw = str(r.get("task_id") or "").strip()
        if tid_raw:
            vid_raw = str(r.get("version_id") or "1").strip() or "1"
            mod_raw = str(r.get("modified_time") or "").strip()
            versions_by_task_id.setdefault(tid_raw, []).append((vid_raw, mod_raw))

    tied_task_ids: set[str] = set()
    for tid, pairs in versions_by_task_id.items():
        if len(pairs) > 1:
            distinct_vids = {v for v, _m in pairs}
            mods = {m for _v, m in pairs if m}
            if len(distinct_vids) > 1 and len(mods) <= 1:
                tied_task_ids.add(tid)

    tasks: list[ParsedTaskRecord] = []
    edges: list[LineageEdgeRecord] = []
    tasks_by_id: dict[str, list[ParsedTaskRecord]] = {}
    seen_identity_keys: dict[str, int] = {}

    # A task export can contain many versions of the same Spark script. Keep
    # only the last script in this batch. Identity, resolution and edges remain per row.
    @lru_cache(maxsize=1)
    def spark_script(src):
        bindings = {}
        statements = [
            _extract_statement(i, start, end, "spark", kind, sql)
            for i, (start, end, sql, kind) in enumerate(_spark_statements(src), 1)
        ]
        return statements, bindings, _parse_script(statements, bindings, catalog)

    for row_idx, r in enumerate(normalized_rows):
        source_sys = str(r.get("source_system") or "dtb").strip() or "dtb"
        source_proj = str(r.get("project_name") or "").strip()
        raw_tid = str(r.get("task_id") or "").strip()
        task_id = raw_tid or f"missing_{row_idx}"
        t_diags: list[dict[str, Any]] = []
        if not raw_tid:
            t_diags.append(
                _warning(
                    "TASK_ID_MISSING",
                    f"Task row {row_idx} is missing task_id; isolated under '{task_id}'",
                    row_index=row_idx,
                )
            )
        elif raw_tid in tied_task_ids:
            t_diags.append(
                _warning(
                    "TASK_VERSION_TIE",
                    f"Task '{raw_tid}' has multiple versions sharing the same modified_time; "
                    "preserving each version independently",
                    task_id=raw_tid,
                )
            )

        version_id = str(r.get("version_id") or "1").strip() or "1"
        base_identity = f"{source_sys}::{project_id}::{source_proj}::{task_id}::v{version_id}"
        task_identity_key = _task_key(base_identity, seen_identity_keys)

        task_name = str(r.get("task_name") or "").strip()
        if not task_name:
            t_diags.append(
                _warning("MISSING_TASK_COLUMNS", f"Task '{task_identity_key}' has empty task_name")
            )

        canonical_type, type_diag = canonicalize_task_type(r.get("task_type"))
        if type_diag is not None:
            t_diags.append(type_diag)

        task_src = str(r.get("task_src") or "")
        upstream_ids = parse_export_list(r.get("upstream_tasks"), task_ids=True)
        declared_out_raw = _optional_text(r.get("output_table_name"))
        modified_raw = _optional_text(r.get("modified_time"))
        schedule_cron = _optional_text(r.get("schedule_cron"))

        resolved_vars: dict[str, str] = {}
        unresolved_vars: list[str] = []
        temp_views: dict[str, list[str]] = {}
        extracted: list[ExtractedStatement] = []
        parsed_stmts, temporary = [], set()
        parse_status = "unknown"
        dialect = canonical_type

        if canonical_type == "spark":
            if not task_src.strip():
                t_diags.append(
                    _warning(
                        "SQL_PARSE_FAILED",
                        f"Spark task '{task_id}' has empty task_src; marked unknown",
                    )
                )
            else:
                extracted, bindings, (parsed_stmts, temporary) = spark_script(task_src)
                temp_views = {name: refs.copy() for name, refs in bindings.items()}
        elif canonical_type == "shell":
            extracted, resolved_vars, unresolved_vars, temp_views, sh_diags = _extract_shell(
                task_src
            )
            t_diags.extend(sh_diags)
            if not extracted:
                t_diags.append(
                    _warning(
                        "SHELL_NO_SQL_EXTRACTED",
                        f"Shell task '{task_id}' yielded no Livy/Beeline/MySQL SQL statements; "
                        "parse marked unknown",
                    )
                )
            else:
                parsed_stmts, temporary = _parse_script(extracted, temp_views, catalog)
                dialects = {s.dialect for s in extracted}
                dialect = next(iter(dialects)) if len(dialects) == 1 else "mixed"
        elif canonical_type == "merge_onself":
            merge_tbl, _, conf_diag = decode_merge_onself_conf(r.get("task_conf"))
            if conf_diag is not None:
                t_diags.append(conf_diag)
            elif merge_tbl:
                parse_status = "parsed"
                declared_out_raw = declared_out_raw or merge_tbl
                res = catalog.resolve_for_task(merge_tbl, t_diags)
                edges.append(_inferred_edge(task_identity_key, res, res))

        if parsed_stmts:
            for ps in parsed_stmts:
                t_diags.extend(d.copy() for d in ps.diagnostics)
            statuses = {ps.parse_status for ps in parsed_stmts}
            if statuses == {"parsed"} and not unresolved_vars:
                parse_status = "parsed"
            elif "parsed" in statuses:
                parse_status = "partial"

        # Resolve task output table with Excel output_task_id priority and ID-vs-FQN conflict check
        sql_target_refs = [
            ps.target_raw_ref
            for ps in parsed_stmts
            if ps.target_raw_ref and ps.statement_index not in temporary
        ]
        effective_out_raw = declared_out_raw or (sql_target_refs[-1] if sql_target_refs else None)

        excel_linked_fqns = excel_fqns_by_task_id.get(raw_tid, []) if raw_tid else []
        conflicts = []
        if len(excel_linked_fqns) == 1:
            origin = "output_task_id"
            out_fqn = excel_linked_fqns[0]
            if declared_out_raw:
                declared = catalog.resolve(declared_out_raw).table_fqn
                if declared and declared != out_fqn:
                    conflicts.append(
                        f"Task '{raw_tid}' output_task_id points to '{out_fqn}' but "
                        f"output_table_name resolves to '{declared}'; keeping raw "
                        "reference without wrong jump"
                    )
        elif declared_out_raw:
            origin = "output_table_name"
            out_fqn = catalog.resolve_for_task(declared_out_raw, t_diags).table_fqn
        else:
            origin = None
            out_fqn = catalog.resolve(sql_target_refs[-1]).table_fqn if sql_target_refs else None

        if origin and out_fqn:
            for raw_target in sql_target_refs:
                resolved = catalog.resolve(raw_target).table_fqn
                if resolved and resolved != out_fqn:
                    conflicts.append(
                        f"Task '{raw_tid}' {origin} '{out_fqn}' conflicts with SQL "
                        f"target '{resolved}'"
                    )
        if conflicts:
            t_diags.extend(_warning("REF_ID_FQN_CONFLICT", message) for message in conflicts)
            out_fqn = None

        # Emit SQL-derived B2 table & column edges from the exact same parsed statements feeding B3
        single_data_statement = (
            not sql_target_refs and sum(ps.is_data_statement for ps in parsed_stmts) == 1
        )
        for ps in parsed_stmts:
            if ps.parse_status != "parsed":
                continue
            tgt_raw = ps.target_raw_ref
            if not tgt_raw and single_data_statement and ps.is_data_statement:
                tgt_raw = declared_out_raw or out_fqn
            if not tgt_raw:
                continue
            if ps.statement_index in temporary:
                # Preserve source-table evidence without jumping to a physical namesake.
                tgt_res = _local_ref(tgt_raw, "temporary_view")
            elif conflicts:
                tgt_res = TableRefResolution(
                    raw_ref=tgt_raw,
                    normalized_ref=tgt_raw,
                    table_fqn=None,
                    status="conflict",
                    jump_allowed=False,
                    warning_code="REF_ID_FQN_CONFLICT",
                    warning_message=(
                        f"Target reference '{tgt_raw}' conflicts with task/table identity"
                    ),
                )
            elif out_fqn and ps.target_raw_ref is None:
                tgt_res = TableRefResolution.resolved(tgt_raw, out_fqn)
            else:
                tgt_res = catalog.resolve(tgt_raw)

            resolved_sources = {}
            for src_raw in ps.source_raw_refs:
                source = catalog.resolve_for_task(src_raw, t_diags)
                resolved_sources[src_raw] = source
                edges.append(_inferred_edge(task_identity_key, source, tgt_res, ps))

            for raw, role, name in ps.cte_edges:
                source = catalog.resolve(raw) if role == "physical" else _local_ref(raw, role)
                edges.append(_inferred_edge(task_identity_key, source, _local_ref(name, "cte"), ps))
            for raw, role in ps.direct_inputs:
                if role != "physical":
                    source = _local_ref(raw, role)
                    edges.append(_inferred_edge(task_identity_key, source, tgt_res, ps))

            for proj in ps.projections:
                if proj.source_raw_ref and proj.source_column:
                    source = resolved_sources.get(proj.source_raw_ref) or catalog.resolve(
                        proj.source_raw_ref
                    )
                    edges.append(_inferred_edge(task_identity_key, source, tgt_res, ps, proj))

        b3_stmt_dicts = [
            {
                "task_identity_key": task_identity_key,
                "task_id": task_id,
                "version_id": version_id,
                "task_name": task_name,
                "source_system": source_sys,
                "source_project_name": source_proj,
                "statement_index": ps.statement_index,
                "start_line": ps.start_line,
                "end_line": ps.end_line,
                "dialect": ps.dialect,
                "extractor": ps.extractor,
                "parse_status": ps.parse_status,
                "target_raw_ref": ps.target_raw_ref,
                "source_raw_refs": ps.source_raw_refs.copy(),
                "macros": ps.macros.copy(),
                "filter_predicates": ps.filter_predicates.copy(),
                "join_conditions": ps.join_conditions.copy(),
                "ast_hash": ps.ast_hash,
                "can_prove_synonym": ps.can_prove_synonym,
                "can_prove_online_join": ps.can_prove_online_join,
                "redacted_sql": ps.redacted_sql,
            }
            for ps in parsed_stmts
        ]
        b3_redacted_sql = render_task_sql(task_id, version_id, b3_stmt_dicts)

        # Statement extraction strips delimiters and whitespace. Reuse its
        # redaction only when the complete original script is byte-identical.
        redacted_src = (
            extracted[0].redacted_sql
            if len(extracted) == 1 and extracted[0].raw_sql == task_src
            else redact_sql_and_extract_literals(task_src)[0]
        )
        raw_static_hash = _sha256_json(
            {
                "task_identity_key": task_identity_key,
                "task_type": canonical_type,
                "task_src_redacted": redacted_src,
                "task_conf": str(r.get("task_conf") or ""),
                "upstream_tasks": upstream_ids,
                "output_table_name": declared_out_raw,
            }
        )
        task_ast_hash = (
            _sha256_json([ps.ast_hash for ps in parsed_stmts])
            if parsed_stmts and all(ps.ast_hash is not None for ps in parsed_stmts)
            else None
        )

        record = ParsedTaskRecord(
            task_identity_key=task_identity_key,
            source_system=source_sys,
            source_project_name=source_proj,
            task_id=task_id,
            version_id=version_id,
            task_name=task_name,
            task_type=canonical_type,
            dialect=dialect,
            parse_status=parse_status,
            output_table_raw=effective_out_raw,
            output_table_fqn=out_fqn,
            upstream_task_ids=upstream_ids,
            resolved_variables=resolved_vars,
            unresolved_variables=unresolved_vars,
            temp_views=temp_views,
            b3_statements=b3_stmt_dicts,
            b3_redacted_sql=b3_redacted_sql,
            diagnostics=unique_diagnostics(t_diags),
            raw_static_hash=raw_static_hash,
            etl_ast_hash=task_ast_hash,
            modified_time_raw=modified_raw,
            schedule_cron=schedule_cron,
        )
        tasks.append(record)
        if raw_tid:
            tasks_by_id.setdefault(raw_tid, []).append(record)

    # Second pass: resolve declared schedule upstream_tasks -> table edges
    for t in tasks:
        tgt_raw = t.output_table_raw or ""
        tgt_fqn = t.output_table_fqn
        tgt_status = "resolved" if tgt_fqn else "unresolved"
        for up_tid in t.upstream_task_ids:
            if upstream := tasks_by_id.get(up_tid):
                sources = [(u.output_table_fqn, u.output_table_raw) for u in upstream]
                warning = f"Upstream task '{up_tid}' output table could not be resolved"
            else:
                listed = excel_fqns_by_task_id.get(up_tid, [])
                sources = [(listed[0] if len(listed) == 1 else None, None)]
                warning = f"Upstream task_id '{up_tid}' has no resolvable output table"
            for src_fqn, raw in sources:
                edges.append(
                    LineageEdgeRecord(
                        task_identity_key=t.task_identity_key,
                        edge_level="table",
                        evidence_source="declared_schedule",
                        source_raw_ref=src_fqn or raw or f"task:{up_tid}",
                        source_table_fqn=src_fqn,
                        source_column=None,
                        target_raw_ref=tgt_fqn or tgt_raw or f"task:{t.task_id}",
                        target_table_fqn=tgt_fqn,
                        target_column=None,
                        expression_redacted=None,
                        parse_status="parsed",
                        source_resolution_status="resolved" if src_fqn else "unresolved",
                        target_resolution_status=tgt_status,
                        resolution_warning=None if src_fqn else warning,
                        statement_index=None,
                    )
                )

    # Build deterministic per-table B2 & B3 bundles
    tasks_by_key = {t.task_identity_key: t for t in tasks}
    outputs = defaultdict(set)
    for task in tasks:
        outputs[task.output_table_fqn].add(task.task_identity_key)
        for fqn in excel_fqns_by_task_id.get(task.task_id, ()):
            outputs[fqn].add(task.task_identity_key)
    incident = defaultdict(list)
    for edge in edges:
        incident[edge.target_table_fqn].append(edge)
        if edge.source_table_fqn != edge.target_table_fqn:
            incident[edge.source_table_fqn].append(edge)
    table_bundles: dict[str, TableLineageBundle] = {}
    for tbl in parsed_tables:
        fqn = tbl.table_fqn
        rel_edges = incident.get(fqn, ())
        rel_task_keys = outputs[fqn] | {
            e.task_identity_key for e in rel_edges if e.task_identity_key
        }
        rel_tasks = [tasks_by_key[k] for k in sorted(rel_task_keys) if k in tasks_by_key]

        tbl_diags = unique_diagnostics(d for t in rel_tasks for d in t.diagnostics)
        b3_blocks = [t.b3_redacted_sql for t in rel_tasks if t.b3_redacted_sql]
        b3_sql_text = "\n\n".join(b3_blocks)
        stmt_cnt = sum(len(t.b3_statements) for t in rel_tasks)

        edge_dicts = [
            dict(
                task_identity_key=e.task_identity_key,
                source_kind=e.source_kind,
                target_kind=e.target_kind,
                **edge_fields(e),
            )
            for e in rel_edges
        ]
        has_self_or_local_cycle = any(
            e.source_table_fqn == e.target_table_fqn == fqn for e in rel_edges
        )
        b2_doc = {
            "layer": "zone_b_b2",
            "schema_version": 1,
            "lineage_collected": True,
            "table_fqn": fqn,
            "tasks": [
                {
                    "task_identity_key": t.task_identity_key,
                    "source_system": t.source_system,
                    "source_project_name": t.source_project_name,
                    "task_id": t.task_id,
                    "version_id": t.version_id,
                    "task_name": t.task_name,
                    "task_type": t.task_type,
                    "dialect": t.dialect,
                    "parse_status": t.parse_status,
                    "etl_ast_hash": t.etl_ast_hash,
                    "schedule_cron": t.schedule_cron,
                }
                for t in rel_tasks
            ],
            "edges": edge_dicts,
            "diagnostics": tbl_diags,
        }
        lineage_hash = _sha256_json({"version": _LINEAGE_HASH_VERSION, "edges": edge_dicts})
        raw_static_hash = _sha256_json(
            {"table_fqn": fqn, "task_hashes": [t.raw_static_hash for t in rel_tasks]}
        )
        ast_hashes = [t.etl_ast_hash for t in rel_tasks]
        tbl_ast_hash = (
            _sha256_json(ast_hashes)
            if rel_tasks and all(h is not None for h in ast_hashes)
            else None
        )
        table_bundles[fqn] = TableLineageBundle(
            table_fqn=fqn,
            lineage_collected=True,
            lineage_hash=lineage_hash,
            etl_ast_hash=tbl_ast_hash,
            raw_static_hash=raw_static_hash,
            b2_lineage_json=json.dumps(b2_doc, sort_keys=True, ensure_ascii=False, indent=2),
            b3_etl_sql=b3_sql_text,
            statement_count=stmt_cnt,
            edge_count=len(edge_dicts),
            has_cycle=has_self_or_local_cycle,
            diagnostics=tbl_diags,
        )

    return ParsedZoneBLineageResult(
        tasks=tasks,
        edges=edges,
        table_bundles=table_bundles,
        batch_diagnostics=batch_diags,
    )


def _mark_visible_cycles(edges: list[dict[str, Any]]) -> list[list[str]]:
    """Mark all edges within strongly connected components of the visible graph.

    The breadth-first hop limit selects the graph. A separate iterative DFS records
    closed witness paths and finish order for Kosaraju's reverse traversal.
    """
    if len(edges) < 2:
        if edges and edges[0]["is_cycle_edge"]:
            return [[edges[0]["source_node_id"], edges[0]["target_node_id"]]]
        return []
    outgoing = defaultdict(set)
    for edge in edges:
        outgoing[edge["source_node_id"]].add(edge["target_node_id"])

    cycles: list[list[str]] = []
    finished: list[str] = []
    seen: set[str] = set()
    for root in sorted(outgoing):
        if root in seen:
            continue
        seen.add(root)
        path = [root]
        active = {root: 0}
        stack = [iter(sorted(outgoing[root]))]
        while stack:
            node = next(stack[-1], None)
            if node is None:
                stack.pop()
                finished.append(path.pop())
                del active[finished[-1]]
            elif node in active:
                cycles.append([*path[active[node] :], node])
            elif node not in seen:
                seen.add(node)
                active[node] = len(path)
                path.append(node)
                stack.append(iter(sorted(outgoing.get(node, set()))))

    # A DAG has no DFS back edge, so it needs no reverse traversal.
    if not cycles:
        return []
    incoming = defaultdict(set)
    for src, targets in outgoing.items():
        for dst in targets:
            incoming[dst].add(src)
    component: dict[str, str] = {}
    for root in reversed(finished):
        if root in component:
            continue
        component[root] = root
        pending = [root]
        while pending:
            for node in incoming.get(pending.pop(), set()):
                if node not in component:
                    component[node] = root
                    pending.append(node)
    for edge in edges:
        edge["is_cycle_edge"] = (
            component[edge["source_node_id"]] == component[edge["target_node_id"]]
        )
    return cycles


def build_lineage_graph_view(
    *,
    root_table_fqn: str,
    root_column: str | None,
    direction: str,
    hops: int,
    edges: Sequence[dict[str, Any]],
    tasks_by_key: dict[str, dict[str, Any]],
    tables_by_fqn: dict[str, dict[str, Any]],
    root_output_task_id: str | None = None,
) -> dict[str, Any]:
    """Traverse deduplicated 1..5 hop upstream/downstream graph with cycle & warning flags."""
    want_column = bool(root_column and root_column.strip())
    norm_col = root_column.strip() if want_column and root_column else None

    def _node_key(table_fqn: str | None, raw_ref: str, col: str | None) -> str:
        base = table_fqn or f"raw::{raw_ref}"
        return f"{base}::{col}" if col else base

    def _make_node(
        table_fqn: str | None,
        raw_ref: str,
        col: str | None,
        depth: int,
        warn: str | None,
        res_status: str,
    ) -> dict[str, Any]:
        tbl_meta = tables_by_fqn.get(table_fqn) if table_fqn else None
        is_resolved = bool(table_fqn and tbl_meta is not None)
        jump_allowed = is_resolved and res_status == "resolved"
        if not is_resolved and not warn:
            warn = f"Reference '{raw_ref}' is not in current project snapshot; jump disabled"
        return {
            "node_id": _node_key(table_fqn, raw_ref, col),
            "display_name": (
                f"{table_fqn}.{col}" if (table_fqn and col) else (table_fqn or raw_ref)
            ),
            "table_fqn": table_fqn,
            "raw_ref": raw_ref,
            "column_name": col,
            "table_layer": tbl_meta.get("table_layer", "") if tbl_meta else "",
            "query_policy": tbl_meta.get("query_policy", "lineage_only") if tbl_meta else "unknown",
            "hop_distance": depth,
            "jump_status": res_status or ("resolved" if is_resolved else "unresolved"),
            "jump_allowed": jump_allowed,
            "jump_warning": warn,
        }

    root_id = _node_key(root_table_fqn, root_table_fqn, norm_col)
    nodes_map: dict[str, dict[str, Any]] = {
        root_id: _make_node(root_table_fqn, root_table_fqn, norm_col, 0, None, "resolved")
    }
    edges_map: dict[tuple[str, str, str, str, str, int | None], dict[str, Any]] = {}
    relevant_task_keys: set[str] = set()

    level = "column" if want_column else "table"
    dirs_to_walk = ["upstream", "downstream"] if direction == "both" else [direction]
    for walk_dir in dirs_to_walk:
        side = "target" if walk_dir == "upstream" else "source"
        fqn_key, raw_key, col_key = side + "_table_fqn", side + "_raw_ref", side + "_column"
        # Keep input order within each endpoint. Unresolved nodes match raw
        # references only, never the table-level fallback for unknown columns.
        by_table = defaultdict(list)
        by_raw = defaultdict(list)
        fallbacks = defaultdict(list)
        for pos, edge in enumerate(edges):
            if hops == 1 and edge.get(fqn_key) != root_table_fqn:
                continue
            if internal_endpoint(edge, "source") or internal_endpoint(edge, "target"):
                continue
            if edge.get("edge_level") == level:
                col = edge.get(col_key) if want_column else None
                entry = (pos, edge)
                by_table[edge.get(fqn_key), col].append(entry)
                if hops > 1:
                    by_raw[edge.get(raw_key), col].append(entry)
            elif (
                want_column
                and edge.get("edge_level") == "table"
                and (
                    edge.get("parse_status") == "unknown"
                    or edge.get("evidence_source") == "merge_onself"
                )
            ):
                fallbacks[edge.get(fqn_key)].append((pos, edge))
        queue: deque[tuple[str | None, str, str | None, int]] = deque(
            [(root_table_fqn, root_table_fqn, norm_col, 0)]
        )
        best_depth: dict[str, int] = {root_id: 0}
        while queue:
            cur_tbl, cur_raw, cur_col, depth = queue.popleft()
            if depth >= hops:
                continue
            if cur_tbl is None:
                adjacent = by_raw.get((cur_raw, cur_col), ())
            else:
                adjacent = by_table.get((cur_tbl, cur_col), ())
                # Each fallback leads to the same table regardless of column.
                # Its first BFS visit is the shallowest. Merge by input position.
                if extra := fallbacks.pop(cur_tbl, None):
                    adjacent = merge(adjacent, extra)
            for _, e in adjacent:
                src_tbl = e.get("source_table_fqn")
                src_raw = e.get("source_raw_ref") or ""
                src_col = e.get("source_column") if e.get("edge_level") == "column" else None
                tgt_tbl = e.get("target_table_fqn")
                tgt_raw = e.get("target_raw_ref") or ""
                tgt_col = e.get("target_column") if e.get("edge_level") == "column" else None

                src_id = _node_key(src_tbl, src_raw, src_col)
                tgt_id = _node_key(tgt_tbl, tgt_raw, tgt_col)
                ekey = (
                    src_id,
                    tgt_id,
                    str(e.get("evidence_source") or ""),
                    str(e.get("edge_level") or ""),
                    str(e.get("task_identity_key") or ""),
                    e.get("statement_index"),
                )
                if e.get("task_identity_key"):
                    relevant_task_keys.add(str(e["task_identity_key"]))

                if src_id not in nodes_map:
                    nodes_map[src_id] = _make_node(
                        src_tbl,
                        src_raw,
                        src_col,
                        depth + 1 if walk_dir == "upstream" else depth,
                        e.get("resolution_warning"),
                        str(e.get("source_resolution_status") or "unresolved"),
                    )
                if tgt_id not in nodes_map:
                    nodes_map[tgt_id] = _make_node(
                        tgt_tbl,
                        tgt_raw,
                        tgt_col,
                        depth + 1 if walk_dir == "downstream" else depth,
                        e.get("resolution_warning"),
                        str(e.get("target_resolution_status") or "unresolved"),
                    )

                if ekey not in edges_map:
                    edges_map[ekey] = {
                        "edge_id": e.get("edge_id") or _sha256_json(ekey)[:16],
                        "source_node_id": src_id,
                        "target_node_id": tgt_id,
                        "edge_level": e.get("edge_level"),
                        "evidence_source": e.get("evidence_source"),
                        "source_raw_ref": src_raw,
                        "source_table_fqn": src_tbl,
                        "source_column": src_col,
                        "target_raw_ref": tgt_raw,
                        "target_table_fqn": tgt_tbl,
                        "target_column": tgt_col,
                        "expression_redacted": e.get("expression_redacted"),
                        "parse_status": e.get("parse_status"),
                        "resolution_warning": e.get("resolution_warning"),
                        "task_identity_key": e.get("task_identity_key"),
                        "statement_index": e.get("statement_index"),
                        "is_cycle_edge": src_id == tgt_id,
                        "proves_join_key_uniqueness": False,
                        "proves_synonym_field": False,
                        "proves_online_join": False,
                    }

                if depth + 1 >= hops:
                    continue
                nxt_id = src_id if walk_dir == "upstream" else tgt_id
                nxt_tbl = src_tbl if walk_dir == "upstream" else tgt_tbl
                nxt_raw = src_raw if walk_dir == "upstream" else tgt_raw
                nxt_col = src_col if walk_dir == "upstream" else tgt_col

                prev_d = best_depth.get(nxt_id)
                if prev_d is None or depth + 1 < prev_d:
                    best_depth[nxt_id] = depth + 1
                    queue.append((nxt_tbl, nxt_raw, nxt_col, depth + 1))

    # Also include tasks directly outputting root_table_fqn or declared by root's output_task_id
    for t_key, t_info in tasks_by_key.items():
        if t_info.get("output_table_fqn") == root_table_fqn or (
            root_output_task_id and t_info.get("task_id") == root_output_task_id.strip()
        ):
            relevant_task_keys.add(t_key)

    selected_tasks = sorted(
        [tasks_by_key[k] for k in relevant_task_keys if k in tasks_by_key],
        key=lambda t: str(t.get("task_identity_key")),
    )
    b3_statements = [
        s for t in selected_tasks for s in t.get("b3_statements", []) if isinstance(s, dict)
    ]
    diags = unique_diagnostics(
        d for t in selected_tasks for d in t.get("diagnostics", []) if isinstance(d, dict)
    )

    # Sort deterministically
    nodes_out = sorted(nodes_map.values(), key=lambda x: (x["hop_distance"], x["node_id"]))
    edges_out = sorted(
        edges_map.values(),
        key=lambda x: (
            x["source_node_id"],
            x["target_node_id"],
            x["evidence_source"],
            x["task_identity_key"] or "",
            x["statement_index"] or 0,
        ),
    )

    cycle_paths = _mark_visible_cycles(edges_out)
    return {
        "nodes": nodes_out,
        "edges": edges_out,
        "tasks": selected_tasks,
        "b3_statements": b3_statements,
        "diagnostics": diags,
        "has_cycle": bool(cycle_paths),
        "cycles": cycle_paths,
    }
