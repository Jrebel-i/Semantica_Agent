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

import pyarrow.parquet as pq

# Only canonical, fixed-point text is eligible. Leading zeros may denote identifiers.
_NUMBER = re.compile(r"-?(?:0|[1-9][0-9]{0,75})(?:\.[0-9]{1,76})?")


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


@dataclass
class _Column:
    name: str
    count: int = 0
    total: Decimal = Decimal(0)
    low: Decimal | None = None
    high: Decimal | None = None
    numeric: bool = True

    def add(self, array):
        self.count += len(array) - array.null_count
        if not self.numeric:
            return
        for value in array.to_pylist():
            if value is None:
                continue
            if type(value) not in (Decimal, int) and not (
                isinstance(value, str) and _NUMBER.fullmatch(value)
            ):
                self.numeric = False
                break
            number = Decimal(value)
            self.total += number
            if self.low is None or number < self.low:
                self.low = number
            if self.high is None or number > self.high:
                self.high = number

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


def _summarize(file, expected):
    with pq.ParquetFile(file) as data, localcontext(prec=192):
        names = data.schema_arrow.names
        _require(data.metadata.num_rows == expected and names)
        _require(sum(map(len, names)) < 1024 * 1024)
        _require(all(n and n.strip() == n and n.isprintable() for n in names))
        _require(len({n.casefold() for n in names}) == len(names))
        columns = [_Column(name) for name in names]
        rows = 0
        for batch in data.iter_batches(batch_size=2048, use_threads=False):
            rows += batch.num_rows
            for i, column in enumerate(columns):
                column.add(batch.column(i))
        _require(rows == expected)
        return [column.summary(rows) for column in columns]


def _require(condition):
    if not condition:
        raise ValueError


def _header(stream):
    line = stream.readline(1025)
    _require(len(line) <= 1024 and line.endswith(b"\n"))

    def unique(items):
        data = dict(items)
        _require(len(items) == len(data))
        return data

    header = json.loads(line, object_pairs_hook=unique)
    _require(isinstance(header, dict) and set(header) == {"query_exec_id", "sha256", "total_rows"})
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
            columns = _summarize(file, header["total_rows"])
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
