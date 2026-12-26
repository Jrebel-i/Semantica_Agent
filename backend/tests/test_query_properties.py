"""Generated S09 checks use only the local SQL catalog and the test gateway."""

import sqlite3
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from io import BytesIO
from itertools import product
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_confirmation_scope import ANDROID, PERIOD, TABLE
from test_query_syntax import FACT, check
from test_result_input import artifact
from test_sample_gateway import evidence

from semantica_agent.modules.query import result_store
from semantica_agent.modules.query.confirmation_scope import describe, preserves
from semantica_agent.modules.query.result_input import verified_rows
from semantica_agent.modules.query.result_stream import publish_spool
from semantica_agent.modules.query.sample_gateway import resolve_latest, run_query
from semantica_agent.modules.warehouse.gateway import (
    DtbGatewayError,
    PollQueryResult,
    SubmitQueryResult,
)

DIALECTS = ("Doris", "Presto")


def test_offline_history_and_gold_reject_commands_before_parsing_or_echo(monkeypatch, caplog):
    """#60. Nested and trailing commands must stop at the shared offline token check."""
    from test_eval_gold import BASE, SQL

    from semantica_agent.modules.distillation import sql_history
    from semantica_agent.modules.evaluation import gold
    from semantica_agent.modules.query.offline import check_tokens

    parser = Mock(side_effect=AssertionError("command reached parser"))
    for module in (sql_history, gold):
        monkeypatch.setattr(module, "parse_readonly", parser)
    for dialect, command in product(DIALECTS, ("SHOW", "DELETE FROM", "INSERT INTO")):
        marker = f"{command} OFFLINE_CANARY"
        check_tokens(f"SELECT '{marker}' FROM {FACT};", dialect)
        for statement in (marker, f"SELECT 1; {marker}", f"WITH q AS ({marker}) SELECT 1"):
            with pytest.raises(ValueError):
                check_tokens(statement, dialect)
            draft = gold.Gold(**BASE, **dict(SQL, dialect=dialect, gold_sql=statement))
            with pytest.raises(ValueError) as invalid_gold:
                draft.validate_scope("warehouse")
            with pytest.raises(ValueError) as invalid_history:
                sql_history.extract(statement, dialect, {})
            assert (
                "OFFLINE_CANARY"
                not in str(invalid_gold.value) + str(invalid_history.value) + caplog.text
            )
    parser.assert_not_called()


