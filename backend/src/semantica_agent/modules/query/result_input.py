"""Verify the complete personal result before any file or preview is published."""

import csv
import io
import math
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from semantica_agent.modules.warehouse.gateway import DownloadedArtifact, PollQueryResult


def _require(condition):
    if not condition:
        raise ValueError("查询结果不完整或无法核验")


def _metadata(report):
    total = report.total_count
    _require(total is None or type(total) is int and total >= 0)
    _require(report.truncated is False and isinstance(report.rows, list))
    expected, received = report.pages_expected, report.pages_received
    if expected is not None or received is not None:
        _require(type(expected) is int and expected > 0)
        if isinstance(received, list):
            _require(
                len(received) == expected
                and all(type(p) is int and p == i for i, p in enumerate(received, 1))
            )
        else:
            _require(type(received) is int and received == expected)
    _check_columns(report.columns)


def _check_columns(names):
    _require(
        isinstance(names, list)
        and all(isinstance(n, str) and n and n == n.strip() and n.isprintable() for n in names)
    )
    _require(len(set(n.casefold() for n in names)) == len(names))


def check_completed(poll: PollQueryResult) -> None:
    _require(isinstance(poll, PollQueryResult) and poll.completed is True)
    _require(
        type(poll.progress) in (float, int) and poll.progress >= 1 and poll.progress != math.inf
    )
    _metadata(poll)
    _require(type(poll.inline_rows_valid) is bool)
    _require(poll.total_count is None or poll.total_count >= len(poll.rows))


def needs_attachment(poll: PollQueryResult) -> bool:
    check_completed(poll)
    return not (poll.columns and poll.inline_rows_valid and poll.total_count == len(poll.rows))


_BITS = {"TINYINT": 8, "SMALLINT": 16, "INT": 32, "INTEGER": 32, "BIGINT": 64, "LARGEINT": 128}
_DECIMALS = {"DECIMAL", "FLOAT", "DOUBLE", "REAL"}
_NUMBER = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")


def _declared(kind):
    _require(isinstance(kind, str))
    kind = kind.strip().upper()
    match = re.fullmatch(r"(\w+)(?:\(\s*([0-9]{1,8})(?:\s*,\s*([0-9]{1,3}))?\s*\))?", kind)
    if not kind:
        return ("", None, None)
    _require(match)
    name, first, second = match.groups()
    size = int(first) if first else None
    scale = int(second) if second else None
    if name in {"DECIMAL", "NUMERIC", "DECIMALV2", "DECIMALV3"}:
        _require(size is None or 0 < size <= 76 and (scale or 0) <= size)
        return "DECIMAL", size, scale or 0
    _require(scale is None)
    if name in {"VARCHAR", "CHAR"}:
        _require(size is None or size > 0)
    elif name in {"DATETIME", "TIMESTAMP"}:
        _require(size is None or size <= 9)
    else:
        _require(
            size is None
            and (
                name in _BITS
                or name in {"BOOLEAN", "BOOL", "STRING", "TEXT", "DATE", "FLOAT", "DOUBLE", "REAL"}
            )
        )
    return name, size, None


def _checked_decimal(number, size=None, scale=None):
    # Bound fixed-point expansion of values such as 1e999999999 in an export.
    exponent = number.as_tuple().exponent
    _require(number.is_finite() and abs(exponent) <= 4096)
    if size:
        _require(exponent >= -scale and (not number or number.adjusted() < size - scale))
    return number


