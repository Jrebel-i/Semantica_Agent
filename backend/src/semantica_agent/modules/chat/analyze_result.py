"""Receive a single verified S09 result and return column aggregates only."""

import hashlib
import json
import os
import re
import secrets
import sys
from dataclasses import dataclass
from decimal import Decimal, Inexact, localcontext
from pathlib import Path
from typing import BinaryIO

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

# Without a numeric declaration an exponent may be part of a business identifier.
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]{0,75})(?:\.[0-9]{1,76})?")
_SCIENTIFIC = re.compile(_NUMBER.pattern + r"[eE]([+-]?[0-9]{1,3})")
_NUMERIC_TYPES = {b"DECIMAL", b"NUMERIC", b"FLOAT", b"DOUBLE", b"REAL"}

# A strict subset of _NUMBER with at most 18 whole and 16 fractional digits.
_FIXED_34_16 = r"\A-?(?:0|[1-9][0-9]{0,17})(?:\.[0-9]{1,16})?\z"


def _mean(total, count):
    # Preserve terminating means exactly, round repeating decimals to 80 significant digits.
    with localcontext(prec=224) as context:
        context.clear_flags()
        mean = total / count
        if context.flags[Inexact]:
            context.prec = 80
            mean = total / count
        return mean


def _text(value):
    if not value:
        return "0"
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _sum_limit(kind):
    if pa.types.is_integer(kind):
        return 2**63
    if pa.types.is_decimal(kind) and kind.bit_width in (128, 256):
        precision = 38 if kind.bit_width == 128 else 76
        return Decimal(10) ** (precision - kind.scale)


def _number(value, declared_numeric):
    if type(value) in (Decimal, int):
        return Decimal(value)
    if type(value) is float:
        value = str(value)
    if not isinstance(value, str):
        return None
    if _NUMBER.fullmatch(value):
        return Decimal(value)
    match = declared_numeric and _SCIENTIFIC.fullmatch(value)
    if not match or abs(int(match[1])) > 76:
        return None
    number = Decimal(value)
    # Bound both sides of the decimal point before formatting or accumulating.
    if number.adjusted() >= 76 or number.as_tuple().exponent < -76:
        return None
    return number


def _totals(array, count, declared_numeric=False):
    if limit := _sum_limit(array.type):
        bounds = pc.min_max(array).as_py()
        low, high = Decimal(bounds["min"]), Decimal(bounds["max"])
        # Arrow sums in fixed width. Bound *every partial sum* before using it.
        if max(abs(low), abs(high)) * count < limit:
            return low, high, pc.sum(array).as_py()
    # Use a bounded histogram when fixed-point text repeats within the batch.
    counts = None
    if array.type == pa.string() and array.nbytes <= 1 << 20:
        histogram = pc.value_counts(array)
        if len(histogram) * 2 < count:
            array, repeats = histogram.flatten()
            counts = repeats.to_pylist()
        elif pc.all(pc.match_substring_regex(array, _FIXED_34_16)).as_py():
            return _totals(pc.cast(array, pa.decimal128(34, 16)), count)
    numbers = []
    total = Decimal(0)
    for i, value in enumerate(array.to_pylist()):
        if value is None:
            continue
        number = _number(value, declared_numeric)
        if number is None:
            return None
        numbers.append(number)
        total += number * counts[i] if counts else number
    return min(numbers), max(numbers), total


@dataclass
class _Column:
    name: str
    declared_numeric: bool
    count: int = 0
    total: Decimal = Decimal(0)
    low: Decimal | None = None
    high: Decimal | None = None
    numeric: bool = True

    def add(self, array):
        count = len(array) - array.null_count
        self.count += count
        if not self.numeric or not count:
            return
        stats = _totals(array, count, self.declared_numeric)
        if stats is None:
            self.numeric = False
            return
        low, high, total = stats
        self.total += total
        if self.low is None or low < self.low:
            self.low = low
        if self.high is None or high > self.high:
            self.high = high

    def summary(self, rows):
        result = dict(
            name=self.name,
            count=self.count,
            nulls=rows - self.count,
            sum=None,
            min=None,
            max=None,
            mean=None,
        )
        if self.count and self.numeric:
            result.update(
                sum=_text(self.total),
                min=_text(self.low),
                max=_text(self.high),
                mean=_text(_mean(self.total, self.count)),
            )
        return result