@settings(derandomize=True, max_examples=60)
@given(st.lists(st.integers(1, 365), min_size=1, max_size=32), st.sampled_from(DIALECTS))
def test_partition_alternatives_keep_every_branch_and_require_a_bound_in_each(days, dialect):
    """#50. Repeated values and order are part of the displayed partition proof."""
    terms = [f"dt = {d}" for d in days]
    where = " OR ".join(terms)
    query = f"SELECT SUM(amount) FROM {FACT} WHERE "
    result = check(query + where, dialect)
    assert result.pruned == [where if len(terms) == 1 else f"({where})"]
    terms[len(terms) // 2] = "amount = 42"
    incomplete = check(query + " OR ".join(terms), dialect)
    assert incomplete.partition_errors and not incomplete.pruned


def test_edits_preserve_the_conditional_result_in_every_dialect_and_projection():
    """#61. An unused or changed CASE must not justify removing a business filter."""

    def value(query):
        with closing(sqlite3.connect(":memory:")) as db:
            db.executescript("""
                CREATE TABLE sales(os_type, amount, day_num);
                INSERT INTO sales VALUES ('android',7,'20261101'),('android',-2,'20261115'),
                    ('ios',11,'20261130'),('android',99,'20261201');
            """)
            return db.execute(query.replace(TABLE, "sales")).fetchone()[0]

    for source, target, predicate in product(DIALECTS, DIALECTS, (ANDROID, "amount > 0")):
        expr = f"CASE WHEN {predicate} THEN amount ELSE 0 END"
        sql = f"SELECT SUM({expr}) FROM {TABLE} WHERE {PERIOD}"
        via_cte = f"WITH t AS (SELECT {expr} AS v FROM {TABLE} WHERE {PERIOD}) SELECT SUM(v) FROM t"
        for statement in (sql, via_cte):
            edited = statement + " LIMIT 5"
            assert preserves(statement, source, edited, target)
            expected = 5 if predicate == ANDROID else 18
            assert value(statement) == value(edited) == expected
            assert any(predicate in f for f in describe(statement, source)["filters"])
            for changed in (
                "amount",
                expr.replace(predicate, "1=1"),
                expr.replace("0 END", "1 END"),
            ):
                unsafe = statement.replace(expr, changed)
                assert value(unsafe) != expected
                assert not preserves(statement, source, unsafe, target)


def test_latest_partition_is_independent_of_candidate_order():
    """#52. Run the generated aggregate locally, adapting only Presto scalar syntax."""
    import re
    from itertools import permutations

    from semantica_agent.modules.query.sample_gateway import latest_partition_sql

    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE metadata_table(table_id, database_name, table_name, catalog_type, status);
            INSERT INTO metadata_table VALUES(1,'dw','orders','HIVE','在用');
            CREATE TABLE metadata_partition(table_id, partition_name);
        """)
        db.create_function("split_part", 3, lambda s, sep, n: s.split(sep)[n - 1])
        db.create_function(
            "regexp_like", 2, lambda s, p: bool(re.match(p.replace(r"\z", r"\Z"), s))
        )
        keys = ["dt", "hour"]
        sql = latest_partition_sql("hive.dw.orders", keys, catalog_by_type=True)
        sql = sql.replace("mysql.data_tool_box_emr.", "").replace("COUNT_IF(", "SUM(")
        sql = sql.replace("strpos(", "instr(").replace("try_cast(", "date(").replace(" AS date", "")
        for order in permutations(("2026-12-15/03", "2026-12-14/22", "2026-12-15/02")):
            candidates = ["dt=" + part.replace("/", "/hour=") for part in order]
            db.execute("DELETE FROM metadata_partition")
            db.executemany("INSERT INTO metadata_partition VALUES(1,?)", [(c,) for c in candidates])
            (name,) = db.execute(sql).fetchone()
            assert resolve_latest(keys, evidence(name)) == {"dt": "2026-12-15", "hour": "03"}
            db.execute("INSERT INTO metadata_partition VALUES(1,?)", (candidates[0],))
            assert db.execute(sql).fetchone() is None
            rows = [dict(partition_name=c) for c in candidates]
            with pytest.raises(ValueError):
                resolve_latest(keys, replace(evidence(), total_count=len(rows), rows=rows))


def test_latest_partition_needs_an_unambiguous_complete_page():
    """#52. Python booleans compare equal to the page number 1."""
    valid = evidence()
    keys = ["dt", "hour"]
    for pages, received in ((None, None), (1, 1), (1, [1])):
        result = replace(valid, pages_expected=pages, pages_received=received)
        assert resolve_latest(keys, result) == {"dt": "2026-12-15", "hour": "03"}
    for patch in (
        dict(total_count=True),
        dict(completed=1),
        dict(progress=float("nan")),
        dict(progress=float("inf")),
        dict(inline_rows_valid=False),
        dict(pages_expected=1, pages_received=[True]),
        dict(pages_expected=True, pages_received=1),
        dict(pages_expected=1, pages_received=1.0),
    ):
        with pytest.raises(ValueError):
            resolve_latest(keys, replace(valid, **patch))


def test_unknown_submission_has_no_poll_or_resubmission_in_either_dialect():
    """#52, #61. Only a well-formed, successful acknowledgement permits polling."""
    invalid = (
        None,
        {},
        SubmitQueryResult(""),
        SubmitQueryResult("invalid key"),
        SubmitQueryResult("q1", raw_status="403"),
    )
    config = SimpleNamespace(dtb_gateway_env=1)
    for dialect, response in product(DIALECTS, invalid):
        gateway = Mock()
        gateway.submit_personal_query.return_value = response
        with pytest.raises(DtbGatewayError) as error:
            run_query(
                gateway,
                config,
                "SELECT 1",
                dialect.lower(),
                1,
                lambda _: "personal",
                monotonic() + 5,
            )
        assert error.value.code == "DTB_SUBMIT_OUTCOME_UNKNOWN"
        gateway.submit_personal_query.assert_called_once()
        gateway.poll_query_result.assert_not_called()


@settings(derandomize=True, max_examples=50)
@given(st.lists(st.integers(-(10**20), 10**20), min_size=1, max_size=25))
def test_inline_and_csv_agree_on_all_decimals_and_reject_any_incomplete_file(values):
    """#63. Retain exact decimal values across both result paths."""
    rows = [{"amount": Decimal(f"{v}e-6")} for v in values]
    poll = PollQueryResult(True, 1, ["amount"], rows, len(rows), column_types=["DECIMAL(27,6)"])
    strings = [{"amount": str(row["amount"])} for row in rows]
    body = ("amount\n" + "".join(row["amount"] + "\n" for row in strings)).encode()
    file = artifact(body, poll.columns, strings)
    assert verified_rows(poll, None) == verified_rows(poll, file) == (poll.columns, rows)
    for invalid in (
        replace(file, total_count=len(rows) + 1),
        replace(file, rows=strings[:-1]),
        replace(file, content_bytes=body[:-1]),
        replace(file, truncated=True),
        replace(file, pages_expected=2, pages_received=[1]),
    ):
        with pytest.raises(ValueError):
            verified_rows(poll, invalid)


def test_streamed_and_buffered_attachments_reject_preview_drift_at_batch_boundaries(tmp_path):
    """#63. A mismatch anywhere in the reported prefix must abort publication."""
    rows = [dict(code=f"{i:06d}") for i in range(2051)]
    body = ("code\n" + "".join(row["code"] + "\n" for row in rows)).encode()
    file = artifact(body, ["code"], rows)
    config = SimpleNamespace(query_result_root=tmp_path)
    for index in (0, 19, 20, 2047, 2048, 2049, len(rows) - 1):
        prefix = rows[: index + 1]
        prefix[-1] = {"code": "changed"}
        poll = PollQueryResult(True, 1, ["code"], prefix, len(rows))
        with pytest.raises(ValueError):
            verified_rows(poll, file)
        with pytest.raises(ValueError):
            publish_spool(config, "a" * 32, poll, BytesIO(body))
        assert not list(tmp_path.iterdir())


def test_streamed_numbers_without_declared_precision_preserve_every_significant_digit(tmp_path):
    config = SimpleNamespace(query_result_root=tmp_path)
    key = "a" * 32
    raw = ["1234567890123456789012345.012300", "0.000000000001", "-0.0010"]
    rows = [dict(code=f"{i:04d}", value=Decimal(value)) for i, value in enumerate(raw)]
    content = "code,value\n" + "".join(f"{i:04d},{value}\n" for i, value in enumerate(raw))
    for kind in ("DECIMAL", "NUMERIC", "DECIMALV2", "DECIMALV3", "FLOAT", "DOUBLE", "REAL"):
        poll = PollQueryResult(
            True, 1, ["code", "value"], rows[:1], len(rows), column_types=["STRING", kind]
        )
        manifest = publish_spool(config, key, poll, BytesIO(content.encode()))
        assert manifest["types"] == ["string", "string"]
        assert manifest["preview"] == [dict(code=r["code"], value=str(r["value"])) for r in rows]
        result_store.remove(config, key, manifest)


def test_streamed_decimals_keep_numeric_tolerance_but_untyped_csv_stays_text(tmp_path, monkeypatch):
    """#63, #68. Compare actual S09 files with only the database lookup replaced."""
    from test_eval_scoring import reviewed_result

    from semantica_agent.core.errors import AppError
    from semantica_agent.modules.evaluation import run_queries

    config = SimpleNamespace(query_result_root=tmp_path)
    state = SimpleNamespace(settings=config)
    columns = ["code", "value"]
    keys = ["a" * 32, "b" * 32]
    source = [dict(code="007", value=Decimal("1.00"))]
    stored = [result_store.publish(config, keys[0], columns, source)]
    monkeypatch.setattr(run_queries, "_snapshots", lambda *_: stored)

    def matches(kind, raw, *, code="007", legacy=False):
        body = BytesIO(f"code,value\n{code},{raw}\n".encode())
        poll = PollQueryResult(True, 1, columns, total_count=1, column_types=["STRING", kind])
        saved = publish_spool(config, keys[1], poll, body)
        assert saved["types"] == ["string", "string"]
        if legacy:
            saved.pop("numeric_text", None)
        stored[1:] = [saved]
        return run_queries.compare_results(state, "user", keys, gold)

    for ordered in (False, True):
        gold = reviewed_result(columns, ordered=ordered, tolerance=0.01)
        for kind in ("DECIMAL", "NUMERIC", "DECIMALV2", "DECIMALV3", "FLOAT", "DOUBLE", "REAL"):
            assert matches(kind, "1.0") and matches(kind, "101e-2")
            assert not matches(kind, "1.010001")
        assert not matches("DECIMAL", "1", code="7")
        assert not matches("DECIMAL", "1.00", legacy=True)
        for kind in ("", "STRING"):
            assert not matches(kind, "1.00")
        with pytest.raises(AppError) as error:
            matches("DECIMAL", "1e513")
        assert error.value.code == "QUERY_RESULT_INVALID"

    literal = [dict(code="007", value="1.00")]
    stored[0] = result_store.publish(config, keys[0], columns, literal)
    assert matches("", "1.00") and not matches("DECIMAL", "1.00")
    for invalid in (0, {}, [], "value", ["value", "value"], ["absent"]):
        stored[1]["numeric_text"] = invalid
        with pytest.raises(AppError) as error:
            run_queries.compare_results(state, "user", keys, gold)
        assert error.value.code == "QUERY_RESULT_INVALID"
