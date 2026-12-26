"""Only an execution manifest committed by the lease owner makes files addressable."""

import csv
import hashlib
import os
import re
import shutil
from decimal import Decimal
from uuid import uuid4

from semantica_agent.core.errors import AppError

CSV_FORMAT = "escaped_v1"


def invalid():
    return AppError.conflict("QUERY_RESULT_INVALID", "无法核验完整结果，请重新取数")


def root(settings):
    return settings.query_result_root or settings.resolved_zone_c_git_root.parent / ".query_results"


def directory(settings, key, token):
    if not all(isinstance(k, str) and re.fullmatch("[0-9a-f]{32}", k) for k in (key, token)):
        raise invalid()
    return root(settings) / f"{key}-{token}"


def remove(settings, key, manifest):
    if manifest:
        try:
            shutil.rmtree(directory(settings, key, manifest["token"]))
        except FileNotFoundError:
            if not root(settings).is_dir():
                raise


def checksum(stream):
    stream.seek(0)
    value = hashlib.file_digest(stream, "sha256").hexdigest()
    stream.seek(0)
    return value


def csv_cell(value):
    if isinstance(value, str) and (
        value.lstrip().startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠"))
        or value.startswith(("\r", "\n", "\t"))
    ):
        return "'" + value
    return value


def as_text(row):
    return {k: None if v is None else str(v) for k, v in row.items()}


def _column_type(rows, name):
    import pyarrow as pa

    types = set()
    scale = whole = 0
    for row in rows:
        value = row[name]
        if value is None:
            continue
        types.add(type(value))
        if isinstance(value, Decimal) or type(value) is int:
            value = Decimal(value)
            if not value.is_finite():
                raise invalid()
            scale = max(scale, -value.as_tuple().exponent)
            whole = max(whole, value.adjusted() + 1)
    if not types or types == {str}:
        return pa.string()
    if types == {bool}:
        return pa.bool_()
    if types == {int} and whole <= 18:
        return pa.int64()
    if types <= {int, Decimal} and scale + whole <= 76:
        return (pa.decimal128 if scale + whole <= 38 else pa.decimal256)(
            max(1, scale + whole), scale
        )
    raise invalid()


def publish(settings, key, columns, rows, token=None):
    import pyarrow as pa

    schema = pa.schema([(c, _column_type(rows, c)) for c in columns])
    batches = (rows[i : i + 2048] for i in range(0, len(rows), 2048))
    return publish_batches(settings, key, columns, schema, batches, len(rows), token)


def publish_batches(settings, key, columns, schema, batches, total, token=None):
    import pyarrow as pa
    import pyarrow.parquet as pq

    token = token or uuid4().hex
    folder = directory(settings, key, token)
    folder.mkdir(mode=0o700, parents=True)
    try:
        preview = []
        with (
            (folder / "data.csv").open("x", encoding="utf-8", newline="") as out,
            pq.ParquetWriter(folder / "data.parquet", schema) as writer,
        ):
            csv_out = csv.writer(out)
            csv_out.writerow(map(csv_cell, columns))
            for batch in batches:
                table = pa.Table.from_pylist(batch, schema=schema)
                canonical = table.to_pylist()
                if canonical != batch:
                    raise invalid()
                writer.write_table(table)
                preview.extend(as_text(r) for r in canonical[: 20 - len(preview)])
                csv_out.writerows([csv_cell(r[c]) for c in columns] for r in canonical)
        with pq.ParquetFile(folder / "data.parquet") as file:
            if file.metadata.num_rows != total or file.schema_arrow != schema:
                raise invalid()
        manifest = dict(
            token=token,
            columns=columns,
            preview=preview,
            rows=total,
            types=[str(f.type) for f in schema],
            csv_format=CSV_FORMAT,
        )
        for fmt in ("csv", "parquet"):
            with (folder / f"data.{fmt}").open("rb") as stream:
                manifest[fmt] = checksum(stream)
        return manifest
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        raise


def _reader(settings, key, manifest, fmt):
    if fmt not in {"csv", "parquet"}:
        raise invalid()
    file = directory(settings, key, manifest["token"]) / f"data.{fmt}"
    return os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW), "rb")


def copy_csv(settings, key, manifest, out):
    """Reuse only formula-escaped CSV. Fall back to verified Parquet for older files."""
    if manifest.get("csv_format") != CSV_FORMAT:
        return False
    start = out.tell()
    digest = hashlib.sha256()
    try:
        with _reader(settings, key, manifest, "csv") as stream:
            while block := stream.read(65536):
                digest.update(block)
                out.write(block)
            if digest.hexdigest() == manifest.get("csv"):
                return True
    except OSError:
        pass
    out.seek(start)
    out.truncate()
    return False


def verified_file(settings, key, manifest, fmt):
    stream = _reader(settings, key, manifest, fmt)
    try:
        if checksum(stream) != manifest[fmt]:
            raise invalid()
        return stream
    except BaseException:
        stream.close()
        raise
