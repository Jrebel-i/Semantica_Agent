"""Pure static B2 lineage & B3 redacted ETL SQL parser, resolver, and graph builder.

SECURITY INVARIANT: This module performs static text analysis only. It NEVER imports
`subprocess`, `os.system`, `eval`, or `exec`, and NEVER executes any exported task scripts
or DDL/DML statements.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from semantica_agent.modules.warehouse.parser import ParsedZoneBTable

_TASK_HEADER_ALIASES: dict[str, str] = {
    "source_system": "source_system",
    "source": "source_system",
    "project_id": "project_id",
    "project_name": "project_name",
    "task_id": "task_id",
    "id": "task_id",
    "version_id": "version_id",
    "version": "version_id",
    "task_name": "task_name",
    "name": "task_name",
    "task_type": "task_type",
    "type": "task_type",
    "task_src": "task_src",
    "script": "task_src",
    "sql": "task_src",
    "task_conf": "task_conf",
    "conf": "task_conf",
    "upstream_tasks": "upstream_tasks",
    "upstream_task_ids": "upstream_tasks",
    "output_table_name": "output_table_name",
    "target_table": "output_table_name",
    "modified_time": "modified_time",
    "schedule_cron": "schedule_cron",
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
_SQL_LITERAL_RE = re.compile(r"""(?:'(?:''|\\.|[^'\\])*'|"(?:""|\\.|[^"\\])*")""")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_CN_PHONE_RE = re.compile(r"^1[3-9]\d{9}$")
_CN_IDCARD_RE = re.compile(r"^\d{17}[0-9Xx]$")
_LONG_DIGITS_RE = re.compile(r"^\d{12,}$")

_VAR_ASSIGN_RE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+?)\s*$")
_DOLLAR_BRACE_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_.:-]*)\}")
_DOLLAR_SIMPLE_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")
_CMD_SUBST_RE = re.compile(r"\$\([^)]*\)|`[^`]*`")
_MACRO_RE = re.compile(r"(\$\{[A-Za-z_][A-Za-z0-9_.:-]*\}|\$[A-Za-z_][A-Za-z0-9_]*|\{\{[^}]+\}\})")
_SET_MACRO_RE = re.compile(r"(?im)^\s*SET\s+([A-Za-z0-9_.]+)\s*=\s*([^;\n]+)")

_DBTABLE_OPT_RE = re.compile(
    r"""option\(\s*["']dbtable["']\s*,\s*["']([^"']+)["']\s*\)""",
    re.IGNORECASE,
)
_SPARK_READ_TABLE_RE = re.compile(
    r"""spark\.(?:read\.)?table\(\s*["']([^"']+)["']\s*\)""",
    re.IGNORECASE,
)
_TEMP_VIEW_CALL_RE = re.compile(
    r"""create(?:OrReplace)?(?:Global)?TempView\(\s*["']([^"']+)["']\s*\)""",
    re.IGNORECASE,
)
_CREATE_TEMP_VIEW_SQL_RE = re.compile(
    r"""CREATE\s+(?:OR\s+REPLACE\s+)?(?:GLOBAL\s+)?TEMP(?:ORARY)?\s+VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_`."']+)\s+AS\s+(.+)$""",
    re.IGNORECASE | re.DOTALL,
)

_LIVY_START_RE = re.compile(r"""submit_sql_and_wait\s*(?:\(\s*)?""", re.IGNORECASE)
_BEELINE_RE = re.compile(r"""^\s*beeline\b(.*)$""", re.IGNORECASE)
_MYSQL_RE = re.compile(r"""^\s*mysql\b(.*)$""", re.IGNORECASE)
_HEREDOC_START_RE = re.compile(r"""<<-?\s*['"]?([A-Za-z_][A-Za-z0-9_]*)['"]?""")
_EXEC_FLAG_DOUBLE_RE = re.compile(r"""(?:-e|--execute(?:=|\s+))\s*"((?:\\.|[^"\\])*)" """, re.X)
_EXEC_FLAG_SINGLE_RE = re.compile(r"""(?:-e|--execute(?:=|\s+))\s*'([^']*)'""")

