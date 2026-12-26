"""AI Gov DTB Gateway client protocol, approved metadata templates, and integrity helpers."""

from __future__ import annotations

import copy
import csv
import hashlib
import http.client
import io
import json
import math
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from semantica_agent.config import DTB_DATA_SOURCES, Settings

QUERY_KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
SCOPE_ENTRY_PATTERN = re.compile(r"^[a-zA-Z0-9_]+(\.[a-zA-Z0-9_]+)?$")
AGENT_KEY_PATTERN = re.compile(r"^[\x21-\x7e]{4,512}$")

APPROVED_TEMPLATE_IDS = frozenset({"metadata_tables_v1", "metadata_tasks_v1"})
_FORBIDDEN_SQL_KEYWORDS = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|TRUNCATE|CREATE|MERGE|GRANT|REVOKE|CALL|EXEC)\b",
    re.IGNORECASE,
)
_SINGLE_QUOTED_LITERAL = re.compile(r"'[^']*'")
_FROM_OR_JOIN_TARGET = re.compile(r"\b(?:FROM|JOIN)\s+([a-zA-Z0-9_.]+)", re.IGNORECASE)
_THREE_PART_IDENT = re.compile(r"\b([a-zA-Z0-9_]+\.[a-zA-Z0-9_]+\.[a-zA-Z0-9_]+)\b")


