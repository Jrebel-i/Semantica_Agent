"""Exercise the runner protocol on real Parquet files in a disposable workspace."""

import hashlib
import io
import json
from decimal import Decimal

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from semantica_agent.modules.chat.analyze_result import analyze

KEY = "e2" * 16


def parquet(table):
    data = io.BytesIO()
    pq.write_table(table, data, row_group_size=1024)
    return data.getvalue()


def message(body, rows, **changes):
    header = dict(query_exec_id=KEY, sha256=hashlib.sha256(body).hexdigest(), total_rows=rows)
    return io.BytesIO(json.dumps({**header, **changes}).encode() + b"\n" + body)


def test_full_batches_preserve_precision_without_leaking_rows(tmp_path):
    high = "1234567890123456789012345678901234567890.1234"
    body = parquet(
        pa.table(
            {
                "金额": pa.array(
                    [Decimal(high)] + [None] * 4096 + [Decimal("0.0002")], type=pa.decimal256(50, 4)
                ),
                "id": [1] * 4097 + [4099],
                "private": ["sensitive-row"] * 4098,
            }
        )
    )
    root = tmp_path / "results"
    result = analyze(message(body, 4098), root)
    assert result == dict(
        query_exec_id=KEY,
        sha256=hashlib.sha256(body).hexdigest(),
        total_rows=4098,
        columns=[
            dict(
                name="金额",
                count=2,
                nulls=4096,
                sum="1234567890123456789012345678901234567890.1236",
                min="0.0002",
                max=high,
                mean="617283945061728394506172839450617283945.0618",
            ),
            dict(name="id", count=4098, nulls=0, sum="8196", min="1", max="4099", mean="2"),
            dict(name="private", count=4098, nulls=0, sum=None, min=None, max=None, mean=None),
        ],
    )
    target = root / f"{KEY}.parquet"
    assert target.read_bytes() == body
    assert root.stat().st_mode & 0o777 == 0o700
    assert target.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize(
    "case",
    [
        "digest",
        "negative",
        "mismatch",
        "boolean",
        "path",
        "extra",
        "truncated",
        "duplicate",
        "bad_schema",
        "corrupt",
        "symlink",
    ],
)
def test_failed_delivery_never_publishes_or_replaces_good_result(tmp_path, case):
    root = tmp_path / "results"
    root.mkdir(mode=0o700)
    old = root / f"{KEY}.parquet"
    old.write_bytes(b"previous")
    data = parquet(pa.table({"x": [1]}))
    stream = message(data, 1)
    if case == "digest":
        stream = message(data, 1, sha256="0" * 64)
    if case == "negative":
        stream = message(data, -1)
    if case == "mismatch":
        stream = message(data, 2)
    if case == "boolean":
        stream = message(data, True)
    if case == "path":
        stream = message(data, 1, query_exec_id="../escape")
    if case == "extra":
        stream = message(data, 1, preview="not allowed")
    if case == "truncated":
        stream = io.BytesIO(stream.getvalue()[:-5])
    if case == "duplicate":
        stream = io.BytesIO(b'{"total_rows":7,' + stream.getvalue()[1:])
    if case == "bad_schema":
        stream = message(parquet(pa.Table.from_arrays([[1], [2]], names=["a", "A"])), 1)
    if case == "corrupt":
        stream = message(b"not a parquet file", 1)
    if case == "symlink":
        redirect = tmp_path / "redirect"
        redirect.symlink_to(root)
        root = redirect
    with pytest.raises(ValueError):
        analyze(stream, root)
    assert list(root.resolve().iterdir()) == [old]
    assert old.read_bytes() == b"previous"
    assert not (tmp_path / "escape.parquet").exists()


