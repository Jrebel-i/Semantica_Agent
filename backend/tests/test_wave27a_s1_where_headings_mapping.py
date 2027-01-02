"""Synthetic Stage 1 heading, predicate and mapping regressions."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item
from test_wave22a_s1_fidelity import DRIFT, replay
from test_wave24a_s1_fidelity import assert_blocked, mapping
from test_wave26a_s1_where_headings_mapping import HEADER, NOTE, P, check_row

from semantica_agent.modules.documents.semantic_extraction import _complete_comparison


@pytest.mark.parametrize("gap", [" ", "\t"])
@pytest.mark.parametrize("pair", ["()", "（）"])
@pytest.mark.parametrize("body", ["内容甲，非生成", "内容甲，标记③，fn(g(1))"])
def test_heading_allows_one_horizontal_space_before_outer_pair(gap, pair, body):
    assert not replay(f"## 标题甲（{body}）", f"标题甲{gap}{pair[0]}{body}{pair[1]}")


@pytest.mark.parametrize(
    "changed",
    [
        "标题乙 （内容甲，非生成）",
        "标题甲 （内容甲，生成）",
        "标题甲 （非生成）",
        "标题甲 （内容甲，非生成）。。",
        "标题甲  （内容甲，非生成）",
        "标题甲\n（内容甲，非生成）",
    ],
)
def test_heading_gap_cannot_change_owner_content_or_punctuation(changed):
    assert DRIFT in replay("## 标题甲（内容甲，非生成）", changed)


@pytest.mark.parametrize("old,new", [("③", "④"), ("g(1)", "g（1）"), ("g(1)", "g(2)")])
def test_heading_gap_preserves_ordinals_and_nested_calls(old, new):
    body = "内容甲，标记③，fn(g(1))"
    assert DRIFT in replay(f"## 标题甲（{body}）", f"标题甲 ({body.replace(old, new)})")


@pytest.mark.parametrize(
    "owner", ["计算公式 SUM", "db_a.fn", "计算公式：SUM", "计算公式—SUM", "计算公式、SUM"]
)
def test_executable_heading_cannot_be_flattened_or_spaced(owner):
    assert DRIFT in replay(f"## {owner}(ROUND(col_a))", f"{owner}，ROUND(col_a)")
    fullwidth = f"## {owner}（ROUND(col_a)）"
    assert DRIFT in replay(fullwidth, f"{owner}，ROUND(col_a)")
    assert DRIFT in replay(fullwidth, f"{owner} (ROUND(col_a))")
    assert DRIFT in replay(fullwidth, f"{owner} （ROUND(col_a)）")


ROW = f"| {P} | {NOTE} |"
OWNER, INNER = "标签甲", "值仅示例"


@pytest.mark.parametrize("summary", [ROW, f"{NOTE}: {P}"])
@pytest.mark.parametrize("conditions", [[OWNER, INNER], [P, OWNER, INNER], [NOTE, OWNER, INNER, P]])
def test_complete_row_owns_adjacent_split_note(summary, conditions):
    assert not check_row(P, NOTE, summary, NOTE, conditions)


@pytest.mark.parametrize(
    "conditions",
    [[OWNER], [INNER, OWNER], [OWNER, P, INNER], [OWNER, "值固定"], [OWNER, INNER, OWNER]],
)
def test_split_note_needs_its_exact_adjacent_qualifier(conditions):
    assert DRIFT in check_row(P, NOTE, ROW, NOTE, conditions)


@pytest.mark.parametrize("changed", [">=90%", "≥80%", ">=90%固定", "≥80%固定"])
def test_split_note_preserves_operator_and_threshold(changed):
    note = "标签甲(≥90%固定)"
    summary = f"| {P} | {note} |"
    assert not check_row(P, note, summary, note, [OWNER, "≥90%固定"])
    assert DRIFT in check_row(P, note, summary, note, [OWNER, changed])


@pytest.mark.parametrize("value", [NOTE, INNER, None])
@pytest.mark.parametrize("summary", ["col_t", ROW.replace("%H", "%h"), ROW.replace("<=", "<")])
@pytest.mark.parametrize("conditions", [[OWNER, INNER], [OWNER + " ", INNER], [P, OWNER, INNER]])
def test_split_note_requires_complete_unchanged_summary(value, summary, conditions):
    assert DRIFT in check_row(P, NOTE, summary, value, conditions)


@pytest.mark.parametrize("value", [NOTE, INNER, None])
@pytest.mark.parametrize("conditions", [[OWNER + " ", INNER], [P, OWNER, INNER]])
def test_predicate_only_summary_still_rejects_padded_or_extra_split_note(value, conditions):
    assert DRIFT in check_row(P, NOTE, P, value, conditions)


@pytest.mark.parametrize("value", [NOTE, INNER, None])
@pytest.mark.parametrize(
    "broken",
    ["col_a =", "col_a = *", "col_a = ()", "col_a = (*)", "col_a IN ()", "col_a IN ((*))"],
)
def test_split_note_requires_complete_predicate(value, broken):
    assert not _complete_comparison(broken)
    for owner in (OWNER, OWNER + " "):
        assert DRIFT in check_row(broken, NOTE, f"| {broken} | {NOTE} |", value, [owner, INNER])


def test_removed_binding_heading_does_not_manufacture_split_adjacency():
    source = span("s", "## 规则1\n" + HEADER + ROW)
    claims = [_claim(ROW, 4, conditions=[OWNER, "规则1", INNER])]
    assert DRIFT in _codes((source, claims, [_item(4, "FILTER", NOTE, 1)]))


def test_split_note_cannot_borrow_adjacent_row():
    other = "| col_b = 1 | 标签乙(值固定) |"
    source = span("s", HEADER + ROW + "\n" + other)
    for conditions in ([OWNER, "值固定"], ["标签乙", "值固定"]):
        claims = [_claim(ROW, 3, conditions=conditions), _claim(other, 4)]
        assert DRIFT in _codes((source, claims, [_item(3, "FILTER", NOTE, 1, 2)]))


CHAIN = " AND ".join(["col_a = 1"] * 1200)


def test_deep_conjunction_checks_both_ends_without_recursion():
    assert _complete_comparison(f"{CHAIN} AND NOT (col_b BETWEEN 1 AND 2 OR col_c IN (1, 2))")
    assert not _complete_comparison(f"col_b IN () AND {CHAIN}")
    assert not _complete_comparison(f"{CHAIN} AND col_b = *")


@pytest.mark.parametrize("broken", ["col_b =", "col_b = ()", "col_b = *", "col_b IN ()", "col_b"])
def test_incomplete_leaf_invalidates_compound_comparison(broken):
    assert not _complete_comparison(f"col_a = 1 AND {broken}")


ROWS = ["| 名称 | 项甲 |", "| 数据表 | db_a.tbl_a |", "| 物理字段 | col_a |"]
AGGREGATE = "| 聚合方式 | `SUM(col_a)` |"


@pytest.mark.parametrize("key", ["聚合", "聚合方式", "汇总方式"])
def test_short_citation_allows_same_column_aggregate(key):
    rows = [*ROWS, f"| {key} | `SUM(col_a)` |"]
    candidate, blocked = mapping(rows, (2, 3), term="项甲")
    assert not blocked
    assert (candidate["start_line"], candidate["end_line"]) == (2, 3)
    assert candidate["proposed_column"] == "col_a"
    assert candidate["proposed_table_ref"] == "db_a.tbl_a"


@pytest.mark.parametrize(
    "extra",
    [
        "| 聚合方式 | `SUM(col_b)` |",
        "| 聚合 | `SUM(col_a + col_b)` |",
        "| 聚合方式 | `fn(col_a)` |",
        "| 备注 | `SUM(col_a)` |",
        "| 名称 | 项乙 |",
        "| 表名 | db_b.tbl_b |",
        "| 列 | col_b |",
        "列 | col_b",
    ],
)
def test_aggregate_does_not_authorize_competing_siblings(extra):
    assert_blocked([*ROWS, AGGREGATE, extra], (2, 3), term="项甲")


def test_aggregate_does_not_authorize_declaration_header():
    rows = ["| 名称 | 项乙 |", "|---|---|", *ROWS, AGGREGATE]
    assert_blocked(rows, (4, 5), term="项甲")


def test_competing_aggregate_functions_are_rejected_while_identical_repeat_passes():
    assert not mapping([*ROWS, AGGREGATE, "| 聚合 | `SUM(col_a)` |"], (2, 3), term="项甲")[1]
    assert_blocked([*ROWS, AGGREGATE, "| 聚合方式 | `AVG(col_a)` |"], (2, 3), term="项甲")
