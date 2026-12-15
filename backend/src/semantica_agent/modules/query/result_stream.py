"""Validate a private CSV spool in bounded blocks while writing the published files."""

import csv
import io
from decimal import InvalidOperation
from itertools import batched

from .result_input import _BITS, _declared, _require, _rows, needs_attachment


def _schema(names, types):
    import pyarrow as pa

    fields = []
    _require(not types or len(types) == len(names))
    for name, kind in zip(names, types or [""] * len(names), strict=True):
        base, size, scale = _declared(kind)
        if base in _BITS:
            dtype = pa.int64() if _BITS[base] <= 64 else pa.decimal256(39, 0)
        elif base in {"BOOL", "BOOLEAN"}:
            dtype = pa.bool_()
        elif base == "DECIMAL" and size:
            dtype = (pa.decimal128 if size <= 38 else pa.decimal256)(size, scale)
        else:
            # Unspecified precision cannot be inferred from a prefix without rounding.
            dtype = pa.string()
        fields.append((name, dtype))
    return pa.schema(fields)


def publish_spool(settings, key, poll, spool, token=None):
    from .result_store import publish_batches

    _require(needs_attachment(poll) and poll.total_count is not None)
    _require(
        not spool.read(4096)
        .decode("utf-8-sig", errors="ignore")
        .lstrip()
        .startswith(("{", "[", "<"))
    )
    spool.seek(0)
    try:
        with io.TextIOWrapper(spool, encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream, strict=True)
            names = next(reader, None)
            _require(names and (not poll.columns or names == poll.columns))
            _require(all(c and c.strip() == c and c.isprintable() for c in names))
            _require(len(set(c.casefold() for c in names)) == len(names))
            schema = _schema(names, poll.column_types)
            _require(not poll.rows or poll.inline_rows_valid)
            preview = _rows(names, poll.rows, poll.column_types)

            def batches():
                count = 0
                for block in batched(reader, 2048):
                    _require(count + len(block) <= poll.total_count)
                    raw = [dict(zip(names, r, strict=True)) for r in block]
                    converted = _rows(names, raw, poll.column_types)
                    for row in converted:
                        for i, c in enumerate(names):
                            value = row[c]
                            if count < len(preview):
                                expected = preview[count][c]
                                _require(
                                    (
                                        isinstance(value, str)
                                        and expected is not None
                                        and str(expected) == value
                                    )
                                    or (type(value) is type(expected) and value == expected)
                                )
                            if not isinstance(value, str) and str(schema.field(i).type) == "string":
                                row[c] = str(value)
                        count += 1
                    yield converted
                _require(count == poll.total_count)

            return publish_batches(settings, key, names, schema, batches(), poll.total_count, token)
    except (csv.Error, InvalidOperation, UnicodeError) as exc:
        raise ValueError("无法核验附件") from exc
