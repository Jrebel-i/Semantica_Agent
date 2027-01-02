"""Synthetic V3 evidence, polarity and structured comparison regressions."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item
from test_wave22a_s1_fidelity import DRIFT, INVERSION, replay
from test_wave24a_s1_fidelity import FILTER, ROLES, TABLE, assert_blocked, mapping

from semantica_agent.modules.documents.semantic_extraction import (
    Stage1Candidate,
    _valid_definition_rows,
)


@pytest.mark.parametrize("rows", [[*ROLES, ""], [*TABLE, "", "- 说明甲 XX", ""]])
def test_declaration_preserves_authenticated_terminal_blank(rows):
    candidate, blocked = mapping(rows)
    assert not blocked
    assert candidate["end_line"] == len(rows)
    assert candidate["proposed_column"] == "col_a"
    assert_blocked([*rows, "- col_b", ""])
    source = span("s", "\n".join(rows))
    citation = Stage1Candidate.model_validate(candidate)
    assert _valid_definition_rows(citation, source.text, source)
    missing = citation.model_copy()
    del missing.section_id
    assert not _valid_definition_rows(missing, source.text, source)
    invalid = citation.model_copy(update={"section_id": "other"})
    assert not _valid_definition_rows(invalid, source.text, source)


@pytest.mark.parametrize("token", ["ＸＸ", "ＸX", "XＸ"])
def test_acronym_requires_original_ascii_spelling(token):
    assert_blocked([*TABLE, "", f"- 说明甲 {token}"])
    assert_blocked([f"| 指标甲 | db_a.tbl_a.col_a、{token} |"])


@pytest.mark.parametrize("other", ["ｄｂ＿ｂ．ｔｂｌ＿ｂ", "ｃｏｌ＿ｂ", "db_a．tbl_a．col_b"])
def test_width_cannot_hide_competing_identifiers(other):
    assert_blocked([*TABLE, "", f"- {other}"])
    assert_blocked([f"| 指标甲 | db_a.tbl_a.col_a、{other} |"])


@pytest.mark.parametrize("column", ["db_a", "tbl_a"])
def test_column_needs_its_own_token(column):
    assert_blocked(["| 指标甲 | `db_a.tbl_a` |"], proposed_column=column)
    for sep in (".", " "):
        row = f"| 指标甲 | db_a.tbl_a{sep}{column} |"
        assert not mapping([row], proposed_column=column)[1]


@pytest.mark.parametrize("sep", ["：", ":", ": "])
@pytest.mark.parametrize("value", ["col_a，表示甲，不是乙", "项甲 `col_a`；不据此声明项乙"])
def test_complete_negative_row_preserves_label_and_identifier(value, sep):
    row = f"| 属性甲 | {value} |"
    summary = "属性甲" + sep + value.replace("`", "") + "。"
    assert not replay(row, summary, "NEGATION")
    for changed in (
        summary.replace("col_a", "col_b"),
        summary.replace("属性甲", "属性乙"),
        summary.replace("不", ""),
        summary.split("不")[0],
        "不是乙",
        "不据此声明项乙",
    ):
        assert INVERSION in replay(row, changed, "NEGATION")


@pytest.mark.parametrize("fragment", ["`col_a`x", "x`col_a`"])
def test_negative_row_cannot_join_adjacent_identifiers(fragment):
    value = f"项甲 {fragment}；不据此声明项乙"
    row = f"| 属性甲 | {value} |"
    assert not replay(row, "属性甲：" + value, "NEGATION")
    assert INVERSION in replay(row, "属性甲：" + value.replace("`", ""), "NEGATION")


@pytest.mark.parametrize(
    "value,fragment",
    [
        ("col_a， 表示甲， 不是乙", "不是乙"),
        ("`col_a`，表示甲，不是乙。", "不是乙"),
        ("以 col_k 为属性； 不在本场景声明项甲。", "不在本场景声明项甲"),
        ("项甲 `col_a`； 不据此声明项乙", "不据此声明项乙"),
    ],
)
def test_negative_row_shape_survives_spacing_and_punctuation(value, fragment):
    row = f"| 甲阶段 | {value} |"
    assert not replay(row, "甲阶段：" + value, "NEGATION")
    assert INVERSION in replay(row, fragment, "NEGATION")


@pytest.mark.parametrize(
    "key",
    [
        "甲期", "在甲场景下", "前提甲", "甲期间", "仅甲时", "自甲起", "甲阶段", "当甲", "若甲",
        "截至甲", "至甲", "甲周期", "甲区间", "甲范围", "甲条件", "甲场景", "甲情形",
        "甲前", "甲后", "甲乙", "字段甲阶段",
    ],
)
@pytest.mark.parametrize("identifier", ["col_a", "`col_a`"])
def test_temporal_or_conditional_subject_cannot_detach(key, identifier):
    row = f"| {key} | {identifier}，表示甲，不是乙 |"
    assert INVERSION in replay(row, "col_a 表示甲，并非乙", "NEGATION")


def test_exclusion_prefix_is_bound_to_claim_term():
    source = span("s", "| 不包含 | 项甲、项乙 |")
    for summary in ("指标甲不包含项甲、项乙", "指标乙不包含项甲、项乙", "指标甲不包含项甲"):
        claim = dict(_claim(summary, 1), term="指标甲")
        codes = _codes((source, [claim], [_item(1, "NEGATION", None)]))
        assert (INVERSION in codes) == (summary != "指标甲不包含项甲、项乙")


def test_heading_keeps_quoted_and_nested_sql_payloads():
    source = "## 标题甲（项甲③说明，f(g('X'), 甲)）"
    summary = "标题甲(项甲③ 说明，f(g('X'), 甲))"
    assert not replay(source, summary)
    for old, new in (("X", "x"), ("g('X')", "g（'X'）"), (", 甲", ", 乙")):
        assert DRIFT in replay(source, summary.replace(old, new))


def test_both_prohibitions_must_survive_even_with_a_shared_operand():
    source = "不要跨 col_a 累加，也不要用 col_a 过滤"
    summary = source.replace("不要", "不得")
    assert not replay(source, summary, "NEGATION")
    for changed in (summary.split("，")[0], summary.replace("也不得", "也可以")):
        assert INVERSION in replay(source, changed, "NEGATION")
    item = _item(1, "NEGATION", "不要跨 col_a 累加")
    assert not _codes((span("s", source), [_claim(summary, 1)], [item]))
    truncated = _claim("不要跨 col_a 累加", 1)
    assert INVERSION in _codes((span("s", source), [truncated], [item]))


def test_numeric_heading_preserves_original_spacing():
    source = "## 标题 ③ 说明"
    assert not replay(source, "标题 3 说明")
    for ordinal in ("④", "4"):
        assert DRIFT in replay(source, f"标题 {ordinal} 说明")


def test_heading_presentation_preserves_ordinal_and_arguments():
    body = "标题甲（说明甲，消歧③说明乙）"
    summary = "标题甲(说明甲，消歧 ③ 说明乙)"
    assert not replay("## " + body, summary)
    for changed in (summary.replace("③", "④"), "标题甲(说明乙，消歧 ③ 说明甲)"):
        assert DRIFT in replay("## " + body, changed)
    for literal in ("'③'", "`③`", "f(③)", "f('③')"):
        changed = body.replace("③", literal.replace("③", "③ "))
        assert DRIFT in replay("## " + body.replace("③", literal), changed)


@pytest.mark.parametrize("before,after", [("不要", "不得"), ("不得", "不要")])
def test_dual_prohibitions_keep_governor_and_order(before, after):
    source = f"若甲成立，{before}跨 col_a 累加，也{before}用 col_b 过滤"
    summary = source.replace(before, after)
    assert not replay(source, summary, "NEGATION")
    for changed in (
        summary.split("，也")[0], summary.replace("若甲成立，", ""),
        summary.replace(after, "可以", 1), summary.replace("col_b", "col_a"),
        f"若甲成立，{after}用 col_b 过滤，也{after}跨 col_a 累加",
    ):
        assert INVERSION in replay(source, changed, "NEGATION")


@pytest.mark.parametrize("reverse", [False, True])
def test_alias_in_prohibition_requires_exact_owner(reverse):
    before, after = "项甲（alias_a）不得取乙", "项甲 alias_a不得取乙"
    if reverse:
        before, after = after, before
    assert not replay(before, after, "NEGATION")
    for changed in (after.replace("项甲", "项乙"), after.replace("alias_a", "alias_b")):
        assert INVERSION in replay(before, changed, "NEGATION")


@pytest.mark.parametrize(
    "wrapped,flat",
    [
        ("项甲（alias_a）col_b", "项甲 alias_acol_b"),
        ("fn(x)。", "fn x。"),
        ("说明，fn(x)取甲。", "说明，fn x取甲。"),
        ("项乙（alias_a）。", "项甲 alias_a。"),
        ("说明，项乙（alias_a）取甲。", "说明，项甲 alias_a取甲。"),
        ("项甲（alias_a）取甲。", "项甲 alias_b取甲。"),
    ],
)
def test_embedded_alias_and_call_boundaries(wrapped, flat):
    for source, summary in ((wrapped, flat), (flat, wrapped)):
        assert DRIFT in replay(source, summary)


def test_alias_restatement_keeps_neighboring_pairs():
    source = "项甲（alias_a），项乙（alias_b）。"
    summary = "项甲 alias_a，项乙（alias_b）。"
    assert not replay(source, summary)
    assert not replay(summary, source)
    assert DRIFT in replay(source, summary.replace("alias_a", "alias_b"))
    assert DRIFT in replay(source, summary.replace("项甲", "项丙"))


def test_prohibition_cannot_fuse_alias_and_identifier():
    wrapped = "项甲（alias_a）col_b不得取乙"
    flat = "项甲 alias_acol_b不得取乙"
    for source, summary in ((wrapped, flat), (flat, wrapped)):
        assert INVERSION in replay(source, summary, "NEGATION")


def test_alias_keeps_owner_and_identifier():
    source = "项甲（alias_a）"
    assert not replay(source, "项甲 alias_a")
    for changed in ("项乙 alias_a", "项甲 alias_b", "项甲"):
        assert DRIFT in replay(source, changed)
    assert not replay("项甲 alias_a", source)
    assert DRIFT in replay("项甲 alias_a", "项甲（alias_b）")
    assert DRIFT in replay("fn(alias_a)", "fn alias_a")
    assert DRIFT in replay("fn alias_a", "fn(alias_a)")


CASE = "SUM(CASE WHEN col_a IN (A, B) THEN col_b ELSE 0 END)"


def excluded(source, summary):
    item = _item(1, "EXCEPTION", None, polarity="EXCLUDED")
    return _codes((span("s", source), [_claim(summary, 1)], [item]))


def test_case_cannot_borrow_identical_formula_from_another_line():
    source = span("s", CASE + "\n" + CASE)
    item = _item(2, "EXCEPTION", "0", polarity="EXCLUDED")
    assert INVERSION in _codes((source, [_claim(CASE, 1)], [item]))
    assert not _codes((source, [_claim(CASE, 2)], [item]))


def test_explicit_case_negation_does_not_need_an_else_branch():
    source = "CASE WHEN col_a NOT IN (A, B) THEN col_b END"
    assert not excluded(source, source)
    assert INVERSION in excluded(source, source.replace(" NOT", ""))


def test_searched_case_proves_implicit_polarity():
    assert not excluded(CASE, CASE)
    for old, new in ((" IN", " NOT IN"), (", B", ""), ("0", "1"), ("col_b", "col_c")):
        assert INVERSION in excluded(CASE, CASE.replace(old, new))


@pytest.mark.parametrize(
    "source",
    [
        CASE.replace("CASE WHEN", "CASE col_a WHEN"),
        CASE.replace(" ELSE 0", ""),
        CASE.replace("ELSE 0", "ELSE col_c"),
        CASE.replace("ELSE", "WHEN col_c THEN 1 ELSE"),
        "SUM(col_a)",
    ],
)
def test_no_implicit_proof_for_other_expressions(source):
    assert INVERSION in excluded(source, source)


def test_fact_note_with_inline_predicate():
    note = "说明甲(值仅示例)"
    row = f"| `col_t >= 2026-01-01` | {note} |"
    source = span("s", FILTER + row)
    item = _item(3, "FACT", note)
    assert not _codes((source, [_claim(row, 3)], [item]))
    for changed in (row.replace(">=", ">"), row.replace("仅示例", "必须")):
        assert DRIFT in _codes((source, [_claim(changed, 3)], [item]))


@pytest.mark.parametrize(
    "predicate,note",
    [("col_t <= f('X', '%H')", "说明甲(值仅示例)"), ("col_g = G", "说明乙(≥90%固定)")],
)
def test_fact_note_uses_only_the_proved_row(predicate, note):
    row = f"| {predicate} | {note} |"
    source = span("s", FILTER + "| col_b = B | 说明丙(必须) |\n" + row)

    def check(summary, **fields):
        return _codes((source, [_claim(summary, 4, **fields)], [_item(4, "FACT", note)]))

    assert not check(row)
    assert not check(f"{note}：{predicate}", conditions=[predicate, note])
    assert DRIFT in check(row, conditions=[predicate, "说明丙(必须)"])
    assert DRIFT in _codes((source, [_claim(row, 3)], [_item(4, "FACT", note)]))
    for old, new in (
        ("<=", "<"), ("%H", "%h"), ("90", "80"), ("仅示例", "必须"), (note, "说明丙(必须)")
    ):
        if old in row:
            assert DRIFT in check(row.replace(old, new))


def test_embedded_ascii_calls_cannot_drop_parens_and_allow_sql_case():
    for src, dropped in (
        ("金额为 SUM(col_a)。", "金额为 SUM col_a。"),
        ("使用 fn(x) 计算。", "使用 fn x 计算。"),
    ):
        source = span("s", src)
        assert DRIFT in _codes((source, [_claim(dropped, 1)], [_item(1, "FACT", None)]))
    src = "金额为 SUM(col_a)。"
    lowered = _claim("金额为 sum(col_a)。", 1)
    assert not _codes((span("s", src), [lowered], [_item(1, "FACT", None)]))
