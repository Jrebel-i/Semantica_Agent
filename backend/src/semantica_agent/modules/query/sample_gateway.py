"""Restricted Presto partition lookup and single-submit personal DTB transport."""

from __future__ import annotations

import inspect
import re
import time
from collections.abc import Callable
from contextlib import nullcontext
from datetime import date
from typing import Protocol

from semantica_agent.config import DTB_DATA_SOURCES, Settings
from semantica_agent.modules.warehouse.gateway import (
    AGENT_KEY_PATTERN,
    QUERY_KEY_PATTERN,
    DtbGatewayError,
    HttpDtbGatewayClient,
    PollQueryResult,
    SubmitQueryResult,
)

from .result_input import check_completed


class PersonalGateway(Protocol):
    def submit_personal_query(
        self,
        *,
        agent_key: str,
        sql: str,
        env_id: int,
        data_source: str,
        default_limit: int,
    ) -> SubmitQueryResult: ...

    def poll_query_result(self, *, agent_key: str, query_key: str) -> PollQueryResult: ...


_IDENTIFIER = re.compile(r"[A-Za-z0-9_]+")
_VALUE = r"(?:[0-9]+|[0-9]{4}-[0-9]{2}-[0-9]{2})"


def _partition_pattern(columns: list[str]) -> str:
    if (
        not columns
        or not all(_IDENTIFIER.fullmatch(c) for c in columns)
        or len(set(c.lower() for c in columns)) != len(columns)
    ):
        raise ValueError("Invalid partition columns")
    return "/".join(f"{column}={_VALUE}" for column in columns)


def latest_partition_sql(fqn: str, columns: list[str], *, catalog_by_type: bool = False) -> str:
    """Prove a total order before MAX. Never discard malformed newer candidates."""
    parts = fqn.split(".")
    if len(parts) != 3 or not all(_IDENTIFIER.fullmatch(c) for c in parts):
        raise ValueError("Invalid partition table")
    catalog, database, table = parts
    # Doris snapshots derive the catalog name from catalog_type. This metadata
    # schema has neither catalog_name nor is_deleted.
    if catalog_by_type and catalog.lower() != "hive":
        raise ValueError("Expected a Hive metadata table")
    scope = "" if catalog_by_type else f"t.catalog_name = '{catalog}' AND t.is_deleted = 0 AND "
    pattern = _partition_pattern(columns)
    checks = []
    for index in range(1, len(columns) + 1):
        value = f"split_part(split_part(p.partition_name, '/', {index}), '=', 2)"
        # Uniform fixed-width numbers or ISO dates compare in lexicographic order.
        checks.extend(
            [
                f"COUNT(DISTINCT length({value})) = 1",
                f"COUNT(DISTINCT strpos({value}, '-')) = 1",
                f"COUNT_IF(strpos({value}, '-') = 0 OR "
                f"try_cast({value} AS date) IS NOT NULL) = COUNT(*)",
            ]
        )
    predicates = " AND ".join(checks)
    return (
        "SELECT MAX(p.partition_name) AS partition_name "
        "FROM mysql.data_tool_box_emr.metadata_table t "
        "LEFT JOIN mysql.data_tool_box_emr.metadata_partition p ON t.table_id = p.table_id "
        f"WHERE {scope}t.database_name = '{database}' "
        f"AND t.table_name = '{table}' AND t.catalog_type = 'HIVE' "
        "AND t.status = '在用' "
        "HAVING COUNT(DISTINCT t.table_id) = 1 "
        "AND COUNT(DISTINCT p.partition_name) = COUNT(*) "
        f"AND COUNT_IF(regexp_like(p.partition_name, '^{pattern}\\z')) = COUNT(*) "
        f"AND {predicates}"
    )


def _check_page(result):
    check_completed(result)
    if (
        not result.inline_rows_valid
        or result.total_count not in (None, len(result.rows))
        or result.pages_expected not in (None, 1)
    ):
        raise ValueError("Incomplete personal query result")


