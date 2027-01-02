"""Synthetic Stage 1 replays for prose, heading, row and mapping fidelity."""

from time import process_time
from types import SimpleNamespace

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item
from test_wave22a_s1_fidelity import DRIFT, INVERSION, receipt, replay

from semantica_agent.modules.documents.semantic_extraction import (
    _heading_ordinal_preserved,
    _valid_definition_rows,
)


@pytest.mark.parametrize("mark", ["*", "**"])
@pytest.mark.parametrize("plain", ["不要将甲与乙相加", "仅支持按甲查询", "若丙成立，甲不可取乙"])
def test_emphasis_is_symmetric(mark, plain):
    styled = plain.replace("甲", f" {mark}甲{mark} ").replace("乙", f" {mark}乙{mark} ").strip()
    assert not replay(styled, plain, "NEGATION")
    assert not replay(plain, styled, "NEGATION")


@pytest.mark.parametrize(
    "changed", ["甲不得取乙", "若丙成立，乙不得取甲", "若丙成立，甲可取乙", "甲不得取乙，若丙成立"]
)
def test_emphasis_keeps_qualifier_owner_and_order(changed):
    source = "若 **丙** 成立， **甲** 不可取乙"
    assert not replay(source, "若丙成立，甲不得取乙", "NEGATION")
    assert INVERSION in replay(source, changed, "NEGATION")


@pytest.mark.parametrize(
    "value",
    [
        "`**甲**`",
        "'**甲**'",
        "f('**甲**')",
        "a*b*c",
        "a**b**c",
        "f(a*b*c)",
        "a *b* c",
        "甲*乙*丙",
        "f(甲*乙*丙)",
    ],
)
def test_stars_in_payload_are_significant(value):
    source = f"甲不可取{value}"
    assert INVERSION in replay(source, source.replace("*", ""), "NEGATION")


@pytest.mark.parametrize(
    "source,summary",
    [
        ("甲：若 **乙** 成立，丙不可取丁", "若乙成立，丙不得取丁"),
        ("甲：若乙成立，丙不可取丁", "若乙成立，丙不可取丁"),
        ("甲不可取 **乙**", "甲不可取乙。乙例外。"),
        ("仅支持按 **甲** 查询", "仅支持按甲查询。也支持按乙查询"),
        ("若甲取消，乙 不得计入丙", "若甲完成，乙不得计入丙"),
    ],
)
def test_assertion_keeps_owner_and_rejects_extra_sentences(source, summary):
    assert INVERSION in replay(source, summary, "NEGATION")


@pytest.mark.parametrize("quote", ["`", "'", '"'])
def test_payload_is_protected_before_folding(quote):
    source = f"甲不可取{quote}Ａ{quote}"
    styled = source.replace("甲", "**甲**")
    assert not replay(source, styled, "NEGATION")
    assert INVERSION in replay(source, styled.replace("Ａ", "A"), "NEGATION")
    assert INVERSION in replay(styled, source.replace("Ａ", "A"), "NEGATION")


@pytest.mark.parametrize("plain", ["仅支持按 甲 查询", "仅支持按甲查询"])
def test_prose_spacing_is_symmetric(plain):
    styled = "仅支持按 **甲** 查询"
    assert not replay(styled, plain, "NEGATION")
    assert not replay(plain, styled, "NEGATION")


def test_emphasis_preserves_neighboring_clauses():
    source = "**甲** 取乙，丙不得取丁"
    assert not replay(source, "甲取乙，丙不得取丁", "NEGATION")
    assert INVERSION in replay(source, "乙取甲，丙不得取丁", "NEGATION")
    assert INVERSION in replay("仅支持按 **甲** 查询", "支持按甲查询", "NEGATION")


def test_nested_heading_call_protects_later_arguments():
    assert not _heading_ordinal_preserved("## f(g(x),③)", "f(g(x),3)。")
    assert _heading_ordinal_preserved("## f(g(x))，③", "f(g(x))，3。")


BODY = "标题（说明，消歧③条目）"


@pytest.mark.parametrize("ordinal", ["③", "3"])
@pytest.mark.parametrize("stop", ["。", "."])
def test_heading_sentence(ordinal, stop):
    summary = BODY.replace("③", ordinal) + stop
    assert not replay("## " + BODY, summary)
    source = span("s", f"## {BODY}\n## {BODY}")
    assert DRIFT in _codes((source, [_claim(summary, 1)], [_item(2, "FACT", None)]))


