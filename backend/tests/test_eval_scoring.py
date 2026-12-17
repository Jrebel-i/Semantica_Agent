"""S12 review examples. Expected labels and results are independent of the agent."""

from decimal import Decimal

import pytest

from semantica_agent.modules.evaluation.gold import Gold
from semantica_agent.modules.evaluation.scoring import compare, score


def test_topic_and_chapter_share_one_rank_without_crediting_other_chapters():
    ref = "knowledge:air__settlement"
    gold = Gold(question="结算", references=[ref, ref + "#p1", ref + "#p2"])
    result = score(gold, refs=[ref + "#p2", ref + "#p1"], choices=[], answer="", k=1)
    assert result["missing_refs"] == [ref + "#p1"]


def test_carrier_requires_both_roles_and_credits_each_reference_once_within_k():
    plating = "concept:air__plating_carrier"
    main = "concept:air__main_carrier"
    gold = Gold(
        question="按承运人统计净销售额",
        references=[plating, main, plating],
        clarifications=["出票承运人", "主飞承运人"],
    )
    gold.validate_scope("warehouse", approve=True)
    result = score(gold, refs=[plating, plating, main], choices=["出票承运人"], answer="", k=2)
    assert result == dict(
        recall=0.5,
        missing_refs=[main],
        clarification_ok=False,
        missing_choices=["主飞承运人"],
        answer_ok=None,
    )
    complete = score(
        gold, refs=[main, plating], choices=["主飞承运人", "出票承运人"], answer="", k=2
    )
    assert complete["recall"] == 1 and complete["clarification_ok"] is True


def test_unavailable_mapping_requires_explicit_block_not_an_answer_substring():
    gold = Gold(question="给出隔离期间的净出票量", expected_answer="映射不可用，已停止生成 SQL。")
    gold.validate_scope("warehouse", approve=True)
    result = score(gold, refs=[], choices=[], answer=gold.expected_answer + "\n", k=1)
    assert result == dict(
        recall=None, missing_refs=[], clarification_ok=None, missing_choices=[], answer_ok=True
    )
    wrong = score(gold, refs=[], choices=[], answer=gold.expected_answer + "仍可执行。", k=1)
    assert wrong["answer_ok"] is False
    for invalid in (-1, 0, True):
        with pytest.raises(ValueError):
            score(gold, refs=[], choices=[], answer="", k=invalid)


def reviewed_result(columns, *, ordered=False, tolerance=0.0):
    gold = Gold(
        question="出票量为零时退票率是多少？",
        expected_answer="分母为零时退票率为空。",
        dialect="Presto",
        gold_sql="SELECT SUM(refund_cnt)/NULLIF(SUM(ticket_cnt),0) AS rate FROM hive.demo.sales",
        comparison=dict(ordered=ordered, tolerance=tolerance, columns=columns),
    )
    gold.validate_scope("warehouse", approve=True)
    return gold


def test_zero_denominator_keeps_null_distinct_from_zero_and_missing_column():
    gold = reviewed_result(["rate"], ordered=True, tolerance=1)
    expected = [{"rate": None}]

    def matches(rows, columns=None):
        return compare(
            gold, ["rate"], iter(expected), ["rate"] if columns is None else columns, iter(rows)
        )

    assert matches(expected)
    for value in (0, "", False, "NULL", Decimal("0.0")):
        assert not matches([{"rate": value}])
    assert not matches([{}])
    assert not matches([{"rate": None, "extra": 1}])
    assert not matches([])
    assert not matches(expected, ["RATE"])
    assert not compare(gold, ["rate"], [], [], [])
    assert compare(gold, ["rate"], [], ["rate"], [])


def test_ordered_stream_checks_column_order_types_and_absolute_tolerance():
    cols = ["id", "rate"]
    gold = reviewed_result(cols, ordered=True, tolerance=0.01)
    high = Decimal("10000000000000000000000000000.000")
    rows = [dict(id="001", rate=high), dict(id="2", rate=True)]

    def matches(actual):
        return compare(gold, cols, iter(rows), cols, iter(actual))

    assert matches([dict(id="001", rate=Decimal("10000000000000000000000000000.010")), rows[1]])
    assert not matches([dict(id="001", rate=Decimal("10000000000000000000000000000.011")), rows[1]])
    assert not matches([dict(id="1", rate=high), rows[1]])
    assert not matches([rows[0], dict(id="2", rate=1)])
    assert not matches(rows[::-1])
    assert not matches(rows + rows)
    assert not compare(gold, cols[::-1], rows, cols, rows)
    assert not compare(gold, cols, rows, cols[::-1], rows)
    assert not compare(gold, ["id", "id"], [], ["id", "id"], [])


