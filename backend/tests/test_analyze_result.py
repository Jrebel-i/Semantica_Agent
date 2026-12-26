"""Exercise the runner protocol on real Parquet files in a disposable workspace."""

import hashlib
import io
import json
from decimal import Decimal, localcontext
from pathlib import Path
from tempfile import TemporaryDirectory

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from test_chat_sandbox import pod as pod
from test_chat_sessions import data as response_data
from test_query_execution import card as card
from test_query_execution import warehouse as warehouse
from test_query_worker import confirmed as confirmed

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


def test_streamed_double_reaches_analysis_without_retyping_order_codes(confirmed, pod, tmp_path):
    from semantica_agent.modules.query.execution import Execution
    from semantica_agent.modules.warehouse.gateway import PollQueryResult, SubmitQueryResult

    client, gateway, factory, run = confirmed
    gateway.submit_personal_query = lambda **_: SubmitQueryResult(query_key="saved")
    gateway.poll_query_result = lambda **_: PollQueryResult(
        True, 1, ["name", "amount"], [], 2, column_types=["STRING", "DOUBLE"]
    )

    def download(*, sink, **kwargs):
        sink.write(b"name,amount\n1E3,1e-8\n2E4,3e-8\n")
        sink.seek(0)

    gateway.stream_personal_csv = download
    assert run() == "succeeded"
    with factory() as db:
        row = db.scalars(select(Execution)).one()
        assert row.result_manifest["numeric_text"] == ["amount"]
        key = row.query_exec_id

    def analyse(name, header, stream):
        return analyze(
            io.BytesIO(json.dumps(header).encode() + b"\n" + stream.read()), tmp_path / "results"
        )

    runtime, _ = pod
    client.app.state.chat_sandbox = runtime
    runtime.analysis_pipe = analyse
    result = response_data(client.post(f"/api/v1/chat/queries/{key}/analyze?project_id=proj_dw"))
    assert result["status"] == "completed"
    code, amount = result["columns"]
    assert code["sum"] is None
    assert amount["sum"] == "0.00000004"
    assert amount["mean"] == "0.00000002"


@pytest.mark.parametrize(
    "names", [[], ["value", "value"], ["missing"], ["id"], [True], "value", None]
)
def test_invalid_numeric_text_declaration_is_rejected(tmp_path, names):
    body = parquet(pa.table({"value": ["1E3"], "id": [1]}))
    with pytest.raises(ValueError):
        analyze(message(body, 1, numeric_text=names), tmp_path)
    assert not list(tmp_path.iterdir())


def test_scientific_notation_requires_numeric_type_and_bounded_expansion(tmp_path):
    def numeric(name):
        return pa.field(name, pa.string(), metadata={b"column_type": b"DOUBLE"})

    schema = pa.schema(
        [
            numeric("amount"),
            pa.field("float", pa.float64()),
            pa.field("code", pa.string()),
            numeric("bad"),
            numeric("huge"),
            numeric("wide"),
            numeric("tiny"),
        ]
    )
    table = pa.Table.from_arrays(
        [
            ["1.25e+4", "-3.5E-2"],
            [1.25e4, -0.035],
            ["12E34", "1.25e+4"],
            ["1", "2e-"],
            ["1e999999999", "2"],
            ["12e76", "0"],
            ["1e-77", "1"],
        ],
        schema=schema,
    )
    amount, floating, *rejected = analyze(message(parquet(table), 2), tmp_path)["columns"]
    for column in (amount, floating):
        assert column["sum"] == "12499.965"
        assert column["min"] == "-0.035" and column["max"] == "12500"
        assert column["mean"] == "6249.9825"
    assert all(column["sum"] is None for column in rejected)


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


@settings(max_examples=35, deadline=None)
@given(st.lists(st.none() | st.integers(-(2**63), 2**63 - 1), min_size=1, max_size=60))
@example([2**63 - 1] * 4 + [None])
@example([-(2**63)] * 4 + [None])
@example([None] * 4)
@example([1, 0, 0, None])
@example([0, -(2**63), 2**63 - 1, None])
def test_full_aggregates_match_exact_arithmetic_across_widths(values):
    from semantica_agent.modules.chat.analysis import _validate

    with localcontext(prec=224), TemporaryDirectory() as root:

        def money(power):
            return [Decimal(x).scaleb(power) if x is not None else None for x in values]

        arrays = {
            "integer": pa.array(values, type=pa.int64()),
            "small": pa.array(money(-4), type=pa.decimal128(24, 4)),
            "large": pa.array(money(15), type=pa.decimal128(38, 4)),
            "wide": pa.array(money(51), type=pa.decimal256(76, 6)),
            "text": pa.array([str(v) if v is not None else None for v in values], pa.string()),
            "fixed": pa.array(
                [format(x, "f") if x is not None else None for x in money(-16)], pa.string()
            ),
        }
        body = parquet(pa.table(arrays))
        result = analyze(message(body, len(values)), Path(root))
        _validate(
            result, json.loads(message(body, len(values)).readline()), dict(columns=list(arrays))
        )
        for stats in result["columns"]:
            numbers = [Decimal(n) for n in arrays[stats["name"]].to_pylist() if n is not None]
            assert stats["count"] == len(numbers) and stats["nulls"] == values.count(None)
            if numbers:
                actual = tuple(Decimal(stats[k]) for k in ("min", "max", "sum"))
                assert actual == (min(numbers), max(numbers), sum(numbers))
                # A finite decimal quotient has only factors 2 and 5 in its reduced divisor.
                divisor = len(numbers)
                for factor in (2, 5):
                    while divisor % factor == 0:
                        divisor //= factor
                coefficient = int(format(sum(numbers), "f").replace(".", ""))
                with localcontext(prec=80 if coefficient % divisor else 224):
                    assert Decimal(stats["mean"]) == actual[2] / len(numbers)
            else:
                assert all(stats[k] is None for k in ("min", "max", "sum", "mean"))


@settings(max_examples=20, deadline=None)
@given(
    st.lists(
        st.sampled_from(["-0.010", "0", "23.400", None, "9" * 76, "0." + "0" * 75 + "1"]),
        min_size=1,
        max_size=16,
    ),
    st.sampled_from(["001", "1e3", "+1", "1.", " ", "NaN", "1\n", "9" * 77]),
)
@example(["23.400"], "001")
def test_numeric_text_counts_all_repetitions_or_rejects_the_entire_column(values, invalid):
    with localcontext(prec=224), TemporaryDirectory() as root:
        values = values * 256
        codes = [str(i) for i in range(len(values) - 1)] + [invalid]
        body = parquet(pa.table({"v": values, "mixed": [*values[:-1], invalid], "codes": codes}))
        good, mixed, unique = analyze(message(body, len(values)), Path(root))["columns"]
        expected = [Decimal(n) for n in values if n is not None]
        assert good["count"] == len(expected)
        if expected:
            assert Decimal(good["sum"]) == sum(expected)
            assert Decimal(good["min"]) == min(expected)
            assert Decimal(good["max"]) == max(expected)
        assert mixed["count"] == len(expected) + (values[-1] is None)
        for column in (mixed, unique):
            assert all(column[k] is None for k in ("min", "max", "sum", "mean"))