@pytest.mark.parametrize(
    "before,after",
    [
        ("③", "④"),
        ("③", "4"),
        ("③", ""),
        ("③甲②", "2甲3"),
        ("'③'", "'3'"),
        ("f('③')", "f('3')"),
        ("f(③)", "f(3)"),
        ("f(g(x),③)", "f(g(x),3)"),
    ],
)
def test_heading_sentence_preserves_identity(before, after):
    assert DRIFT in replay("## " + BODY.replace("③", before), BODY.replace("③", after) + "。")


PRED = "col_a <= f('X', '{arg_a}')"
NOTE = "说明(值仅示例)"
HEADER = "| 条件 | 说明 |\n|---|---|\n"
ROW = f"| {PRED} | {NOTE} |"


@pytest.mark.parametrize("separator", [None, "，", "；"])
@pytest.mark.parametrize("note", [NOTE, "说明(不固定)", "说明(≥90%固定)", "(值仅示例)", "(不固定)"])
def test_redundant_cells(separator, note):
    row = ROW.replace(NOTE, note)
    summary = separator.join((PRED, note)) if separator else row
    assert not replay(HEADER + row, summary, "FILTER", conditions=[PRED, note])


@pytest.mark.parametrize(
    "before,after",
    [
        ("<=", "<"),
        ("X", "x"),
        ("arg_a", "arg_b"),
        ("col_a", "col_b"),
        ("(值仅示例)", ""),
        ("值仅示例", "必须"),
        ("值仅示例", "90%"),
    ],
)
def test_both_row_renderings_must_be_grounded(before, after):
    changed = [v.replace(before, after) for v in (PRED, NOTE)]
    assert DRIFT in replay(HEADER + ROW, ROW, "FILTER", conditions=changed)
    assert DRIFT in replay(
        HEADER + ROW, ROW.replace(before, after), "FILTER", conditions=[PRED, NOTE]
    )


@pytest.mark.parametrize("delimiter", ["--", "/*", "*/"])
def test_predicate_keeps_comment_boundaries(delimiter):
    pred = f"col_a = col_b {' '.join(delimiter)} col_c AND col_d = 5"
    row = ROW.replace(PRED, pred)
    changed = pred.replace(" ".join(delimiter), delimiter)
    assert DRIFT in replay(HEADER + row, row, "FILTER", conditions=[changed, NOTE])
    quoted = f"col_a = '{delimiter}'"
    row = ROW.replace(PRED, quoted)
    assert not replay(HEADER + row, row, "FILTER", conditions=[quoted, NOTE])


def test_row_cannot_borrow_sibling_percentage():
    first, last = ROW.replace(NOTE, "20%"), ROW.replace(NOTE, "80%")
    assert DRIFT in replay(HEADER + first + "\n" + last, last, "FILTER", conditions=[PRED, "20%"])


NAME = "名称 | 指标甲"
COLUMN = "字段 | col_a"
TABLE = "表名 | db_a.tbl_a"
ROLES = [NAME, TABLE, COLUMN]


def binding(rows, lines=None, **changes):
    return receipt(rows, lines or (1, len(rows)), proposed_table_ref="db_a.tbl_a", **changes)


@pytest.mark.parametrize("lines", [(1, 7), (3, 7), (4, 6), (1, 6)])
@pytest.mark.parametrize("unit", ["", " XYZ", " %"])
def test_metadata_slice(lines, unit):
    rows = ["键 | 值", "---|---", "币种与方向 | XYZ、甲", NAME + unit, TABLE, COLUMN, "备注 | 乙"]
    candidate, blocked = binding(rows, lines)
    assert not blocked
    assert candidate["proposed_column"] == "col_a"
    assert candidate["proposed_table_ref"] == "db_a.tbl_a"


def test_metadata_without_recognized_roles_is_not_grounding():
    assert binding(["备注 | 指标甲", "范围 | db_a.tbl_a", "时间 | col_a"])[1]


@pytest.mark.parametrize("func", ["SUM", "AVG", "MIN", "MAX", "COUNT"])
@pytest.mark.parametrize("template", ["汇总方式 | `{}`", "聚合方式 | {}"])
def test_unary_aggregation_on_declared_column(func, template):
    assert not binding([*ROLES, template.format(f"{func}(col_a)")], (1, 3))[1]


@pytest.mark.parametrize("key", ["单位", "币种", "货币", "计价", "unit", "currency"])
def test_unit_requires_a_standalone_sibling_token(key):
    rows = [NAME + " XYZ", TABLE, COLUMN]
    assert not binding([*rows, f"{key} | XYZ"], (1, 3))[1]
    assert binding([*rows, f"{key} | XYZA"], (1, 3))[1]
    assert binding([*rows, "备注 | XYZ"], (1, 3))[1]
    assert binding([NAME + " 方向甲", TABLE, COLUMN, "币种与方向 | XYZ、方向甲"], (1, 3))[1]