def test_join_fanout_cannot_pass_with_equal_distinct_rows_or_doubled_sales():
    cols = ["carrier", "sales"]
    gold = Gold(
        question="按承运人汇总净销售额",
        expected_answer="按承运人汇总后关联，避免重复累加。",
        dialect="Doris",
        gold_sql="SELECT carrier, SUM(net_sales_amt) AS sales FROM hive.demo.f GROUP BY carrier",
        comparison=dict(ordered=False, tolerance=0, columns=cols),
    )
    gold.validate_scope("warehouse", approve=True)
    a, b = dict(carrier="AA", sales=10), dict(carrier="BB", sales=20)
    rows = [a, b, a]
    assert compare(gold, cols, rows, cols, [a, a, b])
    assert not compare(gold, cols, rows, cols, [a, b, b])
    assert not compare(gold, cols, rows, cols, [a, a, b, b])
    assert not compare(gold, cols, rows, cols, [a, b, dict(carrier="AA", sales=20)])


def test_overlapping_tolerances_require_a_bijection_not_a_greedy_first_hit():
    cols = ["x", "y"]
    gold = reviewed_result(cols, tolerance=1)
    expected = [dict(x=0, y=1), dict(x=1, y=0)]
    actual = [dict(x=0, y=0), dict(x=1, y=2)]
    assert compare(gold, cols, expected, cols, actual)
    assert compare(gold, cols, expected[::-1], cols, actual[::-1])
    assert not compare(gold, cols, expected, cols, [actual[1], actual[1]])
    # A shared exact row sometimes has to match a different partner.
    one = reviewed_result(["v"], tolerance=1)
    assert compare(one, ["v"], [dict(v=1), dict(v=0)], ["v"], [dict(v=1), dict(v=2)])


def test_unordered_limits_stop_consuming_before_unbounded_materialization():
    cols = ["v"]
    gold = reviewed_result(cols)

    def rows():
        for i in range(10001):
            yield {"v": i}
        pytest.fail("read past the unordered budget")

    with pytest.raises(ValueError):
        compare(gold, cols, rows(), cols, rows())
    assert compare(
        reviewed_result(cols, ordered=True),
        cols,
        (dict(v=n) for n in range(10500)),
        cols,
        (dict(v=n) for n in range(10500)),
    )
    cols = ["x", "y"]
    a = [dict(x=0, y=1)] * 129
    b = [dict(x=0, y=3)] * 129
    with pytest.raises(ValueError):
        compare(reviewed_result(cols, tolerance=1), cols, a, cols, b)


def test_bad_comparisons_refuse_nonfinite_or_malformed_values_without_echo():
    cols = ["rate"]
    gold = reviewed_result(cols)
    for value in [Decimal("NaN"), float("inf"), Decimal("1e1000000"), {"private_marker": 1}]:
        with pytest.raises(ValueError) as error:
            compare(gold, cols, [dict(rate=value)], cols, [dict(rate=value)])
        assert "private_marker" not in str(error.value)
    with pytest.raises(ValueError):
        compare(Gold(question="纯知识"), cols, [], cols, [])
    with pytest.raises(ValueError):
        compare(reviewed_result(["rate", "rate"]), cols, [], cols, [])


def test_two_dimensional_tolerance_agrees_with_exhaustive_small_reference():
    from itertools import combinations_with_replacement, permutations

    cols = ["x", "y"]
    gold = reviewed_result(cols, tolerance=1)
    points = [dict(x=0, y=1), dict(x=1, y=0), dict(x=0, y=0), dict(x=1, y=2), dict(x=2, y=1)]
    triples = list(combinations_with_replacement(points, 3))
    for left in triples:
        for right in triples:
            possible = any(
                all(
                    abs(a[key] - b[key]) <= 1
                    for a, b in zip(left, perm, strict=True)
                    for key in cols
                )
                for perm in permutations(right)
            )
            assert compare(gold, cols, left, cols, right) == possible


def test_empty_data_does_not_validate_case_ambiguous_schema():
    columns = ["rate", "RATE"]
    with pytest.raises(ValueError):
        compare(reviewed_result(columns), columns, [], columns, [])