def _summarize(file, expected, numeric_text):
    with pq.ParquetFile(file) as data, localcontext(prec=192):
        schema = data.schema_arrow
        names = schema.names
        _require(data.metadata.num_rows == expected and names)
        _require(sum(map(len, names)) < 1024 * 1024)
        _require(all(n and n.strip() == n and n.isprintable() for n in names))
        _require(len({n.casefold() for n in names}) == len(names))
        declared = set(numeric_text)
        _require(len(declared) == len(numeric_text))
        _require(declared <= {field.name for field in schema if pa.types.is_string(field.type)})
        columns = [
            _Column(
                field.name,
                field.name in declared
                or pa.types.is_floating(field.type)
                or (field.metadata or {}).get(b"column_type", b"").upper() in _NUMERIC_TYPES,
            )
            for field in schema
        ]
        rows = 0
        batch_size = 2048
        if all(_sum_limit(f.type) for f in schema):
            width = sum(f.type.bit_width // 8 for f in schema)
            batch_size = max(batch_size, min(65536, (1 << 20) // width))
        for batch in data.iter_batches(batch_size=batch_size, use_threads=False):
            rows += batch.num_rows
            for i, column in enumerate(columns):
                column.add(batch.column(i))
        _require(rows == expected)
        return [column.summary(rows) for column in columns]


def _require(condition):
    if not condition:
        raise ValueError


def _header(stream):
    # The optional S09 declaration can contain many column names. Bound it like the output.
    line = stream.readline((1 << 20) + 1)
    _require(len(line) <= 1 << 20 and line.endswith(b"\n"))

    def unique(items):
        data = dict(items)
        _require(len(items) == len(data))
        return data

    header = json.loads(line, object_pairs_hook=unique)
    _require(
        isinstance(header, dict)
        and set(header) - {"numeric_text"} == {"query_exec_id", "sha256", "total_rows"}
    )
    if "numeric_text" in header:
        names = header["numeric_text"]
        _require(isinstance(names, list) and names and all(isinstance(n, str) for n in names))
    _require(re.fullmatch("[0-9a-f]{32}", header["query_exec_id"]))
    _require(re.fullmatch("[0-9a-f]{64}", header["sha256"]))
    _require(type(header["total_rows"]) is int and header["total_rows"] >= 0)
    return header


def _line(result):
    return json.dumps(result, separators=(",", ":"), allow_nan=False).encode("ascii") + b"\n"


def _receive(stream, directory, header):
    temp = "." + secrets.token_hex(16)
    name = header["query_exec_id"] + ".parquet"
    flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
    fd = os.open(temp, flags, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w+b") as file:
            while chunk := stream.read(65536):
                file.write(chunk)
            file.flush()
            os.fsync(file.fileno())
            file.seek(0)
            _require(hashlib.file_digest(file, "sha256").hexdigest() == header["sha256"])
            file.seek(0)
            columns = _summarize(file, header["total_rows"], header.pop("numeric_text", ()))
        result = dict(header, columns=columns)
        _require(len(_line(result)) < 1024 * 1024)
        os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        return result
    finally:
        try:
            os.unlink(temp, dir_fd=directory)
        except FileNotFoundError:
            pass


def analyze(stream: BinaryIO, root: Path) -> dict:
    """Validate and analyze the same private descriptor before publishing it."""
    try:
        header = _header(stream)
        root.mkdir(0o700, exist_ok=True)
        directory = os.open(root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            info = os.fstat(directory)
            _require(info.st_uid == os.geteuid() and info.st_mode & 0o777 == 0o700)
            return _receive(stream, directory, header)
        finally:
            os.close(directory)
    except (ValueError, TypeError, OSError, ArithmeticError, RecursionError):
        pass
    raise ValueError("Invalid result")


def main(root: Path) -> int:
    try:
        result = analyze(sys.stdin.buffer, root)
        sys.stdout.buffer.write(_line(result))
    except Exception:
        # Parser exceptions can contain source values. No traceback may cross the Pod boundary.
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(Path("/workspace/results")))