@pytest.mark.parametrize(
    "extra",
    [
        "时间 | 2025-05-01",
        "备注 | 10%",
        "类型 | col_type，用于区分甲、乙、丙等",
        "不包含 | 项甲、项乙",
    ],
    ids=["date", "percentage", "enumeration", "list"],
)
def test_benign_metadata(extra):
    assert not binding([*ROLES, extra], (1, 3))[1]


@pytest.mark.parametrize("prefix", ["", "(甲) "])
def test_long_identifier_does_not_rescan_each_suffix(prefix):
    rows = [*ROLES, "备注 | " + prefix + "a" * 30000]
    text = "\n".join(f"| {row} |" for row in rows)
    source = span("s", text)
    candidate = SimpleNamespace(
        start_line=1,
        end_line=4,
        term="指标甲",
        proposed_column="col_a",
        proposed_table_ref="db_a.tbl_a",
        proposed_predicate=None,
    )
    start = process_time()
    assert _valid_definition_rows(candidate, text, source)
    assert process_time() - start < 2


def test_interleaved_metadata():
    assert not binding([NAME, "粒度 | 甲", COLUMN, "范围 | 乙", TABLE])[1]


@pytest.mark.parametrize(
    "extra",
    [
        *ROLES,
        "列 | col_b",
        "字段： | col_b",
        "**字段**： | col_b",
        "`表名` | db_a.tbl_b",
        "时间 | 2025-02-30",
        "来源字段 | col_b",
        "来源表名 | db_a.tbl_b",
        "_名称_ | 指标乙",
        "ｃｏｌｕｍｎ | col_b",
        "备注 | col_a % 2",
        "备注 | 甲除外",
        "备注 | `col_a` IS NULL",
        "备注 | `col_a` IS NOT NULL",
        "备注 | `col_a`、`col_b` 二选一",
        "备注 | col_a 或 col_b",
        "备注 | col_a、col_b 任选其一",
        "备注 | SUM(col_a)",
        *[f"备注 | 甲{op}乙" for op in ("减去", "加上", "乘以", "除以")],
        *[
            f"聚合方式 | {expr}"
            for expr in (
                "SUM(col_b)",
                "SUM(col_a, col_b)",
                "SUM(MAX(col_a))",
                "ROUND(col_a)",
                "SUM(col_a + col_b)",
            )
        ],
        "名称 | 指标乙",
        "表 | db_a.tbl_b",
        "备注 | 甲或乙",
        "备注 | col_a IN ('X')",
        "备注 | 排除甲",
        "备注 | 过滤甲",
        "条件 | 甲",
        "筛选 | 甲",
        "where | 甲",
        "表达式 | 甲",
        "公式 | 甲",
        "计算 | 甲",
        "算法 | 甲",
        *[f"备注 | 甲{op}乙" for op in "+-*/×÷=<>≠≤≥"],
    ],
)
def test_unsafe_sibling_blocks_even_outside_slice(extra):
    for end in (3, 4):
        candidate, blocked = binding([*ROLES, extra], (1, end))
        assert blocked and candidate["physical_mapping_blocked"]
        assert "proposed_column" not in candidate and "proposed_table_ref" not in candidate


@pytest.mark.parametrize(
    "name",
    [
        "指标甲 VERSION",
        "指标甲 OTHER",
        "指标乙 XYZ",
        "指标甲 xyz",
        "指标甲XYZ",
        "指标甲 乙",
        "指标甲 XYZ ABC",
        "指标甲 X1",
    ],
)
def test_unit_does_not_replace_term(name):
    assert binding([f"名称 | {name}", TABLE, COLUMN])[1]


def test_definition_requires_bounded_verbatim_unfenced_evidence():
    text = "\n".join(f"| {row} |" for row in ROLES)
    candidate = SimpleNamespace(
        start_line=1,
        end_line=3,
        term="指标甲",
        proposed_column="col_a",
        proposed_table_ref="db_a.tbl_a",
        proposed_predicate=None,
    )
    assert not _valid_definition_rows(candidate, text + " ", span("s", text))
    assert not _valid_definition_rows(candidate, text, span("s", text, 2))
    candidate.end_line = 4
    assert not _valid_definition_rows(candidate, text + "\n", span("s", text + "\n"))
    candidate.start_line = 2
    assert not _valid_definition_rows(candidate, text, span("s", f"```\n{text}\n```"))
    assert binding(ROLES, proposed_predicate="col_a")[1]