class DtbGatewayError(RuntimeError):
    """Structured AI Gov DTB gateway error preserving stage-level category without secret leaks."""

    def __init__(
        self,
        *,
        category: str,
        code: str,
        message: str,
        status_code: int = 502,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.code = code
        self.message = message
        self.status_code = status_code


def _scope_error(message: str) -> DtbGatewayError:
    return DtbGatewayError(
        category="scope_invalid", code="VALIDATION_ERROR", message=message, status_code=422
    )


def _auth_failure(message: str, *, status_code: int = 502) -> DtbGatewayError:
    return DtbGatewayError(
        category="auth_error",
        code="DTB_GATEWAY_AUTH_FAILED",
        message=message,
        status_code=status_code,
    )


def _template_violation(message: str) -> DtbGatewayError:
    return DtbGatewayError(
        category="template_violation",
        code="DTB_TEMPLATE_NOT_APPROVED",
        message=message,
        status_code=403,
    )


def _unknown_submit(message: str) -> DtbGatewayError:
    return DtbGatewayError(
        category="submit_unknown", code="DTB_SUBMIT_OUTCOME_UNKNOWN", message=message
    )


def _rejected_submit(message: str) -> DtbGatewayError:
    return DtbGatewayError(category="business_error", code="DTB_SUBMIT_REJECTED", message=message)


def _poll_failure(message: str) -> DtbGatewayError:
    return DtbGatewayError(category="business_error", code="DTB_POLL_FAILED", message=message)


def _download_failure(message: str) -> DtbGatewayError:
    return DtbGatewayError(
        category="incomplete_download", code="DTB_INCOMPLETE_DOWNLOAD", message=message
    )


@dataclass(frozen=True, slots=True)
class SubmitQueryResult:
    """Result returned by POST /async-execute."""

    query_key: str
    raw_status: str = "200"


@dataclass(frozen=True, slots=True)
class PollQueryResult:
    """Normalized polling response returned by GET /result/{query_key}."""

    completed: bool
    progress: float
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    total_count: int | None = None
    pages_received: list[int] | int | None = None
    pages_expected: int | None = None
    truncated: bool = False
    inline_rows_valid: bool = True
    column_types: list[str] = field(default_factory=list)


@dataclass(frozen=True, slots=True)
class DownloadedArtifact:
    """Downloaded attachment bytes, digest, normalized rows, and completeness metadata."""

    content_bytes: bytes
    sha256: str
    content_disposition: str
    content_type: str
    rows: list[dict[str, Any]] = field(default_factory=list)
    columns: list[str] = field(default_factory=list)
    total_count: int | None = None
    pages_received: list[int] | int | None = None
    pages_expected: int | None = None
    truncated: bool = False


class DtbGatewayClient(Protocol):
    """Protocol implemented by HTTP and fake test DTB Gateway clients."""

    def submit_async_query(
        self,
        *,
        agent_key: str,
        template_id: str,
        sql: str,
        env_id: int,
        data_source: str,
        default_limit: int = 0,
    ) -> SubmitQueryResult:
        """Submit an approved metadata template query via POST /async-execute."""
        ...

    def poll_query_result(
        self,
        *,
        agent_key: str,
        query_key: str,
    ) -> PollQueryResult:
        """Poll query execution status via GET /result/{query_key}."""
        ...

    def download_query_artifact(
        self,
        *,
        agent_key: str,
        query_key: str,
        fmt: str = "json",
    ) -> DownloadedArtifact:
        """Download result artifact via GET /download/{query_key}?format=..."""
        ...


def normalize_scope_entries(entries: Sequence[str]) -> list[str]:
    """Validate and canonicalize `catalog` or `catalog.database` whitelist entries."""
    cleaned: list[str] = []
    for raw in entries:
        item = str(raw).strip()
        if not item:
            continue
        if not SCOPE_ENTRY_PATTERN.fullmatch(item):
            raise _scope_error(f"Invalid catalog whitelist entry '{item}'")
        cleaned.append(item)
    return list(dict.fromkeys(cleaned)) if len(cleaned) > 1 else cleaned


def _required_scope(whitelist: Sequence[str]) -> list[str]:
    entries = normalize_scope_entries(whitelist)
    if not entries:
        raise _scope_error("At least one authorized catalog or catalog.database scope is required")
    return entries


def _build_scope_predicate(catalog_whitelist: Sequence[str], *, table_alias: str) -> str:
    clauses: list[str] = []
    for entry in _required_scope(catalog_whitelist):
        if "." in entry:
            catalog_name, db_name = entry.split(".", 1)
            clauses.append(
                f"({table_alias}.catalog_name = '{catalog_name}' "
                f"AND {table_alias}.database_name = '{db_name}')"
            )
        else:
            clauses.append(f"{table_alias}.catalog_name = '{entry}'")
    return "(" + " OR ".join(clauses) + ")"


def _doris_scope(entries: Sequence[str]) -> str:
    """The Doris metadata catalog stores uppercase catalog types, not names."""
    clauses = []
    for entry in normalize_scope_entries(entries):
        catalog, _, database = entry.partition(".")
        clause = f"t.catalog_type = '{catalog.upper()}'"
        if database:
            clause += f" AND t.database_name = '{database}'"
        clauses.append(f"({clause})")
    if not clauses:
        raise _scope_error("Missing metadata scope")
    return "t.status = '在用' AND (" + " OR ".join(clauses) + ")"


def build_metadata_tables_sql(
    catalog_whitelist: Sequence[str], *, data_source: str = DTB_DATA_SOURCES["presto"]
) -> str:
    """Build the approved metadata-only table & column extraction SQL template."""
    if data_source == "doris_ai":
        return (
            "SELECT COUNT(*) OVER () AS dtb_row_count, "
            "ROW_NUMBER() OVER (ORDER BY t.table_id, c.seq_no, c.column_name) AS dtb_row_no, "
            "t.table_id, LOWER(t.catalog_type) AS catalog_name, t.database_name, "
            "t.table_name, t.comment AS table_comment, t.output_task_id, c.column_name, "
            "c.column_type AS data_type, c.column_comment, c.column_business_comment, c.seq_no "
            "FROM mysql.data_tool_box_emr.metadata_table t "
            "LEFT JOIN mysql.data_tool_box_emr.metadata_column c ON t.table_id = c.table_id "
            f"WHERE {_doris_scope(catalog_whitelist)} "
            "ORDER BY dtb_row_no"
        )
    scope_sql = _build_scope_predicate(catalog_whitelist, table_alias="t")
    return (
        "SELECT t.table_id, t.catalog_name, t.database_name, t.table_name, "
        "t.table_comment, t.table_layer, t.partition_column_list, t.output_task_id, "
        "c.column_name, c.data_type, c.column_comment, c.column_business_comment, "
        "c.seq_no, c.is_nullable "
        "FROM mysql.data_tool_box_emr.metadata_table t "
        "LEFT JOIN mysql.data_tool_box_emr.metadata_column c ON t.table_id = c.table_id "
        f"WHERE t.is_deleted = 0 AND {scope_sql} "
        "ORDER BY t.catalog_name, t.database_name, t.table_name, c.seq_no"
    )


def build_metadata_tasks_sql(
    catalog_whitelist: Sequence[str], *, data_source: str = DTB_DATA_SOURCES["presto"]
) -> str:
    """Build the approved task-version metadata SQL (rank before status=2 filter)."""
    entries = _required_scope(catalog_whitelist)
    if data_source == "doris_ai":
        return (
            "SELECT COUNT(*) OVER () AS dtb_row_count, "
            "ROW_NUMBER() OVER (ORDER BY ranked.task_id) AS dtb_row_no, "
            "ranked.task_id, ranked.version_id, ranked.task_name, ranked.task_type, "
            "ranked.task_src, ranked.task_conf, ranked.upstream_tasks, ranked.output_table_name, "
            "ranked.modified_time, p.project_name FROM ("
            "SELECT tv.task_id, tv.version_id, tv.task_name, tv.task_type_id AS task_type, "
            "tv.status, tv.task_src, tv.task_conf, tv.upstream_tasks, tv.output_table_name, "
            "tv.modify_time AS modified_time, tv.project_id, "
            "ROW_NUMBER() OVER (PARTITION BY tv.task_id ORDER BY "
            "tv.modify_time DESC, tv.version_id DESC) AS rn "
            "FROM mysql.data_tool_box_emr.task_version tv "
            "WHERE tv.status <> 1 AND tv.task_type_id <> 4 AND tv.task_id IN ("
            "SELECT t.output_task_id FROM mysql.data_tool_box_emr.metadata_table t "
            f"WHERE {_doris_scope(entries)})) ranked "
            "LEFT JOIN mysql.data_tool_box_emr.project p ON ranked.project_id = p.project_id "
            "WHERE ranked.rn = 1 AND ranked.status = 2 ORDER BY ranked.task_id"
        )
    db_names = sorted({e.split(".", 1)[1] for e in entries if "." in e})
    catalog_names = sorted({e.split(".", 1)[0] for e in entries})
    scope_hint = (
        f"p.project_name IN ({', '.join(repr(n) for n in db_names)})"
        if db_names
        else f"p.catalog_name IN ({', '.join(repr(c) for c in catalog_names)})"
    )
    return (
        "SELECT ranked.task_id, ranked.version_id, ranked.task_name, ranked.task_type, "
        "ranked.task_src, ranked.task_conf, ranked.upstream_tasks, ranked.output_table_name, "
        "ranked.modified_time, p.project_name "
        "FROM ("
        "SELECT tv.task_id, tv.version_id, tv.task_name, tv.task_type, tv.status, "
        "tv.task_src, tv.task_conf, tv.upstream_tasks, tv.output_table_name, tv.modified_time, "
        "tv.project_id, "
        "ROW_NUMBER() OVER (PARTITION BY tv.task_id ORDER BY "
        "tv.modified_time DESC, tv.version_id DESC) AS rn "
        "FROM mysql.data_tool_box_emr.task_version tv "
        "WHERE tv.status <> 1 AND tv.task_type <> 4"
        ") ranked "
        "INNER JOIN mysql.data_tool_box_emr.project p ON ranked.project_id = p.project_id "
        f"WHERE ranked.rn = 1 AND ranked.status = 2 AND {scope_hint} "
        "ORDER BY ranked.task_id"
    )


def assert_approved_metadata_template(template_id: str, sql: str) -> None:
    """Enforce that ONLY approved metadata-only SQL templates execute with Project Pull Key."""
    if template_id not in APPROVED_TEMPLATE_IDS:
        raise _template_violation(
            f"Template '{template_id}' is not an approved metadata pull template"
        )
    cleaned = sql.strip()
    if not cleaned.upper().startswith("SELECT "):
        raise _template_violation("Metadata pull query must be a single SELECT statement")
    if ";" in cleaned or "--" in cleaned or "/*" in cleaned:
        raise _template_violation(
            "Metadata pull SQL contains forbidden statement separators or comments"
        )
    sql_without_literals = _SINGLE_QUOTED_LITERAL.sub("''", cleaned)
    if _FORBIDDEN_SQL_KEYWORDS.search(sql_without_literals):
        raise _template_violation(
            "Metadata pull SQL contains forbidden write or administrative keywords"
        )
    if "dimensions" in sql_without_literals.lower():
        raise _template_violation(
            "Project Pull Key is forbidden from querying dimension business tables"
        )
    targets = _FROM_OR_JOIN_TARGET.findall(sql_without_literals) + _THREE_PART_IDENT.findall(
        sql_without_literals
    )
    for target in targets:
        lower = target.lower()
        if "." not in lower and lower in {"ranked", "t", "c", "tv", "p"}:
            continue
        if not lower.startswith("mysql.data_tool_box_emr."):
            raise _template_violation(f"Unapproved metadata table reference '{target}'")


def _validate_agent_key(agent_key: str) -> str:
    cleaned = agent_key.strip()
    if not AGENT_KEY_PATTERN.fullmatch(cleaned):
        raise _auth_failure(
            "Invalid Project Service Pull Key format for X-Agent-Key", status_code=412
        )
    return cleaned


def _validate_query_key(query_key: str) -> str:
    cleaned = query_key.strip()
    if not QUERY_KEY_PATTERN.fullmatch(cleaned):
        raise DtbGatewayError(
            category="business_error",
            code="DTB_INVALID_QUERY_KEY",
            message="Gateway query identifier format is invalid",
            status_code=502,
        )
    return cleaned


def _unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate result keys")
    return result


def _read_table(raw_columns, raw_rows, error):
    """Never drop a malformed row or shift positional values past a broken header."""
    if (
        not isinstance(raw_rows, list)
        or raw_columns is not None
        and not isinstance(raw_columns, list)
    ):
        raise error("Malformed DTB result")
    columns = []
    for item in raw_columns or ():
        if isinstance(item, dict) and item.get("name") is not None:
            columns.append(str(item["name"]))
        elif isinstance(item, str):
            columns.append(item)
        else:
            raise error("Malformed DTB result")
    if len(set(columns)) != len(columns):
        raise error("Duplicate DTB result columns")
    rows = []
    for row in raw_rows:
        if isinstance(row, dict):
            rows.append(row)
        elif isinstance(row, list):
            cells = {
                (columns[idx] if idx < len(columns) else f"col_{idx}"): value
                for idx, value in enumerate(row)
            }
            if len(cells) != len(row):
                raise error("Duplicate DTB result columns")
            rows.append(cells)
        else:
            raise error("Malformed DTB result")
    return columns, rows


def _pagination(inner: dict, error) -> dict[str, Any]:
    """Parse both sources of completeness evidence without rounding or dropping bad counts."""

    def count(raw):
        if type(raw) not in (int, str) or not re.fullmatch(r"[0-9]+", str(raw)):
            raise ValueError
        return int(raw)

    try:
        received = inner.get("pagesReceived")
        if isinstance(received, list):
            received = [count(x) for x in received]
        elif received is not None and type(received) is not int:
            raise ValueError
        return dict(
            pages_received=received,
            total_count=count(inner["totalCount"]) if inner.get("totalCount") is not None else None,
            pages_expected=count(inner["pagesExpected"])
            if inner.get("pagesExpected") is not None
            else None,
            truncated=bool(inner.get("truncated", False)),
        )
    except ValueError as exc:
        raise error("Malformed DTB result") from exc


def _is_auth_status(status_str: str, message: str = "") -> bool:
    if status_str in {"401", "403", "503"}:
        return True
    lower = message.lower()
    return any(
        token in lower for token in ("unauthorized", "forbidden", "invalid key", "access denied")
    )


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    """Never forward X-Agent-Key or issue a second request on a redirect."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class HttpDtbGatewayClient:
    """AI Gov DTB Gateway HTTP client implementing submit, poll, and download verification."""

    def __init__(self, settings: Settings, *, timeout_seconds: float = 15.0) -> None:
        self._base_url = settings.dtb_gateway_base_url.rstrip("/")
        self._timeout = timeout_seconds
        self.personal_results = False

    def with_timeout(self, seconds: float) -> HttpDtbGatewayClient:
        """Cap one request without changing the shared client."""
        client = copy.copy(self)
        client._timeout = min(seconds, self._timeout)
        return client

    def _open(self, request: urllib.request.Request):
        return urllib.request.build_opener(_RejectRedirects).open(request, timeout=self._timeout)

    def submit_async_query(
        self,
        *,
        agent_key: str,
        template_id: str,
        sql: str,
        env_id: int,
        data_source: str,
        default_limit: int = 0,
    ) -> SubmitQueryResult:
        validated_key = _validate_agent_key(agent_key)
        assert_approved_metadata_template(template_id, sql)
        return self._submit(validated_key, sql, env_id, data_source, default_limit)

    def submit_personal_query(
        self,
        *,
        agent_key: str,
        sql: str,
        env_id: int,
        data_source: str,
        default_limit: int,
        on_dispatch: Callable[[], None] | None = None,
    ) -> SubmitQueryResult:
        """Enter under the worker's authorization lock, release before any network I/O."""
        if not AGENT_KEY_PATTERN.fullmatch(agent_key):
            raise _auth_failure("Invalid personal credential", status_code=412)
        if on_dispatch is not None:
            on_dispatch()
        try:
            return self._submit(agent_key, sql, env_id, data_source, default_limit)
        except DtbGatewayError as exc:
            raise DtbGatewayError(
                category=exc.category, code=exc.code, message="Personal query submission failed"
            ) from None

    def _submit(
        self, validated_key: str, sql: str, env_id: int, data_source: str, default_limit: int
    ) -> SubmitQueryResult:

        body = json.dumps(
            {
                "env": env_id,
                "dataSource": data_source,
                "sql": sql,
                "defaultLimit": default_limit,
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            f"{self._base_url}/async-execute",
            data=body,
            headers={
                "Content-Type": "application/json",
                "Accept": "application/json",
                "X-Agent-Key": validated_key,
            },
            method="POST",
        )
        try:
            with self._open(req) as resp:
                raw_body = resp.read()
                http_status = int(resp.status)
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8-sig", errors="replace")
            if exc.code in {401, 403, 503}:
                raise _auth_failure(
                    f"DTB gateway rejected submit authorization (HTTP {exc.code})"
                ) from exc
            if exc.code >= 500:
                raise _unknown_submit(
                    f"DTB gateway returned ambiguous server error (HTTP {exc.code})"
                ) from exc
            raise _rejected_submit(
                f"DTB gateway submit error (HTTP {exc.code}): {err_body[:160]}"
            ) from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise _unknown_submit(
                "DTB gateway connection failed during submit; outcome is unknown"
            ) from exc

        try:
            raw_text = raw_body.decode("utf-8-sig")
            if not raw_text.strip() or http_status >= 500:
                raise _unknown_submit("DTB gateway returned an empty response on submit")
            payload = json.loads(raw_text, object_pairs_hook=_unique_keys)
        except ValueError as exc:
            raise _unknown_submit("DTB gateway returned malformed JSON on submit") from exc

        if not isinstance(payload, dict):
            raise _unknown_submit("Unexpected JSON payload structure on submit")

        outer = payload.get("data")
        target = outer if isinstance(outer, dict) else payload
        status_val = target.get("status")
        if status_val is not None and str(status_val) != "200":
            err_msg = str(target.get("message") or target.get("errorMessage") or "Submit failed")
            if _is_auth_status(str(status_val), err_msg):
                raise _auth_failure(f"DTB gateway auth failed ({status_val}): {err_msg}")
            raise _rejected_submit(f"DTB submit returned business status {status_val}: {err_msg}")

        inner = target.get("data") if isinstance(target.get("data"), dict) else target
        if inner.get("errorMessage") or target.get("errorMessage"):
            raise _rejected_submit("DTB submit returned an error")
        raw_qk = inner.get("queryKey") or inner.get("queryId")
        if not isinstance(raw_qk, str) or not QUERY_KEY_PATTERN.fullmatch(raw_qk):
            raise _unknown_submit("DTB submit succeeded without a valid queryKey")
        return SubmitQueryResult(query_key=raw_qk.strip(), raw_status=str(status_val or "200"))

    def poll_query_result(
        self,
        *,
        agent_key: str,
        query_key: str,
    ) -> PollQueryResult:
        validated_key = _validate_agent_key(agent_key)
        validated_qk = _validate_query_key(query_key)
        req = urllib.request.Request(
            f"{self._base_url}/result/{validated_qk}",
            headers={"Accept": "application/json", "X-Agent-Key": validated_key},
            method="GET",
        )
        try:
            with self._open(req) as resp:
                raw_body = resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403, 503}:
                raise _auth_failure(
                    f"DTB gateway rejected poll authorization (HTTP {exc.code})"
                ) from exc
            raise _poll_failure(f"DTB gateway poll failed with HTTP {exc.code}") from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise DtbGatewayError(
                category="poll_transient",
                code="DTB_GATEWAY_UNREACHABLE",
                message="DTB gateway poll request failed transiently",
            ) from exc

        try:
            raw_text = raw_body.decode("utf-8-sig")
            payload = json.loads(
                raw_text,
                parse_float=Decimal if self.personal_results else float,
                object_pairs_hook=_unique_keys,
            )
        except (ValueError, InvalidOperation) as exc:
            raise _poll_failure("DTB gateway poll returned invalid JSON") from exc

        outer = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(outer, dict):
            raise _poll_failure("DTB gateway poll response missing 'data' object")

        status_str = str(outer.get("status", ""))
        if status_str != "200":
            err_msg = str(outer.get("message") or outer.get("errorMessage") or "Poll failed")
            if _is_auth_status(status_str, err_msg):
                raise _auth_failure(
                    f"DTB poll returned business auth error ({status_str}): {err_msg}"
                )
            raise _poll_failure(f"DTB poll returned business status {status_str}: {err_msg}")

        inner = outer.get("data")
        if not isinstance(inner, dict):
            raise _poll_failure("DTB poll response missing inner 'data.data' object")

        err_msg = inner.get("errorMessage")
        if isinstance(err_msg, str) and err_msg.strip():
            error = _auth_failure if _is_auth_status("", err_msg) else _poll_failure
            raise error(err_msg.strip())

        raw_progress = inner.get("progress", 0.0)
        try:
            progress = float(raw_progress)
        except (TypeError, ValueError):
            progress = 0.0

        raw_columns = inner.get("columns")
        column_types = []
        if self.personal_results and isinstance(raw_columns, list):
            for item in raw_columns:
                if isinstance(item, dict):
                    if not isinstance(item.get("name"), str) or not isinstance(
                        item.get("type", ""), str
                    ):
                        raise _poll_failure("Invalid column metadata")
                    column_types.append(item.get("type", ""))
                else:
                    column_types.append("")
        raw_rows = inner.get("data")
        # Incomplete polls can omit inline data. A downloaded attachment must contain a list.
        columns, rows = _read_table(
            raw_columns, [] if raw_rows is None else raw_rows, _poll_failure
        )
        if (
            not math.isfinite(progress)
            or isinstance(raw_progress, bool)
            or (self.personal_results and err_msg is not None and not isinstance(err_msg, str))
        ):
            raise _poll_failure("Malformed DTB result")
        return PollQueryResult(
            completed=progress >= 1.0,
            column_types=column_types,
            inline_rows_valid=isinstance(raw_rows, list)
            and (err_msg is None or isinstance(err_msg, str) and not err_msg.strip())
            and all(not isinstance(row, list) or len(row) == len(columns) for row in raw_rows),
            progress=progress,
            columns=columns,
            rows=rows,
            **_pagination(inner, _poll_failure),
        )

    def stream_personal_csv(self, *, agent_key, query_key, sink, check_time):
        """Spool bounded blocks. A broken transfer never qualifies as a full result."""
        request = urllib.request.Request(
            f"{self._base_url}/download/{_validate_query_key(query_key)}?format=csv",
            headers={"Accept": "text/csv", "X-Agent-Key": _validate_agent_key(agent_key)},
        )
        try:
            with self._open(request) as response:
                headers = response.headers
                if (
                    response.status != 200
                    or headers.get_content_disposition() != "attachment"
                    or headers.get_content_type()
                    not in {"text/csv", "application/csv", "application/octet-stream"}
                    or headers.get("Content-Range")
                ):
                    raise ValueError
                length = headers.get("Content-Length")
                if length is None and not response.chunked:
                    raise http.client.IncompleteRead(b"")
                while block := response.read(65536):
                    check_time()
                    sink.write(block)
                if not sink.tell() or (length is not None and int(length) != sink.tell()):
                    raise http.client.IncompleteRead(b"")
                sink.seek(0)
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403}:
                raise _auth_failure("个人下载授权失败") from exc
            raise _download_failure("下载未完成") from exc
        except (
            urllib.error.URLError,
            http.client.HTTPException,
            ConnectionError,
            TimeoutError,
        ) as exc:
            raise _download_failure("下载中断") from exc

    def download_query_artifact(
        self,
        *,
        agent_key: str,
        query_key: str,
        fmt: str = "json",
    ) -> DownloadedArtifact:
        validated_key = _validate_agent_key(agent_key)
        validated_qk = _validate_query_key(query_key)
        cleaned_fmt = fmt.strip().lower()
        if cleaned_fmt not in {"json", "csv"}:
            raise DtbGatewayError(
                category="business_error",
                code="VALIDATION_ERROR",
                message=f"Unsupported download format '{cleaned_fmt}'",
                status_code=422,
            )

        req = urllib.request.Request(
            f"{self._base_url}/download/{validated_qk}?format={cleaned_fmt}",
            headers={"Accept": "*/*", "X-Agent-Key": validated_key},
            method="GET",
        )
        try:
            with self._open(req) as resp:
                body = resp.read()
                content_disp = str(resp.headers.get("Content-Disposition") or "").strip()
                content_type = str(resp.headers.get("Content-Type") or "").strip()
                content_len_hdr = resp.headers.get("Content-Length")
        except urllib.error.HTTPError as exc:
            if exc.code in {401, 403, 503}:
                raise _auth_failure(
                    f"DTB download rejected authorization (HTTP {exc.code})"
                ) from exc
            raise _download_failure(f"DTB download failed with HTTP {exc.code}") from exc
        except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
            raise _download_failure("DTB download stream interrupted") from exc

        if not content_disp:
            raise _download_failure("DTB download response missing Content-Disposition header")
        if not body:
            raise _download_failure("DTB download returned empty attachment body")
        if content_len_hdr is not None:
            try:
                expected_len = int(content_len_hdr)
            except ValueError as exc:
                raise _download_failure(
                    "DTB download returned invalid Content-Length header"
                ) from exc
            if expected_len != len(body):
                raise _download_failure(
                    f"DTB download truncated: Content-Length={expected_len}, received={len(body)}"
                )

        attachment = dict(
            content_bytes=body,
            sha256=hashlib.sha256(body).hexdigest(),
            content_disposition=content_disp,
            content_type=content_type,
        )
        try:
            text = body.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise _download_failure("DTB attachment contains invalid UTF-8") from exc
        if text.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(text, object_pairs_hook=_unique_keys)
            except ValueError as exc:
                raise _download_failure("DTB JSON attachment is truncated or malformed") from exc

            if isinstance(parsed, dict):
                outer_data = parsed.get("data")
                status_candidate = parsed.get("status")
                if isinstance(outer_data, dict) and outer_data.get("status") is not None:
                    status_candidate = outer_data.get("status")
                err_code = parsed.get("code")
                err_msg = (
                    (outer_data.get("errorMessage") if isinstance(outer_data, dict) else None)
                    or parsed.get("errorMessage")
                    or parsed.get("message")
                )
                if status_candidate is not None and str(status_candidate) != "200":
                    msg_text = str(err_msg or "Gateway error inside attachment")
                    if _is_auth_status(str(status_candidate), msg_text):
                        raise _auth_failure(
                            f"DTB download wrapped auth failure ({status_candidate})"
                        )
                    raise _download_failure(
                        f"DTB download wrapped error status {status_candidate}: {msg_text}"
                    )
                if isinstance(err_code, str) and err_code not in {"OK", "200"}:
                    raise _download_failure(f"DTB download returned error envelope '{err_code}'")

                inner = (
                    outer_data.get("data")
                    if isinstance(outer_data, dict) and isinstance(outer_data.get("data"), dict)
                    else (outer_data if isinstance(outer_data, dict) else parsed)
                )
                columns, rows = _read_table(
                    inner.get("columns"), inner.get("data", inner.get("rows")), _download_failure
                )
                return DownloadedArtifact(
                    **attachment,
                    columns=columns,
                    rows=rows,
                    **_pagination(inner, _download_failure),
                )
            if isinstance(parsed, list):
                _, rows = _read_table(None, parsed, _download_failure)
                return DownloadedArtifact(
                    **attachment, columns=list(rows[0]) if rows else [], rows=rows
                )

        if cleaned_fmt == "csv":
            reader = csv.DictReader(io.StringIO(text))
            rows = list(reader)
            return DownloadedArtifact(
                **attachment, rows=rows, columns=list(reader.fieldnames or [])
            )

        raise _download_failure("DTB attachment content was neither valid JSON nor CSV")