def _convert(value, definition):
    name, size, scale = definition
    if value is None:
        return None
    kind = type(value)
    _require(kind in (str, bool, int, Decimal))
    if kind is str:
        _require("\x00" not in value)
        value.encode("utf-8")
    if not name:
        return _checked_decimal(value) if kind is Decimal else value
    if name in _BITS:
        _require(kind is int or kind is str and re.fullmatch(r"[+-]?[0-9]+", value))
        number = int(value)
        bound = 1 << (_BITS[name] - 1)
        _require(-bound <= number < bound)
        return number
    if name in _DECIMALS:
        _require(kind in (int, Decimal) or kind is str and _NUMBER.fullmatch(value))
        return _checked_decimal(Decimal(value), size, scale)
    if name in {"BOOLEAN", "BOOL"}:
        _require(kind in (str, int, bool) and str(value).lower() in ("true", "false", "1", "0"))
        return str(value).lower() in ("true", "1")
    _require(kind is str)
    if name == "DATE":
        _require(re.fullmatch(r"\d{4}-\d\d-\d\d", value))
        date.fromisoformat(value)
    elif name in {"DATETIME", "TIMESTAMP"}:
        _require(re.fullmatch(r"\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:\.\d{1,9})?", value))
        datetime.fromisoformat(value)
        _require(size is None or len(value.partition(".")[2]) <= size)
    else:
        _require(size is None or len(value) <= size)
    return value


def _rows(names, rows, types):
    _require(isinstance(types, list) and (not types or len(types) == len(names)))
    schema = dict(zip(names, map(_declared, types or [""] * len(names)), strict=True))
    kinds = {}
    converted = []
    for row in rows:
        _require(isinstance(row, dict) and row.keys() == schema.keys())
        record = {}
        for key, definition in schema.items():
            value = _convert(row[key], definition)
            if value is not None:
                _require(kinds.setdefault(key, type(value)) is type(value))
            record[key] = value
        converted.append(record)
    return converted


def csv_records(stream, expected):
    """Both download paths preserve blank records and check every physical row width."""
    reader = csv.reader(stream, strict=True)
    names = next(reader, None)
    _require(names and (not expected or names == expected))
    if not expected:
        _check_columns(names)
    return names, (dict(zip(names, row, strict=True)) for row in reader)


def _csv(file):
    _require(isinstance(file, DownloadedArtifact))
    _metadata(file)
    _require(file.columns and isinstance(file.content_bytes, bytes))
    _require(sha256(file.content_bytes).hexdigest() == file.sha256)
    _require(
        isinstance(file.content_disposition, str)
        and file.content_disposition.split(";")[0].strip().lower() == "attachment"
    )
    _require(
        isinstance(file.content_type, str)
        and file.content_type.split(";")[0].strip().lower()
        in {"text/csv", "application/csv", "application/octet-stream"}
    )
    with io.TextIOWrapper(
        io.BytesIO(file.content_bytes), encoding="utf-8-sig", newline=""
    ) as stream:
        _, records = csv_records(stream, file.columns)
        for raw, row in zip(records, file.rows, strict=True):
            _require(raw == row)


def _check_preview(expected, actual):
    for name, value in expected.items():
        cell = actual[name]
        if isinstance(cell, str) and value is not None:
            _require(str(value) == cell)
        else:
            _require(type(cell) is type(value) and cell == value)


def _verified_rows(
    poll: PollQueryResult, attachment: DownloadedArtifact | None
) -> tuple[list[str], list[dict]]:
    required = needs_attachment(poll)
    if attachment is None:
        _require(not required)
        return poll.columns, _rows(poll.columns, poll.rows, poll.column_types)
    _csv(attachment)
    _require(not poll.columns or poll.columns == attachment.columns)
    _require(
        {n for n in (poll.total_count, attachment.total_count) if n is not None}
        == {len(attachment.rows)}
    )
    _require(
        len({n for n in (poll.pages_expected, attachment.pages_expected) if n is not None}) <= 1
    )
    names = attachment.columns
    rows = _rows(names, attachment.rows, poll.column_types)
    if poll.rows:
        _require(poll.inline_rows_valid and len(poll.rows) <= len(rows))
        for index, row in enumerate(_rows(names, poll.rows, poll.column_types)):
            _check_preview(row, rows[index])
    return names, rows


def verified_rows(
    poll: PollQueryResult, attachment: DownloadedArtifact | None
) -> tuple[list[str], list[dict]]:
    """Reject all unverified results without repeating values in errors or logs."""
    try:
        return _verified_rows(poll, attachment)
    except (ValueError, InvalidOperation, OverflowError, TypeError, csv.Error):
        pass
    raise ValueError("查询结果不完整或无法核验")