def test_retry_from_bounded_stream_replaces_only_the_local_link(tmp_path):
    class Bounded(io.BytesIO):
        def read(self, size=-1):
            assert 0 < size <= 1024 * 1024
            return super().read(min(17, size))

    outside = tmp_path / "other"
    outside.write_bytes(b"untouched")
    root = tmp_path / "results"
    root.mkdir(mode=0o700)
    file = root / f"{KEY}.parquet"
    file.symlink_to(outside)
    data = parquet(pa.table({"v": [7]}))
    for _ in range(2):
        result = analyze(Bounded(message(data, 1).getvalue()), root)
        assert result["columns"][0]["sum"] == "7"
        assert file.read_bytes() == data and not file.is_symlink()
        assert outside.read_bytes() == b"untouched"
        assert list(root.iterdir()) == [file]


def test_numeric_text_requires_the_whole_column_and_preserves_codes(tmp_path):
    table = pa.table(
        {
            "value": ["-1.10"] + [None] * 2048 + ["2.30"],
            "id": ["001"] * 2050,
            "mixed": ["5.0"] * 2049 + ["invalid"],
            "bool": [True] * 2050,
            "null": [None] * 2050,
        }
    )
    result = analyze(message(parquet(table), 2050), tmp_path / "results")
    first, *others = result["columns"]
    assert first == dict(
        name="value", count=2, nulls=2048, sum="1.2", min="-1.1", max="2.3", mean="0.6"
    )
    assert [(item["count"], item["nulls"]) for item in others] == [
        (2050, 0),
        (2050, 0),
        (2050, 0),
        (0, 2050),
    ]
    for item in others:
        assert all(item[key] is None for key in ("sum", "min", "max", "mean"))


def test_zero_rows_retain_order_and_null_stats(tmp_path):
    data = parquet(
        pa.table({"a": pa.array([], type=pa.int64()), "b": pa.array([], type=pa.string())})
    )
    assert analyze(message(data, 0), tmp_path)["columns"] == [
        dict(name=key, count=0, nulls=0, sum=None, min=None, max=None, mean=None)
        for key in ["a", "b"]
    ]


def test_header_requires_object_not_list_of_pairs(tmp_path):
    data = parquet(pa.table({"a": [1]}))
    header = json.loads(message(data, 1).readline())
    stream = io.BytesIO(json.dumps(list(header.items())).encode() + b"\n" + data)
    with pytest.raises(ValueError):
        analyze(stream, tmp_path)
    assert not list(tmp_path.iterdir())


def test_process_emits_only_one_aggregate_line_and_suppresses_invalid_payload(tmp_path):
    import subprocess
    import sys
    from pathlib import Path

    from semantica_agent.modules.chat import analyze_result

    code = (
        "import runpy,sys; from pathlib import Path; "
        "raise SystemExit(runpy.run_path(sys.argv[1])['main'](Path('results')))"
    )
    data = parquet(pa.table({"v": ["private-text"]}))
    for digest, expected in [(hashlib.sha256(data).hexdigest(), 0), ("0" * 64, 1)]:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", code, str(Path(analyze_result.__file__).resolve())],
            cwd=tmp_path,
            env={"HOME": str(tmp_path)},
            capture_output=True,
            input=message(data, 1, sha256=digest).getvalue(),
            timeout=10,
        )
        assert proc.returncode == expected, proc.stderr
        assert b"private-text" not in proc.stdout + proc.stderr
        assert not proc.stderr
        if expected:
            assert not proc.stdout
        else:
            assert len(proc.stdout.splitlines()) == 1
            assert json.loads(proc.stdout)["columns"][0]["count"] == 1


def test_oversize_summary_is_not_published(tmp_path):
    body = parquet(pa.table({"n" * (1024 * 1024): [7]}))
    with pytest.raises(ValueError):
        analyze(message(body, 1), tmp_path)
    assert not list(tmp_path.iterdir())


def test_repeating_mean_never_rounds_the_total(tmp_path):
    data = parquet(pa.table({"v": [1, 0, 0]}))
    stats = analyze(message(data, 3), tmp_path)["columns"][0]
    assert stats["sum"] == "1"
    assert stats["mean"] == "0." + "3" * 80