_CTE_HEAD_RE = re.compile(r"^\s*WITH\s+", re.IGNORECASE)
_INSERT_TGT_RE = re.compile(
    r"^\s*INSERT\s+(?:OVERWRITE|INTO)\s+(?:TABLE\s+)?([a-zA-Z0-9_$.`]+)"
    r"(?:\s*\(([^)]+)\))?(?:\s+PARTITION\s*\([^)]+\))?\s+(WITH\b|SELECT\b)",
    re.IGNORECASE | re.DOTALL,
)
_CREATE_TGT_RE = re.compile(
    r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:EXTERNAL\s+|TEMP(?:ORARY)?\s+)?(?:TABLE|VIEW)\s+"
    r"(?:IF\s+NOT\s+EXISTS\s+)?([a-zA-Z0-9_$.`]+)\s*(?:\([^)]*\))?\s*AS\s+(WITH\b|SELECT\b)",
    re.IGNORECASE | re.DOTALL,
)
_MERGE_RE = re.compile(
    r"^\s*MERGE\s+INTO\s+([a-zA-Z0-9_$.`]+)(?:\s+(?:AS\s+)?[a-zA-Z0-9_`]+)?\s+"
    r"USING\s+(?:\((.+)\)|([a-zA-Z0-9_$.`]+))(?:\s+(?:AS\s+)?([a-zA-Z0-9_`]+))?\s+ON\s+(.+?)"
    r"(?:\s+WHEN\s+|$)",
    re.IGNORECASE | re.DOTALL,
)
_FROM_JOIN_RE = re.compile(
    r"\b(FROM|JOIN)\s+([a-zA-Z0-9_$.`${}-]+)(?:\s+(?:AS\s+)?"
    r"(?!(?:JOIN|LEFT|RIGHT|FULL|CROSS|INNER|OUTER|WHERE|ON|USING|UNION|GROUP|ORDER|LIMIT)\b)"
    r"([a-zA-Z_][a-zA-Z0-9_]*))?",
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
    status: str  # resolved | unresolved | ambiguous | conflict | out_of_snapshot
    jump_allowed: bool
    warning_code: str | None
    warning_message: str | None
    candidates: list[str] = field(default_factory=list)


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
    s = val.strip()
    if not s:
        return False
    if _EMAIL_RE.fullmatch(s) or _CN_PHONE_RE.fullmatch(s) or _CN_IDCARD_RE.fullmatch(s):
        return True
    if _LONG_DIGITS_RE.fullmatch(s) or _SECRET_TOKEN_RE.fullmatch(s):
        return True
    return False


def redact_sql_and_extract_literals(sql: str) -> tuple[str, int]:
    """Redact credentials and PII inside SQL while keeping deterministic `<REDACTED:sha8>` tags."""
    count = 0

    def _kv_sub(match: re.Match[str]) -> str:
        nonlocal count
        key = match.group(1)
        sep = match.group(2)
        if match.group(3) is not None:
            raw = match.group(3)
            count += 1
            return f"{key}{sep}'{_redact_token(raw)}'"
        if match.group(4) is not None:
            raw = match.group(4)
            count += 1
            return f'{key}{sep}"{_redact_token(raw)}"'
        raw = match.group(5) or ""
        count += 1
        return f"{key}{sep}{_redact_token(raw)}"

    def _bearer_sub(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return f"Bearer {_redact_token(match.group(1))}"

    def _token_sub(match: re.Match[str]) -> str:
        nonlocal count
        count += 1
        return _redact_token(match.group(0))

    def _lit_sub(match: re.Match[str]) -> str:
        nonlocal count
        inner = match[0][1:-1]
        if inner.startswith("<REDACTED:") and inner.endswith(">"):
            return match.group(0)
        if _is_sensitive_literal(inner):
            count += 1
            return f"{match[0][0]}{_redact_token(inner)}{match[0][-1]}"
        return match.group(0)

    # Match the complete authorization scheme before the key/value rule consumes "Bearer".
    out = _BEARER_RE.sub(_bearer_sub, sql)
    out = _SECRET_KV_RE.sub(_kv_sub, out)
    out = _SECRET_TOKEN_RE.sub(_token_sub, out)
    out = _SQL_LITERAL_RE.sub(_lit_sub, out)
    return out, count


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
            {
                "code": "MISSING_TASK_COLUMNS",
                "severity": "warning",
                "message": (f"Task export missing required columns: {', '.join(required_missing)}"),
            }
        )

    mapped: list[dict[str, Any]] = []
    for row_idx, row in enumerate(rows):
        row_seq = list(row)
        if len(row_seq) < len(norm_headers):
            diagnostics.append(
                {
                    "code": "SHORT_ROW_DETECTED",
                    "severity": "warning",
                    "row_index": row_idx,
                    "message": (
                        f"Task row {row_idx} has {len(row_seq)} values for {len(norm_headers)} "
                        "headers; missing trailing columns kept unset"
                    ),
                }
            )
        obj: dict[str, Any] = {}
        for idx, hdr in enumerate(norm_headers):
            if idx < len(row_seq):
                obj[hdr] = row_seq[idx]
        mapped.append(obj)
    return mapped, diagnostics


def decode_tasks_json_bytes(raw_bytes: bytes) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Decode UTF-8 BOM compatible DTB task export JSON into normalized row dicts."""
    text = raw_bytes.decode("utf-8-sig")
    payload = json.loads(text)
    if isinstance(payload, list):
        rows = [
            {_canonical_task_header(k): v for k, v in item.items()}
            for item in payload
            if isinstance(item, dict)
        ]
        return rows, []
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
            normalized_rows = [
                {_canonical_task_header(k): v for k, v in item.items()}
                for item in raw_rows
                if isinstance(item, dict)
            ]
            _, col_diags = map_task_rows_by_headers(col_names, [])
            return normalized_rows, col_diags
        return map_task_rows_by_headers(col_names, raw_rows)
    if isinstance(raw_rows, list):
        return [
            {_canonical_task_header(k): v for k, v in item.items()}
            for item in raw_rows
            if isinstance(item, dict)
        ], []
    return [], []


def canonicalize_task_type(raw_type: object) -> tuple[str, dict[str, Any] | None]:
    """Normalize DTB task types (`1/shell`, `2/merge_onself`, `3/spark`) cleanly."""
    if raw_type is None or str(raw_type).strip() == "":
        return "unknown", {
            "code": "UNKNOWN_TASK_TYPE",
            "severity": "warning",
            "message": "Task has missing task_type; marked as unknown",
        }
    text = str(raw_type).strip().lower()
    if text in {"1", "shell", "bash", "sh"}:
        return "shell", None
    if text in {"2", "merge_onself", "merge onself", "merge-onself"}:
        return "merge_onself", None
    if text in {"3", "spark", "spark sql", "spark_sql", "spark-sql"}:
        return "spark", None
    return "unknown", {
        "code": "UNKNOWN_TASK_TYPE",
        "severity": "warning",
        "message": f"Unsupported task_type '{raw_type}'; marked as unknown without executing",
    }


def _parse_upstream_ids(raw: object) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, list):
        return [str(x).strip() for x in raw if str(x).strip()]
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return [str(int(raw))]
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not cleaned:
            return []
        if cleaned.startswith("["):
            try:
                loaded = json.loads(cleaned)
                if isinstance(loaded, list):
                    return [str(x).strip() for x in loaded if str(x).strip()]
            except json.JSONDecodeError:
                pass
        return [part.strip() for part in cleaned.split(",") if part.strip()]
    return []


def decode_merge_onself_conf(
    raw_conf: object,
) -> tuple[str | None, dict[str, Any] | None, dict[str, Any] | None]:
    """Decode potentially multi-encoded (up to 4 JSON string layers) `task_conf`."""
    if raw_conf is None or (isinstance(raw_conf, str) and not raw_conf.strip()):
        return (
            None,
            None,
            {
                "code": "TASK_CONF_PARSE_FAILED",
                "severity": "warning",
                "message": "Merge-onself task_conf is empty; parse marked as unknown",
            },
        )
    current: Any = raw_conf
    layers = 0
    while isinstance(current, str) and layers < 4:
        try:
            current = json.loads(current)
            layers += 1
        except json.JSONDecodeError:
            return (
                None,
                None,
                {
                    "code": "TASK_CONF_PARSE_FAILED",
                    "severity": "warning",
                    "message": "Merge-onself task_conf contains malformed JSON; marked as unknown",
                },
            )
    if not isinstance(current, dict):
        return (
            None,
            None,
            {
                "code": "TASK_CONF_PARSE_FAILED",
                "severity": "warning",
                "message": (
                    "Merge-onself task_conf did not decode to a JSON object within 4 layers; "
                    "marked as unknown"
                ),
            },
        )

    params = current.get("params") if isinstance(current.get("params"), dict) else {}
    raw_table = params.get("table") or current.get("table")
    if not isinstance(raw_table, str) or not raw_table.strip():
        return (
            None,
            current,
            {
                "code": "TASK_CONF_MISSING_TABLE",
                "severity": "warning",
                "message": "Merge-onself task_conf lacks params.table or top-level table",
            },
        )
    table_ref = raw_table.strip()
    dot_parts = [p for p in table_ref.split(".") if p]
    if len(dot_parts) == 1:
        cat = str(params.get("catalog") or current.get("catalog") or "").strip()
        db = str(params.get("database") or current.get("database") or "").strip()
        if cat and db:
            table_ref = f"{cat}.{db}.{table_ref}"
        elif db:
            table_ref = f"{db}.{table_ref}"
    elif len(dot_parts) == 2:
        cat = str(params.get("catalog") or current.get("catalog") or "").strip()
        if cat:
            table_ref = f"{cat}.{table_ref}"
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
    if depth >= 10:
        return text, [], False
    unresolved: list[str] = []
    has_cmd_subst = False

    for cmd_m in _CMD_SUBST_RE.finditer(text):
        if re.fullmatch(r"`[\w.]+`", cmd_m.group(0)):
            continue
        token = _redact_token(cmd_m.group(0))
        has_cmd_subst = True
        if token not in unresolved:
            unresolved.append(token)

    def _replace_brace(match: re.Match[str]) -> str:
        expr = match.group(1)
        var_name = expr
        default_val: str | None = None
        if ":-" in expr:
            var_name, default_val = expr.split(":-", 1)
        if var_name in variables:
            expanded, nested_unres, _ = _expand_variables_static(
                variables[var_name], variables, depth=depth + 1
            )
            for item in nested_unres:
                if item not in unresolved:
                    unresolved.append(item)
            return expanded
        if default_val is not None:
            return default_val
        raw_tok = match.group(0)
        if raw_tok not in unresolved:
            unresolved.append(raw_tok)
        return raw_tok

    # Keep SQL identifiers in backticks intact. Never persist command text.
    text = _CMD_SUBST_RE.sub(
        lambda m: m[0] if re.fullmatch(r"`[\w.]+`", m[0]) else _redact_token(m[0]), text
    )
    out = _DOLLAR_BRACE_RE.sub(_replace_brace, text)

    def _replace_simple(match: re.Match[str]) -> str:
        var_name = match.group(1)
        if var_name in variables:
            expanded, nested_unres, _ = _expand_variables_static(
                variables[var_name], variables, depth=depth + 1
            )
            for item in nested_unres:
                if item not in unresolved:
                    unresolved.append(item)
            return expanded
        raw_tok = match.group(0)
        if raw_tok not in unresolved:
            unresolved.append(raw_tok)
        return raw_tok

    out = _DOLLAR_SIMPLE_RE.sub(_replace_simple, out)
    return out, unresolved, has_cmd_subst


def _join_shell_continuations(script: str) -> list[tuple[int, str]]:
    """Collapse backslash line continuations while tracking starting 1-based line numbers."""
    raw_lines = script.splitlines()
    logical: list[tuple[int, str]] = []
    buf: list[str] = []
    start_line = 1
    for idx, line in enumerate(raw_lines, start=1):
        if not buf:
            start_line = idx
        stripped = line.rstrip("\r")
        if stripped.endswith("\\"):
            buf.append(stripped[:-1] + " ")
            continue
        buf.append(stripped)
        logical.append((start_line, "".join(buf)))
        buf = []
    if buf:
        logical.append((start_line, "".join(buf)))
    return logical


def _collect_temp_views_from_text(text: str, temp_views: dict[str, list[str]]) -> None:
    """Detect Spark dbtable -> createOrReplaceTempView and CREATE TEMP VIEW AS bindings."""
    dbtables = _DBTABLE_OPT_RE.findall(text) + _SPARK_READ_TABLE_RE.findall(text)
    view_names = _TEMP_VIEW_CALL_RE.findall(text)
    if dbtables and view_names:
        for view in view_names:
            bucket = temp_views.setdefault(view, [])
            for src in dbtables:
                cleaned = src.strip("`\"' ")
                if cleaned and cleaned not in bucket:
                    bucket.append(cleaned)
    for m in _CREATE_TEMP_VIEW_SQL_RE.finditer(text):
        view_raw = m.group(1).strip("`\"' ")
        body = m.group(2)
        bucket = temp_views.setdefault(view_raw, [])
        for _, tbl_ref, _alias in _FROM_JOIN_RE.findall(body):
            cleaned = tbl_ref.strip("`\"' ")
            if cleaned and cleaned.upper() not in _SQL_KEYWORDS and cleaned not in bucket:
                bucket.append(cleaned)


def split_sql_statements(sql: str) -> list[tuple[int, int, str]]:
    """Split SQL text on semicolons outside quotes & comments, preserving `(start, end, stmt)`."""
    stmts: list[tuple[int, int, str]] = []
    buf: list[str] = []
    line = 1
    stmt_start_line: int | None = None
    in_sq = False
    in_dq = False
    in_line_comment = False
    in_block_comment = False
    i = 0
    n = len(sql)

    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        if in_line_comment:
            buf.append(ch)
            if ch == "\n":
                in_line_comment = False
                line += 1
            i += 1
            continue
        if in_block_comment:
            buf.append(ch)
            if ch == "*" and nxt == "/":
                buf.append(nxt)
                in_block_comment = False
                i += 2
                continue
            if ch == "\n":
                line += 1
            i += 1
            continue
        if not in_sq and not in_dq:
            if ch == "-" and nxt == "-":
                in_line_comment = True
                buf.append("--")
                i += 2
                continue
            if ch == "/" and nxt == "*":
                in_block_comment = True
                buf.append("/*")
                i += 2
                continue
            if ch == "'":
                in_sq = True
                if stmt_start_line is None:
                    stmt_start_line = line
                buf.append(ch)
                i += 1
                continue
            if ch == '"':
                in_dq = True
                if stmt_start_line is None:
                    stmt_start_line = line
                buf.append(ch)
                i += 1
                continue
            if ch == ";":
                candidate = "".join(buf).strip()
                if candidate:
                    stmts.append((stmt_start_line or line, line, candidate))
                buf = []
                stmt_start_line = None
                i += 1
                continue
        else:
            if ch == "\\" and nxt:
                buf.append(ch)
                buf.append(nxt)
                if nxt == "\n":
                    line += 1
                i += 2
                continue
            if in_sq and ch == "'":
                in_sq = False
            elif in_dq and ch == '"':
                in_dq = False

        if stmt_start_line is None and not ch.isspace():
            stmt_start_line = line
        buf.append(ch)
        if ch == "\n":
            line += 1
        i += 1

    trailing = "".join(buf).strip()
    if trailing:
        stmts.append((stmt_start_line or line, line, trailing))
    return stmts


def _extract_livy_sql_arg(line: str) -> str | None:
    """Extract the SQL string or variable argument passed to `submit_sql_and_wait` safely."""
    m = _LIVY_START_RE.search(line)
    if not m:
        return None
    rest = line[m.end() :].strip()
    if not rest:
        return None
    if rest[0] in {"'", '"'}:
        q = rest[0]
        buf: list[str] = []
        i = 1
        while i < len(rest):
            ch = rest[i]
            nxt = rest[i + 1] if i + 1 < len(rest) else ""
            if ch == "\\" and nxt:
                buf.append(nxt)
                i += 2
                continue
            if ch == q:
                break
            buf.append(ch)
            i += 1
        return "".join(buf)
    # Unquoted variable or call form like submit_sql_and_wait $SQL or submit_sql_and_wait($SQL)
    token = rest.rstrip(") ").split(",")[0].strip()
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
    variables: dict[str, str] = {}
    unresolved_all: list[str] = []
    temp_views: dict[str, list[str]] = {}
    diagnostics: list[dict[str, Any]] = []
    extracted: list[ExtractedStatement] = []

    raw_lines = script.splitlines()
    # Collect static variable assignments and heredocs first, scanning sequentially
    idx = 0
    stmt_counter = 0

    def _record_unresolved(items: Sequence[str], line_no: int) -> None:
        for tok in items:
            if tok not in unresolved_all:
                unresolved_all.append(tok)
                diagnostics.append(
                    {
                        "code": "UNRESOLVED_VARIABLE",
                        "severity": "warning",
                        "line": line_no,
                        "variable": tok,
                        "message": (
                            f"Shell variable or command substitution '{tok}' at line {line_no} "
                            "could not be statically resolved and was never executed"
                        ),
                    }
                )

    _collect_temp_views_from_text(script, temp_views)

    logical_lines = _join_shell_continuations(script)
    l_idx = 0
    while l_idx < len(logical_lines):
        line_no, line_text = logical_lines[l_idx]
        stripped = line_text.strip()
        if not stripped or stripped.startswith("#"):
            l_idx += 1
            continue

        # Handle heredoc assignment or command heredoc directly on raw lines when << appears
        heredoc_m = _HEREDOC_START_RE.search(stripped)
        if heredoc_m:
            delimiter = heredoc_m.group(1)
            body_lines: list[str] = []
            # Find matching line in raw_lines starting from line_no
            raw_cursor = line_no
            end_line_no = line_no
            while raw_cursor < len(raw_lines):
                candidate_line = raw_lines[raw_cursor]
                if candidate_line.strip() == delimiter:
                    end_line_no = raw_cursor + 1
                    break
                body_lines.append(candidate_line)
                raw_cursor += 1
            else:
                end_line_no = len(raw_lines)

            heredoc_body = "\n".join(body_lines)
            expanded_body, unres, _ = _expand_variables_static(heredoc_body, variables)
            _record_unresolved(unres, line_no)
            _collect_temp_views_from_text(expanded_body, temp_views)

            if _MYSQL_RE.match(stripped) or "mysql" in stripped.lower():
                dialect = "mysql"
                extractor = "shell_mysql_heredoc"
            elif "beeline" in stripped.lower():
                dialect = "hive"
                extractor = "shell_beeline_heredoc"
            elif "submit_sql_and_wait" in stripped.lower():
                dialect = "spark"
                extractor = "shell_livy_heredoc"
            else:
                dialect = "sql"
                extractor = "shell_heredoc"

            for s_off, e_off, sub_sql in split_sql_statements(expanded_body):
                stmt_counter += 1
                redacted, red_cnt = redact_sql_and_extract_literals(sub_sql)
                macros = list(dict.fromkeys(_MACRO_RE.findall(redacted)))
                extracted.append(
                    ExtractedStatement(
                        statement_index=stmt_counter,
                        start_line=line_no + s_off,
                        end_line=min(end_line_no, line_no + e_off),
                        dialect=dialect,
                        extractor=extractor,
                        raw_sql=sub_sql,
                        redacted_sql=redacted,
                        redaction_count=red_cnt,
                        macros=macros,
                    )
                )
            # Advance logical_lines past the heredoc end line
            while l_idx < len(logical_lines) and logical_lines[l_idx][0] <= end_line_no:
                l_idx += 1
            continue

        # Multi-line assignment check (`VAR="...\n..."`)
        assign_m = _VAR_ASSIGN_RE.match(stripped)
        if assign_m and "submit_sql_and_wait" not in stripped:
            var_name = assign_m.group(1)
            raw_rhs = assign_m.group(2)
            quote_char = raw_rhs[0] if raw_rhs and raw_rhs[0] in {"'", '"'} else None
            if quote_char and not (len(raw_rhs) >= 2 and raw_rhs.endswith(quote_char)):
                # Collect until closing quote in logical_lines
                acc = [raw_rhs]
                while l_idx + 1 < len(logical_lines):
                    l_idx += 1
                    _, next_text = logical_lines[l_idx]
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
            _collect_temp_views_from_text(variables[var_name], temp_views)
            l_idx += 1
            continue

        # Extract Livy `submit_sql_and_wait`
        sql_candidate = _extract_livy_sql_arg(stripped)
        if sql_candidate is not None:
            expanded_sql, unres, _ = _expand_variables_static(sql_candidate, variables)
            _record_unresolved(unres, line_no)
            _collect_temp_views_from_text(expanded_sql, temp_views)
            for _s, _e, sub_sql in split_sql_statements(expanded_sql):
                stmt_counter += 1
                redacted, red_cnt = redact_sql_and_extract_literals(sub_sql)
                extracted.append(
                    ExtractedStatement(
                        statement_index=stmt_counter,
                        start_line=line_no,
                        end_line=line_no,
                        dialect="spark",
                        extractor="shell_livy",
                        raw_sql=sub_sql,
                        redacted_sql=redacted,
                        redaction_count=red_cnt,
                        macros=list(dict.fromkeys(_MACRO_RE.findall(redacted))),
                    )
                )
            l_idx += 1
            continue

        # Extract Beeline `-e` / `--execute`
        beeline_m = _BEELINE_RE.match(stripped)
        if beeline_m:
            args_str = beeline_m.group(1)
            sql_chunks = _EXEC_FLAG_DOUBLE_RE.findall(
                args_str + " "
            ) + _EXEC_FLAG_SINGLE_RE.findall(args_str)
            for chunk in sql_chunks:
                expanded_sql, unres, _ = _expand_variables_static(chunk, variables)
                _record_unresolved(unres, line_no)
                for _s, _e, sub_sql in split_sql_statements(expanded_sql):
                    stmt_counter += 1
                    redacted, red_cnt = redact_sql_and_extract_literals(sub_sql)
                    extracted.append(
                        ExtractedStatement(
                            statement_index=stmt_counter,
                            start_line=line_no,
                            end_line=line_no,
                            dialect="hive",
                            extractor="shell_beeline",
                            raw_sql=sub_sql,
                            redacted_sql=redacted,
                            redaction_count=red_cnt,
                            macros=list(dict.fromkeys(_MACRO_RE.findall(redacted))),
                        )
                    )
            l_idx += 1
            continue

        # Extract MySQL `-e` / `--execute`
        mysql_m = _MYSQL_RE.match(stripped)
        if mysql_m:
            args_str = mysql_m.group(1)
            sql_chunks = _EXEC_FLAG_DOUBLE_RE.findall(
                args_str + " "
            ) + _EXEC_FLAG_SINGLE_RE.findall(args_str)
            for chunk in sql_chunks:
                expanded_sql, unres, _ = _expand_variables_static(chunk, variables)
                _record_unresolved(unres, line_no)
                for _s, _e, sub_sql in split_sql_statements(expanded_sql):
                    stmt_counter += 1
                    redacted, red_cnt = redact_sql_and_extract_literals(sub_sql)
                    extracted.append(
                        ExtractedStatement(
                            statement_index=stmt_counter,
                            start_line=line_no,
                            end_line=line_no,
                            dialect="mysql",
                            extractor="shell_mysql_e",
                            raw_sql=sub_sql,
                            redacted_sql=redacted,
                            redaction_count=red_cnt,
                            macros=list(dict.fromkeys(_MACRO_RE.findall(redacted))),
                        )
                    )
            l_idx += 1
            continue

        idx += 1
        l_idx += 1

    # Redact resolved variable previews for safe storage
    safe_vars: dict[str, str] = {}
    for k, v in variables.items():
        red_v, _ = redact_sql_and_extract_literals(v)
        safe_vars[k] = red_v
    return extracted, safe_vars, unresolved_all, temp_views, diagnostics


def _has_balanced_delimiters(sql: str) -> bool:
    depth = 0
    in_sq = False
    in_dq = False
    i = 0
    while i < len(sql):
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < len(sql) else ""
        if (in_sq or in_dq) and ch == "\\" and nxt:
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0:
                    return False
        i += 1
    return depth == 0 and not in_sq and not in_dq


def _split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    in_sq = False
    in_dq = False
    i = 0
    while i < len(text):
        ch = text[i]
        nxt = text[i + 1] if i + 1 < len(text) else ""
        if (in_sq or in_dq) and ch == "\\" and nxt:
            buf.extend([ch, nxt])
            i += 2
            continue
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif ch == "," and depth == 0:
                candidate = "".join(buf).strip()
                if candidate:
                    parts.append(candidate)
                buf = []
                i += 1
                continue
        buf.append(ch)
        i += 1
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _strip_sql_comments(sql: str) -> str:
    no_line = re.sub(r"--[^\n]*", "", sql)
    no_block = re.sub(r"/\*.*?\*/", "", no_line, flags=re.DOTALL)
    return no_block.strip()


def _extract_ctes(sql: str) -> tuple[set[str], list[str], str]:
    """Return `(cte_names, physical_sources_inside_ctes, remainder_sql)`."""
    if not _CTE_HEAD_RE.match(sql):
        return set(), [], sql
    cursor = _CTE_HEAD_RE.match(sql).end()  # type: ignore[union-attr]
    cte_names: set[str] = set()
    cte_sources: list[str] = []
    n = len(sql)
    while cursor < n:
        while cursor < n and sql[cursor].isspace():
            cursor += 1
        name_m = re.match(r"([a-zA-Z_][a-zA-Z0-9_]*)\s+AS\s*\(", sql[cursor:], re.IGNORECASE)
        if not name_m:
            break
        cte_name = name_m.group(1)
        cte_names.add(cte_name.lower())
        open_paren = cursor + name_m.end() - 1
        depth = 0
        pos = open_paren
        in_sq = False
        while pos < n:
            c = sql[pos]
            if c == "'":
                in_sq = not in_sq
            elif not in_sq:
                if c == "(":
                    depth += 1
                elif c == ")":
                    depth -= 1
                    if depth == 0:
                        break
            pos += 1
        body = sql[open_paren + 1 : pos]
        for _, raw_tbl, _ in _FROM_JOIN_RE.findall(body):
            cleaned = raw_tbl.strip("`\"' ")
            if cleaned.lower() not in cte_names and cleaned.upper() not in _SQL_KEYWORDS:
                if cleaned not in cte_sources:
                    cte_sources.append(cleaned)
        cursor = pos + 1
        while cursor < n and sql[cursor].isspace():
            cursor += 1
        if cursor < n and sql[cursor] == ",":
            cursor += 1
            continue
        break
    return cte_names, cte_sources, sql[cursor:].strip()


def _find_top_level_keyword(sql: str, keyword: str, start: int = 0) -> int | None:
    pattern = re.compile(rf"\b{keyword}\b", re.IGNORECASE)
    depth = 0
    in_sq = False
    in_dq = False
    i = start
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'" and not in_dq:
            in_sq = not in_sq
        elif ch == '"' and not in_sq:
            in_dq = not in_dq
        elif not in_sq and not in_dq:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth = max(0, depth - 1)
            elif depth == 0 and sql[i : i + len(keyword)].upper() == keyword.upper():
                m = pattern.match(sql, i)
                if m and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")):
                    return i
        i += 1
    return None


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
    stripped_lits = _SQL_LITERAL_RE.sub(" ", value_expr)
    dotted_refs = re.findall(
        r"\b([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)+)\b",
        stripped_lits,
    )
    projections: list[ColumnProjection] = []
    seen_pairs: set[tuple[str | None, str | None]] = set()
    for full_path in dotted_refs:
        seg_prefix, col = full_path.rsplit(".", 1)
        if seg_prefix.upper() in _SQL_KEYWORDS or col.upper() in _SQL_KEYWORDS:
            continue
        src_tbl = alias_to_table.get(
            seg_prefix,
            alias_to_table.get(seg_prefix.lower()),
        )
        pair = (src_tbl, col)
        if pair not in seen_pairs:
            seen_pairs.add(pair)
            projections.append(
                ColumnProjection(
                    target_column=target_col,
                    source_raw_ref=src_tbl,
                    source_column=col,
                    expression_redacted=value_expr,
                    parse_status="parsed",
                )
            )

    if not projections:
        # Extract bare identifier column names when single non-CTE physical source exists
        bare_idents = re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\b", stripped_lits)
        func_names = set(re.findall(r"\b([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", stripped_lits))
        candidates = [
            tok for tok in bare_idents if tok.upper() not in _SQL_KEYWORDS and tok not in func_names
        ]
        if candidates and default_source_table:
            for col in dict.fromkeys(candidates):
                projections.append(
                    ColumnProjection(
                        target_column=target_col,
                        source_raw_ref=default_source_table,
                        source_column=col,
                        expression_redacted=value_expr,
                        parse_status="parsed",
                    )
                )
        else:
            projections.append(
                ColumnProjection(
                    target_column=target_col,
                    source_raw_ref=default_source_table,
                    source_column=None,
                    expression_redacted=value_expr,
                    parse_status="parsed",
                )
            )

    return projections, False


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
    redacted_sql, _ = redact_sql_and_extract_literals(raw_sql)
    macros = list(dict.fromkeys(_MACRO_RE.findall(redacted_sql)))
    for k, v in _SET_MACRO_RE.findall(redacted_sql):
        macros.append(f"SET {k}={v.strip()}")
    macros = list(dict.fromkeys(macros))

    cleaned = _strip_sql_comments(redacted_sql)
    diags: list[dict[str, Any]] = []

    def _fail(msg: str) -> ParsedSqlStatement:
        diags.append(
            {
                "code": "SQL_PARSE_FAILED",
                "severity": "warning",
                "statement_index": statement_index,
                "start_line": start_line,
                "message": msg,
            }
        )
        return ParsedSqlStatement(
            statement_index=statement_index,
            start_line=start_line,
            end_line=end_line,
            dialect=dialect,
            extractor=extractor,
            redacted_sql=redacted_sql,
            parse_status="unknown",
            target_raw_ref=None,
            source_raw_refs=[],
            projections=[],
            join_conditions=[],
            filter_predicates=[],
            macros=macros,
            is_star_projection=False,
            ast_hash=None,
            can_prove_synonym=False,
            can_prove_online_join=False,
            diagnostics=diags,
        )

    if not cleaned:
        return _fail(f"Statement {statement_index} is empty after stripping comments")
    if not _has_balanced_delimiters(cleaned):
        return _fail(
            f"Statement {statement_index} has unbalanced parentheses or quotes; marked unknown"
        )

    first_word_m = re.match(r"^\s*([a-zA-Z]+)", cleaned)
    first_word = first_word_m.group(1).upper() if first_word_m else ""
    if first_word not in _SQL_START_VERBS:
        return _fail(
            f"Statement {statement_index} starts with unsupported token '{first_word}'; "
            "marked unknown"
        )

    # Pure SET / USE configuration statement contributes macro context without failing parse
    if first_word in {"SET", "USE"}:
        ast_payload = {
            "version": _AST_HASH_VERSION,
            "dialect": dialect.lower(),
            "macros": sorted(macros),
            "target": None,
            "sources": [],
            "projections": [],
            "joins": [],
            "filters": [],
            "statement_kind": first_word,
        }
        return ParsedSqlStatement(
            statement_index=statement_index,
            start_line=start_line,
            end_line=end_line,
            dialect=dialect,
            extractor=extractor,
            redacted_sql=redacted_sql,
            parse_status="parsed",
            target_raw_ref=None,
            source_raw_refs=[],
            projections=[],
            join_conditions=[],
            filter_predicates=[],
            macros=macros,
            is_star_projection=False,
            ast_hash=_sha256_json(ast_payload),
            can_prove_synonym=False,
            can_prove_online_join=False,
            diagnostics=[],
        )

    target_raw_ref: str | None = None
    explicit_target_cols: list[str] = []
    select_portion = cleaned

    ins_m = _INSERT_TGT_RE.match(cleaned)
    crt_m = _CREATE_TGT_RE.match(cleaned)
    mrg_m = _MERGE_RE.match(cleaned)

    if ins_m:
        target_raw_ref = ins_m.group(1).strip('`" ')
        if ins_m.group(2):
            explicit_target_cols = [c.strip('`" ') for c in ins_m.group(2).split(",") if c.strip()]
        select_portion = cleaned[ins_m.start(3) :].strip()
    elif crt_m:
        target_raw_ref = crt_m.group(1).strip('`" ')
        select_portion = cleaned[crt_m.start(2) :].strip()
    elif mrg_m:
        target_raw_ref = mrg_m.group(1).strip('`" ')

    cte_names, cte_sources, main_query = _extract_ctes(select_portion)
    temp_map = temp_views or {}

    sources: list[str] = []
    alias_to_table: dict[str, str] = {}

    def _add_physical_source(raw_tbl: str, alias: str | None = None) -> None:
        cleaned_tbl = raw_tbl.strip("`\"' ")
        if not cleaned_tbl or cleaned_tbl.upper() in _SQL_KEYWORDS:
            return
        if cleaned_tbl.lower() in cte_names:
            return
        if cleaned_tbl in temp_map:
            resolved_views = temp_map[cleaned_tbl]
            for rv in resolved_views:
                if rv not in sources:
                    sources.append(rv)
                if alias:
                    alias_to_table[alias] = rv
                alias_to_table[cleaned_tbl] = rv
            return
        if cleaned_tbl not in sources:
            sources.append(cleaned_tbl)
        short = cleaned_tbl.split(".")[-1]
        alias_to_table[cleaned_tbl] = cleaned_tbl
        alias_to_table[short] = cleaned_tbl
        if alias and alias.upper() not in _SQL_KEYWORDS:
            alias_to_table[alias] = cleaned_tbl
            alias_to_table[alias.lower()] = cleaned_tbl

    for s in cte_sources:
        _add_physical_source(s)

    if mrg_m:
        if mrg_m.group(3):
            _add_physical_source(mrg_m.group(3), mrg_m.group(4))
        elif mrg_m.group(2):
            for _, sub_tbl, sub_alias in _FROM_JOIN_RE.findall(mrg_m.group(2)):
                _add_physical_source(sub_tbl, sub_alias)
        join_conditions = [re.sub(r"\s+", " ", mrg_m.group(5).strip())]
        projections: list[ColumnProjection] = []
        ast_payload = {
            "version": _AST_HASH_VERSION,
            "dialect": dialect.lower(),
            "macros": sorted(macros),
            "target": target_raw_ref,
            "sources": sorted(sources),
            "projections": [],
            "joins": join_conditions,
            "filters": [],
        }
        return ParsedSqlStatement(
            statement_index=statement_index,
            start_line=start_line,
            end_line=end_line,
            dialect=dialect,
            extractor=extractor,
            redacted_sql=redacted_sql,
            parse_status="parsed",
            target_raw_ref=target_raw_ref,
            source_raw_refs=sources,
            projections=projections,
            join_conditions=join_conditions,
            filter_predicates=[],
            macros=macros,
            is_star_projection=False,
            ast_hash=_sha256_json(ast_payload),
            can_prove_synonym=False,
            can_prove_online_join=False,
            diagnostics=diags,
        )

    sel_pos = _find_top_level_keyword(main_query, "SELECT")
    from_pos = _find_top_level_keyword(main_query, "FROM")
    if sel_pos is None:
        return _fail(
            f"Statement {statement_index} lacks a valid SELECT clause; parse marked as unknown"
        )

    select_list_end = from_pos if from_pos is not None and from_pos > sel_pos else len(main_query)
    select_list_raw = main_query[sel_pos + len("SELECT") : select_list_end].strip()
    select_list_raw = re.sub(r"^DISTINCT\s+", "", select_list_raw, flags=re.IGNORECASE).strip()
    if not select_list_raw or select_list_raw.endswith(","):
        return _fail(
            f"Statement {statement_index} has invalid or empty SELECT list; marked unknown"
        )

    # Extract FROM / JOIN sources and aliases
    from_tail = main_query[from_pos:] if from_pos is not None else ""
    if from_pos is not None and not from_tail[4:].strip():
        return _fail(f"Statement {statement_index} has empty FROM clause; marked unknown")
    for _, tbl_ref, alias in _FROM_JOIN_RE.findall(from_tail):
        _add_physical_source(tbl_ref, alias)

    # Extract JOIN ON conditions & WHERE / HAVING filter predicates for AST sensitivity
    join_conditions = [
        re.sub(r"\s+", " ", cond.strip())
        for cond in re.findall(
            r"\bON\s+(.+?)(?=\b(?:LEFT|RIGHT|INNER|OUTER|FULL|CROSS|JOIN|WHERE|GROUP|HAVING|ORDER|LIMIT)\b|$)",
            from_tail,
            flags=re.IGNORECASE | re.DOTALL,
        )
    ]
    filter_predicates = [
        re.sub(r"\s+", " ", cond.strip())
        for cond in re.findall(
            r"\b(?:WHERE|HAVING)\s+(.+?)(?=\b(?:GROUP\s+BY|ORDER\s+BY|HAVING|LIMIT|UNION)\b|$)",
            from_tail,
            flags=re.IGNORECASE | re.DOTALL,
        )
    ]

    default_source = sources[0] if len(sources) == 1 else None
    raw_items = _split_top_level_commas(select_list_raw)
    if not raw_items:
        return _fail(f"Statement {statement_index} SELECT projections could not be parsed")

    all_projections: list[ColumnProjection] = []
    has_star = False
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
        all_projections.extend(item_projs)

    if has_star:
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

    ast_payload = {
        "version": _AST_HASH_VERSION,
        "dialect": dialect.lower(),
        "macros": sorted(macros),
        "target": target_raw_ref,
        "sources": sorted(sources),
        "projections": [
            {
                "target_col": p.target_column,
                "src": p.source_raw_ref,
                "src_col": p.source_column,
                "expr": re.sub(r"\s+", " ", p.expression_redacted),
            }
            for p in all_projections
        ],
        "joins": sorted(join_conditions),
        "filters": sorted(filter_predicates),
        "has_star": has_star,
    }
    return ParsedSqlStatement(
        statement_index=statement_index,
        start_line=start_line,
        end_line=end_line,
        dialect=dialect,
        extractor=extractor,
        redacted_sql=redacted_sql,
        parse_status="parsed",
        target_raw_ref=target_raw_ref,
        source_raw_refs=sources,
        projections=all_projections,
        join_conditions=join_conditions,
        filter_predicates=filter_predicates,
        macros=macros,
        is_star_projection=has_star,
        ast_hash=_sha256_json(ast_payload),
        can_prove_synonym=False,
        can_prove_online_join=False,
        diagnostics=diags,
    )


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

    def resolve(self, raw_ref: str) -> TableRefResolution:
        """Strictly resolve raw table ref against snapshot without guessing on ambiguity."""
        cleaned = raw_ref.strip("`\"' ")
        parts = [p.strip() for p in cleaned.split(".") if p.strip()]
        if not parts:
            return TableRefResolution(
                raw_ref=raw_ref,
                normalized_ref=cleaned,
                table_fqn=None,
                status="unresolved",
                jump_allowed=False,
                warning_code="REF_UNRESOLVED",
                warning_message="Empty table reference cannot be resolved",
            )

        if any("$" in p or "{" in p for p in parts):
            return TableRefResolution(
                raw_ref=raw_ref,
                normalized_ref=cleaned,
                table_fqn=None,
                status="unresolved",
                jump_allowed=False,
                warning_code="REF_UNRESOLVED_VARIABLE",
                warning_message=(
                    f"Reference '{cleaned}' contains unresolved variable placeholder; "
                    "jump disabled and original reference preserved"
                ),
            )

        if len(parts) >= 3:
            fqn = f"{parts[0]}.{parts[1]}.{parts[2]}"
            if fqn in self.known_fqns:
                return TableRefResolution(
                    raw_ref=raw_ref,
                    normalized_ref=fqn,
                    table_fqn=fqn,
                    status="resolved",
                    jump_allowed=True,
                    warning_code=None,
                    warning_message=None,
                )
            return TableRefResolution(
                raw_ref=raw_ref,
                normalized_ref=fqn,
                table_fqn=None,
                status="out_of_snapshot",
                jump_allowed=False,
                warning_code="REF_OUT_OF_SNAPSHOT",
                warning_message=(
                    f"Table '{fqn}' is outside current project snapshot; "
                    "preserving raw reference without jump"
                ),
            )

        if len(parts) == 2:
            key = f"{parts[0]}.{parts[1]}".lower()
            matches = sorted(set(self.by_db_table.get(key, [])))
            if len(matches) == 1:
                return TableRefResolution(
                    raw_ref=raw_ref,
                    normalized_ref=matches[0],
                    table_fqn=matches[0],
                    status="resolved",
                    jump_allowed=True,
                    warning_code=None,
                    warning_message=None,
                )
            if len(matches) > 1:
                return TableRefResolution(
                    raw_ref=raw_ref,
                    normalized_ref=cleaned,
                    table_fqn=None,
                    status="ambiguous",
                    jump_allowed=False,
                    warning_code="REF_CATALOG_AMBIGUOUS",
                    warning_message=(
                        f"Reference '{cleaned}' matches multiple catalogs ({', '.join(matches)}); "
                        "cross-catalog jump is blocked to avoid table confusion"
                    ),
                    candidates=matches,
                )
            return TableRefResolution(
                raw_ref=raw_ref,
                normalized_ref=cleaned,
                table_fqn=None,
                status="unresolved",
                jump_allowed=False,
                warning_code="REF_UNRESOLVED",
                warning_message=(
                    f"Reference '{cleaned}' was not found in current project snapshot"
                ),
            )

        short_key = parts[0].lower()
        matches = sorted(set(self.by_short_name.get(short_key, [])))
        if len(matches) == 1:
            return TableRefResolution(
                raw_ref=raw_ref,
                normalized_ref=matches[0],
                table_fqn=matches[0],
                status="resolved",
                jump_allowed=True,
                warning_code=None,
                warning_message=None,
            )
        if len(matches) > 1:
            return TableRefResolution(
                raw_ref=raw_ref,
                normalized_ref=cleaned,
                table_fqn=None,
                status="ambiguous",
                jump_allowed=False,
                warning_code="REF_CATALOG_AMBIGUOUS",
                warning_message=(
                    f"Short reference '{cleaned}' is ambiguous across ({', '.join(matches)}); "
                    "refusing candidate jump"
                ),
                candidates=matches,
            )
        return TableRefResolution(
            raw_ref=raw_ref,
            normalized_ref=cleaned,
            table_fqn=None,
            status="unresolved",
            jump_allowed=False,
            warning_code="REF_UNRESOLVED",
            warning_message=f"Table '{cleaned}' was not found in current project snapshot",
        )


def render_task_sql(task_id, version_id, statements):
    return "\n\n".join(
        f"-- [{s['source_system']}:{s['source_project_name']}] task={task_id} v{version_id} "
        f"({s['extractor']} L{s['start_line']}-L{s['end_line']} status={s['parse_status']})\n"
        f"{s['redacted_sql']}"
        for s in statements
    )


def parse_zone_b_lineage(
    *,
    project_id: str,
    raw_task_rows: Sequence[dict[str, Any]],
    parsed_tables: Sequence[ParsedZoneBTable],
    include_lineage: bool = True,
    header_diagnostics: Sequence[dict[str, Any]] = (),
) -> ParsedZoneBLineageResult:
    """Parse DTB task metadata rows into immutable B2 lineage edges and redacted B3 SQL."""
    catalog = SnapshotRefCatalog(parsed_tables)
    batch_diags: list[dict[str, Any]] = list(header_diagnostics)

    if not include_lineage:
        disabled_diag = {
            "code": "LINEAGE_COLLECTION_DISABLED",
            "severity": "info",
            "message": "DTB lineage collection is disabled for this batch (include_lineage=false)",
        }
        batch_diags.append(disabled_diag)
        bundles: dict[str, TableLineageBundle] = {}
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
                lineage_hash=_sha256_json({"version": _LINEAGE_HASH_VERSION, "disabled": True}),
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
    excel_fqns_by_task_id: dict[str, list[str]] = {}
    for tbl in parsed_tables:
        if tbl.output_task_id:
            excel_fqns_by_task_id.setdefault(tbl.output_task_id.strip(), []).append(tbl.table_fqn)

    # First pass: parse tasks independently without ever merging by task_name
    normalized_rows = [
        {_canonical_task_header(k): v for k, v in row.items()}
        for row in raw_task_rows
        if isinstance(row, dict)
    ]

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
    parsed_stmts_by_task_key: dict[str, list[ParsedSqlStatement]] = {}
    seen_identity_keys: dict[str, int] = {}

    for row_idx, r in enumerate(normalized_rows):
        source_sys = str(r.get("source_system") or "dtb").strip() or "dtb"
        source_proj = str(r.get("project_name") or "").strip()
        raw_tid = str(r.get("task_id") or "").strip()
        t_diags: list[dict[str, Any]] = []
        if not raw_tid:
            task_id = f"missing_{row_idx}"
            t_diags.append(
                {
                    "code": "TASK_ID_MISSING",
                    "severity": "warning",
                    "row_index": row_idx,
                    "message": (
                        f"Task row {row_idx} is missing task_id; isolated under '{task_id}'"
                    ),
                }
            )
        else:
            task_id = raw_tid

        if raw_tid in tied_task_ids:
            t_diags.append(
                {
                    "code": "TASK_VERSION_TIE",
                    "severity": "warning",
                    "task_id": raw_tid,
                    "message": (
                        f"Task '{raw_tid}' has multiple versions sharing the same modified_time; "
                        "preserving each version independently"
                    ),
                }
            )

        version_id = str(r.get("version_id") or "1").strip() or "1"
        base_identity = f"{source_sys}::{project_id}::{source_proj}::{task_id}::v{version_id}"
        dup_n = seen_identity_keys.get(base_identity, 0)
        seen_identity_keys[base_identity] = dup_n + 1
        task_identity_key = base_identity if dup_n == 0 else f"{base_identity}#dup{dup_n}"

        task_name = str(r.get("task_name") or "").strip()
        if not task_name:
            t_diags.append(
                {
                    "code": "MISSING_TASK_COLUMNS",
                    "severity": "warning",
                    "message": f"Task '{task_identity_key}' has empty task_name",
                }
            )

        canonical_type, type_diag = canonicalize_task_type(r.get("task_type"))
        if type_diag is not None:
            t_diags.append(type_diag)

        task_src = str(r.get("task_src") or "")
        upstream_ids = _parse_upstream_ids(r.get("upstream_tasks"))
        declared_out_raw = (
            str(r.get("output_table_name")).strip()
            if r.get("output_table_name") not in (None, "")
            else None
        )
        modified_raw = (
            str(r.get("modified_time")).strip()
            if r.get("modified_time") not in (None, "")
            else None
        )
        schedule_cron = (
            str(r.get("schedule_cron")).strip()
            if r.get("schedule_cron") not in (None, "")
            else None
        )

        resolved_vars: dict[str, str] = {}
        unresolved_vars: list[str] = []
        temp_views: dict[str, list[str]] = {}
        parsed_stmts: list[ParsedSqlStatement] = []
        parse_status = "unknown"
        dialect = "unknown"

        if canonical_type == "spark":
            dialect = "spark"
            if not task_src.strip():
                parse_status = "unknown"
                t_diags.append(
                    {
                        "code": "SQL_PARSE_FAILED",
                        "severity": "warning",
                        "message": f"Spark task '{task_id}' has empty task_src; marked unknown",
                    }
                )
            else:
                _collect_temp_views_from_text(task_src, temp_views)
                for s_idx, (s_line, e_line, sub_sql) in enumerate(
                    split_sql_statements(task_src), start=1
                ):
                    parsed_stmts.append(
                        parse_sql_statement_static(
                            statement_index=s_idx,
                            start_line=s_line,
                            end_line=e_line,
                            dialect="spark",
                            extractor="spark_sql",
                            raw_sql=sub_sql,
                            temp_views=temp_views,
                        )
                    )
        elif canonical_type == "shell":
            ext_stmts, resolved_vars, unresolved_vars, temp_views, sh_diags = (
                extract_shell_statements(task_src)
            )
            t_diags.extend(sh_diags)
            if not ext_stmts:
                parse_status = "unknown"
                dialect = "shell"
                t_diags.append(
                    {
                        "code": "SHELL_NO_SQL_EXTRACTED",
                        "severity": "warning",
                        "message": (
                            f"Shell task '{task_id}' yielded no Livy/Beeline/MySQL SQL statements; "
                            "parse marked unknown"
                        ),
                    }
                )
            else:
                dialects = {s.dialect for s in ext_stmts}
                dialect = next(iter(dialects)) if len(dialects) == 1 else "mixed"
                for ext in ext_stmts:
                    parsed_stmts.append(
                        parse_sql_statement_static(
                            statement_index=ext.statement_index,
                            start_line=ext.start_line,
                            end_line=ext.end_line,
                            dialect=ext.dialect,
                            extractor=ext.extractor,
                            raw_sql=ext.raw_sql,
                            temp_views=temp_views,
                        )
                    )
        elif canonical_type == "merge_onself":
            dialect = "merge_onself"
            merge_tbl, _decoded_conf, conf_diag = decode_merge_onself_conf(r.get("task_conf"))
            if conf_diag is not None:
                t_diags.append(conf_diag)
                parse_status = "unknown"
            elif merge_tbl:
                parse_status = "parsed"
                if not declared_out_raw:
                    declared_out_raw = merge_tbl
                res = catalog.resolve(merge_tbl)
                if res.warning_code:
                    t_diags.append(
                        {
                            "code": res.warning_code,
                            "severity": "warning",
                            "message": res.warning_message,
                        }
                    )
                edges.append(
                    LineageEdgeRecord(
                        task_identity_key=task_identity_key,
                        edge_level="table",
                        evidence_source="merge_onself",
                        source_raw_ref=res.normalized_ref,
                        source_table_fqn=res.table_fqn,
                        source_column=None,
                        target_raw_ref=res.normalized_ref,
                        target_table_fqn=res.table_fqn,
                        target_column=None,
                        expression_redacted=None,
                        parse_status="parsed",
                        source_resolution_status=res.status,
                        target_resolution_status=res.status,
                        resolution_warning=res.warning_message,
                        statement_index=None,
                    )
                )

        if parsed_stmts:
            for ps in parsed_stmts:
                t_diags.extend(ps.diagnostics)
            statuses = {ps.parse_status for ps in parsed_stmts}
            if statuses == {"parsed"} and not unresolved_vars:
                parse_status = "parsed"
            elif "parsed" in statuses:
                parse_status = "partial"
            else:
                parse_status = "unknown"

        # Resolve task output table with Excel output_task_id priority and ID-vs-FQN conflict check
        sql_target_refs = [ps.target_raw_ref for ps in parsed_stmts if ps.target_raw_ref]
        effective_out_raw = declared_out_raw or (sql_target_refs[-1] if sql_target_refs else None)

        excel_linked_fqns = excel_fqns_by_task_id.get(raw_tid, []) if raw_tid else []
        out_fqn: str | None = None
        output_conflict = False

        if len(excel_linked_fqns) == 1:
            out_fqn = excel_linked_fqns[0]
            # Check conflict against declared output_table_name or SQL target
            if declared_out_raw:
                dec_res = catalog.resolve(declared_out_raw)
                if dec_res.table_fqn and dec_res.table_fqn != out_fqn:
                    output_conflict = True
                    t_diags.append(
                        {
                            "code": "REF_ID_FQN_CONFLICT",
                            "severity": "warning",
                            "message": (
                                f"Task '{raw_tid}' output_task_id points to '{out_fqn}' but "
                                f"output_table_name resolves to '{dec_res.table_fqn}'; keeping raw "
                                "reference without wrong jump"
                            ),
                        }
                    )
            for sql_t in sql_target_refs:
                sql_res = catalog.resolve(sql_t)
                if sql_res.table_fqn and sql_res.table_fqn != out_fqn:
                    output_conflict = True
                    t_diags.append(
                        {
                            "code": "REF_ID_FQN_CONFLICT",
                            "severity": "warning",
                            "message": (
                                f"Task '{raw_tid}' output_task_id '{out_fqn}' conflicts with SQL "
                                f"target '{sql_res.table_fqn}'"
                            ),
                        }
                    )
        elif declared_out_raw:
            dec_res = catalog.resolve(declared_out_raw)
            out_fqn = dec_res.table_fqn
            if dec_res.warning_code:
                t_diags.append(
                    {
                        "code": dec_res.warning_code,
                        "severity": "warning",
                        "message": dec_res.warning_message,
                    }
                )
            for sql_t in sql_target_refs:
                sql_res = catalog.resolve(sql_t)
                if (
                    dec_res.table_fqn
                    and sql_res.table_fqn
                    and dec_res.table_fqn != sql_res.table_fqn
                ):
                    output_conflict = True
                    t_diags.append(
                        {
                            "code": "REF_ID_FQN_CONFLICT",
                            "severity": "warning",
                            "message": (
                                f"Task '{raw_tid}' output_table_name '{dec_res.table_fqn}' "
                                f"conflicts with SQL target '{sql_res.table_fqn}'"
                            ),
                        }
                    )
        elif sql_target_refs:
            sql_res = catalog.resolve(sql_target_refs[-1])
            out_fqn = sql_res.table_fqn

        if output_conflict:
            out_fqn = None

        # Emit SQL-derived B2 table & column edges from the exact same parsed statements feeding B3
        for ps in parsed_stmts:
            if ps.parse_status != "parsed":
                continue
            tgt_raw = ps.target_raw_ref or effective_out_raw
            if not tgt_raw:
                continue
            if output_conflict:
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
            else:
                tgt_res = (
                    TableRefResolution(
                        raw_ref=tgt_raw,
                        normalized_ref=out_fqn,
                        table_fqn=out_fqn,
                        status="resolved",
                        jump_allowed=True,
                        warning_code=None,
                        warning_message=None,
                    )
                    if out_fqn
                    and (ps.target_raw_ref is None or catalog.resolve(tgt_raw).table_fqn == out_fqn)
                    else catalog.resolve(tgt_raw)
                )

            for src_raw in ps.source_raw_refs:
                src_res = catalog.resolve(src_raw)
                warn = src_res.warning_message or tgt_res.warning_message
                if src_res.warning_code:
                    t_diags.append(
                        {
                            "code": src_res.warning_code,
                            "severity": "warning",
                            "message": src_res.warning_message,
                        }
                    )
                edges.append(
                    LineageEdgeRecord(
                        task_identity_key=task_identity_key,
                        edge_level="table",
                        evidence_source="sql_table_inferred",
                        source_raw_ref=src_res.normalized_ref,
                        source_table_fqn=src_res.table_fqn,
                        source_column=None,
                        target_raw_ref=tgt_res.normalized_ref,
                        target_table_fqn=tgt_res.table_fqn,
                        target_column=None,
                        expression_redacted=None,
                        parse_status="parsed",
                        source_resolution_status=src_res.status,
                        target_resolution_status=tgt_res.status,
                        resolution_warning=warn,
                        statement_index=ps.statement_index,
                    )
                )

            for proj in ps.projections:
                if not proj.source_raw_ref or not proj.source_column:
                    continue
                src_res = catalog.resolve(proj.source_raw_ref)
                warn = src_res.warning_message or tgt_res.warning_message
                edges.append(
                    LineageEdgeRecord(
                        task_identity_key=task_identity_key,
                        edge_level="column",
                        evidence_source="sql_column_inferred",
                        source_raw_ref=src_res.normalized_ref,
                        source_table_fqn=src_res.table_fqn,
                        source_column=proj.source_column,
                        target_raw_ref=tgt_res.normalized_ref,
                        target_table_fqn=tgt_res.table_fqn,
                        target_column=proj.target_column,
                        expression_redacted=proj.expression_redacted,
                        parse_status=proj.parse_status,
                        source_resolution_status=src_res.status,
                        target_resolution_status=tgt_res.status,
                        resolution_warning=warn,
                        statement_index=ps.statement_index,
                    )
                )

        # Dedupe task diagnostics stably
        dedup_diags: list[dict[str, Any]] = []
        seen_diag_keys: set[str] = set()
        for d in t_diags:
            dk = _sha256_json(d)
            if dk not in seen_diag_keys:
                seen_diag_keys.add(dk)
                dedup_diags.append(d)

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
                "source_raw_refs": ps.source_raw_refs,
                "macros": ps.macros,
                "filter_predicates": ps.filter_predicates,
                "join_conditions": ps.join_conditions,
                "ast_hash": ps.ast_hash,
                "can_prove_synonym": ps.can_prove_synonym,
                "can_prove_online_join": ps.can_prove_online_join,
                "redacted_sql": ps.redacted_sql,
            }
            for ps in parsed_stmts
        ]
        b3_redacted_sql = render_task_sql(task_id, version_id, b3_stmt_dicts)

        raw_static_hash = _sha256_json(
            {
                "task_identity_key": task_identity_key,
                "task_type": canonical_type,
                "task_src_redacted": redact_sql_and_extract_literals(task_src)[0],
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
            diagnostics=dedup_diags,
            raw_static_hash=raw_static_hash,
            etl_ast_hash=task_ast_hash,
            modified_time_raw=modified_raw,
            schedule_cron=schedule_cron,
        )
        tasks.append(record)
        parsed_stmts_by_task_key[task_identity_key] = parsed_stmts
        if raw_tid:
            tasks_by_id.setdefault(raw_tid, []).append(record)

    # Second pass: resolve declared schedule upstream_tasks -> table edges
    for t in tasks:
        tgt_raw = t.output_table_raw or ""
        tgt_fqn = t.output_table_fqn
        tgt_status = "resolved" if tgt_fqn else ("unresolved" if tgt_raw else "unresolved")
        for up_tid in t.upstream_task_ids:
            up_candidates = tasks_by_id.get(up_tid, [])
            if not up_candidates:
                up_fqns = excel_fqns_by_task_id.get(up_tid, [])
                src_fqn = up_fqns[0] if len(up_fqns) == 1 else None
                src_raw = src_fqn or f"task:{up_tid}"
                src_status = "resolved" if src_fqn else "unresolved"
                edges.append(
                    LineageEdgeRecord(
                        task_identity_key=t.task_identity_key,
                        edge_level="table",
                        evidence_source="declared_schedule",
                        source_raw_ref=src_raw,
                        source_table_fqn=src_fqn,
                        source_column=None,
                        target_raw_ref=tgt_fqn or tgt_raw or f"task:{t.task_id}",
                        target_table_fqn=tgt_fqn,
                        target_column=None,
                        expression_redacted=None,
                        parse_status="parsed",
                        source_resolution_status=src_status,
                        target_resolution_status=tgt_status,
                        resolution_warning=(
                            None
                            if src_fqn
                            else f"Upstream task_id '{up_tid}' has no resolvable output table"
                        ),
                        statement_index=None,
                    )
                )
                continue
            for up_task in up_candidates:
                src_fqn = up_task.output_table_fqn
                src_raw = src_fqn or up_task.output_table_raw or f"task:{up_tid}"
                edges.append(
                    LineageEdgeRecord(
                        task_identity_key=t.task_identity_key,
                        edge_level="table",
                        evidence_source="declared_schedule",
                        source_raw_ref=src_raw,
                        source_table_fqn=src_fqn,
                        source_column=None,
                        target_raw_ref=tgt_fqn or tgt_raw or f"task:{t.task_id}",
                        target_table_fqn=tgt_fqn,
                        target_column=None,
                        expression_redacted=None,
                        parse_status="parsed",
                        source_resolution_status="resolved" if src_fqn else "unresolved",
                        target_resolution_status=tgt_status,
                        resolution_warning=(
                            None
                            if src_fqn
                            else f"Upstream task '{up_tid}' output table could not be resolved"
                        ),
                        statement_index=None,
                    )
                )

    # Build deterministic per-table B2 & B3 bundles
    tasks_by_key = {t.task_identity_key: t for t in tasks}
    table_bundles: dict[str, TableLineageBundle] = {}
    for tbl in parsed_tables:
        fqn = tbl.table_fqn
        rel_edges = [e for e in edges if e.target_table_fqn == fqn or e.source_table_fqn == fqn]
        rel_task_keys = {e.task_identity_key for e in rel_edges if e.task_identity_key}
        for t in tasks:
            if t.output_table_fqn == fqn or (
                tbl.output_task_id and t.task_id == tbl.output_task_id.strip()
            ):
                rel_task_keys.add(t.task_identity_key)
        rel_tasks = sorted(
            [tasks_by_key[k] for k in rel_task_keys if k in tasks_by_key],
            key=lambda x: x.task_identity_key,
        )

        tbl_diags: list[dict[str, Any]] = []
        seen_dk: set[str] = set()
        for t in rel_tasks:
            for d in t.diagnostics:
                dk = _sha256_json(d)
                if dk not in seen_dk:
                    seen_dk.add(dk)
                    tbl_diags.append(d)

        b3_blocks = [t.b3_redacted_sql for t in rel_tasks if t.b3_redacted_sql]
        b3_sql_text = "\n\n".join(b3_blocks)
        stmt_cnt = sum(len(t.b3_statements) for t in rel_tasks)

        edge_dicts = [
            {
                "task_identity_key": e.task_identity_key,
                "statement_index": e.statement_index,
                "edge_level": e.edge_level,
                "evidence_source": e.evidence_source,
                "source_raw_ref": e.source_raw_ref,
                "source_table_fqn": e.source_table_fqn,
                "source_column": e.source_column,
                "target_raw_ref": e.target_raw_ref,
                "target_table_fqn": e.target_table_fqn,
                "target_column": e.target_column,
                "expression_redacted": e.expression_redacted,
                "parse_status": e.parse_status,
                "source_resolution_status": e.source_resolution_status,
                "target_resolution_status": e.target_resolution_status,
                "resolution_warning": e.resolution_warning,
            }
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
    outgoing: dict[str, set[str]] = {}
    incoming: dict[str, set[str]] = {}
    for edge in edges:
        src, dst = edge["source_node_id"], edge["target_node_id"]
        outgoing.setdefault(src, set()).add(dst)
        incoming.setdefault(dst, set()).add(src)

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

    def _matches_endpoint(
        edge: dict[str, Any],
        *,
        fqn_key: str,
        raw_key: str,
        cur_tbl: str | None,
        cur_raw: str,
    ) -> bool:
        if cur_tbl is not None:
            return edge.get(fqn_key) == cur_tbl
        return edge.get(raw_key) == cur_raw

    # Determine matching edges for each frontier step
    def _step_edges(
        cur_tbl: str | None,
        cur_raw: str,
        cur_col: str | None,
        step_dir: str,
    ) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        for e in edges:
            lvl = e.get("edge_level")
            fqn_k = "target_table_fqn" if step_dir == "upstream" else "source_table_fqn"
            raw_k = "target_raw_ref" if step_dir == "upstream" else "source_raw_ref"
            col_k = "target_column" if step_dir == "upstream" else "source_column"
            if want_column:
                hit_col = (
                    lvl == "column"
                    and _matches_endpoint(
                        e, fqn_key=fqn_k, raw_key=raw_k, cur_tbl=cur_tbl, cur_raw=cur_raw
                    )
                    and e.get(col_k) == cur_col
                )
                hit_tbl_unknown = (
                    lvl == "table"
                    and cur_tbl is not None
                    and e.get(fqn_k) == cur_tbl
                    and (
                        e.get("parse_status") == "unknown"
                        or e.get("evidence_source") == "merge_onself"
                    )
                )
                if hit_col or hit_tbl_unknown:
                    matched.append(e)
            elif lvl == "table" and _matches_endpoint(
                e, fqn_key=fqn_k, raw_key=raw_k, cur_tbl=cur_tbl, cur_raw=cur_raw
            ):
                matched.append(e)
        return matched

    dirs_to_walk = ["upstream", "downstream"] if direction == "both" else [direction]
    for walk_dir in dirs_to_walk:
        queue: deque[tuple[str | None, str, str | None, int]] = deque(
            [(root_table_fqn, root_table_fqn, norm_col, 0)]
        )
        best_depth: dict[str, int] = {root_id: 0}
        while queue:
            cur_tbl, cur_raw, cur_col, depth = queue.popleft()
            if depth >= hops:
                continue
            for e in _step_edges(cur_tbl, cur_raw, cur_col, walk_dir):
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
    b3_statements: list[dict[str, Any]] = []
    diags: list[dict[str, Any]] = []
    seen_diags: set[str] = set()
    for t in selected_tasks:
        for s in t.get("b3_statements", []):
            if isinstance(s, dict):
                b3_statements.append(s)
        for d in t.get("diagnostics", []):
            if isinstance(d, dict):
                dk = _sha256_json(d)
                if dk not in seen_diags:
                    seen_diags.add(dk)
                    diags.append(d)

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
