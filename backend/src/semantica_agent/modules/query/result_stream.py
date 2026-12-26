"""Validate a private CSV spool in bounded blocks while writing the published files."""

import csv
import io
from decimal import InvalidOperation
from itertools import batched

from . import result_input
from .result_input import _require


def _schema(names, types):
    import pyarrow as pa

    fields = []
    stringify = []
    definitions = {}
    _require(not types or len(types) == len(names))
    for name, kind in zip(names, types or [""] * len(names), strict=True):
        definitions[name] = result_input._declared(kind)
        base, size, scale = definitions[name]
        if base in result_input._BITS:
            dtype = pa.int64() if result_input._BITS[base] <= 64 else pa.decimal256(39, 0)
        elif base in {"BOOL", "BOOLEAN"}:
            dtype = pa.bool_()
        elif base == "DECIMAL" and size:
            dtype = (pa.decimal128 if size <= 38 else pa.decimal256)(size, scale)
        else:
            # Unspecified precision cannot be inferred from a prefix without rounding.
            dtype = pa.string()
            if base in result_input._DECIMALS:
                stringify.append(name)
        fields.append((name, dtype))
    return pa.schema(fields), stringify, definitions


def _csv_rows(block, definitions):
    # csv_records checks width and supplies only strings. Equal strings under
    # one declaration always yield the same immutable value or the same error.
    for name, definition in definitions.items():
        converted = {}
        for row in block:
            raw = row[name]
            if raw not in converted:
                converted[raw] = result_input._convert(raw, definition)
            row[name] = converted[raw]
    return list(block)


def publish_spool(settings, key, poll, spool, token=None):
    from .result_store import publish_batches

    _require(result_input.needs_attachment(poll) and poll.total_count is not None)
    _require(
        not spool.read(4096)
        .decode("utf-8-sig", errors="ignore")
        .lstrip()
        .startswith(("{", "[", "<"))
    )
    spool.seek(0)
    try:
        with io.TextIOWrapper(spool, encoding="utf-8-sig", newline="") as stream:
            names, reader = result_input.csv_records(stream, poll.columns)
            schema, stringify, definitions = _schema(names, poll.column_types)
            _require(not poll.rows or poll.inline_rows_valid)
            preview = result_input._rows(names, poll.rows, poll.column_types)

            def batches():
                count = 0
                for block in batched(reader, 2048):
                    _require(count + len(block) <= poll.total_count)
                    converted = _csv_rows(block, definitions)
                    for i in range(min(len(block), len(preview) - count)):
                        result_input._check_preview(preview[count + i], converted[i])
                    for name in stringify:
                        for row in converted:
                            if row[name] is not None:
                                row[name] = str(row[name])
                    count += len(block)
                    yield converted
                _require(count == poll.total_count)

            manifest = publish_batches(
                settings, key, names, schema, batches(), poll.total_count, token
            )
            if stringify:
                # S12 needs the numeric type. Unspecified CSV columns must remain text.
                manifest["numeric_text"] = stringify
            return manifest
    except (csv.Error, InvalidOperation, UnicodeError) as exc:
        raise ValueError("无法核验附件") from exc