def submitted_key(result):
    if (
        not isinstance(result, SubmitQueryResult)
        or result.raw_status != "200"
        or not isinstance(result.query_key, str)
        or not QUERY_KEY_PATTERN.fullmatch(result.query_key)
    ):
        raise ValueError("Invalid submission")
    return result.query_key


def resolve_latest(columns: list[str], result: PollQueryResult) -> dict[str, str]:
    """Accept one complete aggregate row, with every partition key in catalog order."""
    _check_page(result)
    if (
        result.columns != ["partition_name"]
        or len(result.rows) != 1
        or not isinstance(result.rows[0], dict)
        or set(result.rows[0]) != {"partition_name"}
    ):
        raise ValueError("Incomplete partition evidence")
    name = result.rows[0]["partition_name"]
    if not isinstance(name, str) or not re.fullmatch(_partition_pattern(columns), name):
        raise ValueError("Invalid partition evidence")
    values = dict(item.split("=") for item in name.split("/"))
    for value in values.values():
        if "-" in value:
            date.fromisoformat(value)
    return values


def _remaining(deadline: float) -> float:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise DtbGatewayError(
            category="timeout",
            code="DTB_QUERY_TIMEOUT",
            message="Personal query deadline exceeded",
            status_code=504,
        )
    return remaining


def run_query(
    gateway: PersonalGateway,
    settings: Settings,
    sql: str,
    dialect: str,
    limit: int,
    authorize: Callable[[str], str],
    deadline: float,
    *,
    submit_boundary=None,
) -> PollQueryResult:
    """Authorize each request separately. Never retry a submission with an unknown outcome."""
    source = DTB_DATA_SOURCES[dialect]
    query_key = None
    while True:
        _remaining(deadline)
        entering = (
            submit_boundary()
            if query_key is None and submit_boundary is not None
            else nullcontext(None)
        )
        with entering as boundary:
            on_dispatch = None
            if boundary is not None:
                key, on_dispatch = boundary
            else:
                key = authorize("submit" if query_key is None else "poll")
            if not isinstance(key, str) or not AGENT_KEY_PATTERN.fullmatch(key):
                raise DtbGatewayError(
                    category="auth_error",
                    code="DTB_GATEWAY_AUTH_FAILED",
                    message="Invalid personal credential",
                    status_code=412,
                )
            remaining = _remaining(deadline)
            client = (
                gateway.with_timeout(remaining)
                if isinstance(gateway, HttpDtbGatewayClient)
                else gateway
            )
            try:
                if query_key is None:
                    extra = {}
                    if on_dispatch is not None:
                        sig = inspect.signature(client.submit_personal_query)
                        if "on_dispatch" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD
                            for p in sig.parameters.values()
                        ):
                            extra["on_dispatch"] = on_dispatch
                    submitted = client.submit_personal_query(
                        agent_key=key,
                        sql=sql,
                        env_id=settings.dtb_gateway_env,
                        data_source=source,
                        default_limit=limit,
                        **extra,
                    )
                    query_key = submitted_key(submitted)
                    continue
                result = client.poll_query_result(agent_key=key, query_key=query_key)
                if not isinstance(result, PollQueryResult):
                    raise ValueError("Invalid polling result")
                remaining = _remaining(deadline)
                if result.completed:
                    _check_page(result)
                    return result
            except DtbGatewayError as exc:
                raise DtbGatewayError(
                    category=exc.category,
                    code=exc.code,
                    status_code=exc.status_code,
                    message="Personal query failed",
                ) from None
            except (OSError, ValueError, TypeError):
                if query_key is None:
                    raise DtbGatewayError(
                        category="submit_unknown",
                        code="DTB_SUBMIT_OUTCOME_UNKNOWN",
                        message="Submission outcome unknown",
                    ) from None
                raise DtbGatewayError(
                    category="business_error",
                    code="DTB_POLL_FAILED",
                    message="Personal query poll failed",
                ) from None
        time.sleep(min(remaining, settings.dtb_pull_poll_interval_seconds))
