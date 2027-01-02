"""Synthetic Stage 1 regressions for physical evidence ownership."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item
from test_wave22a_s1_fidelity import DRIFT, replay
from test_wave24a_s1_fidelity import assert_blocked, mapping

from semantica_agent.modules.documents.semantic_extraction import Stage1ExtractResponse

HEADER = "| 甲 | 乙 |\n|---|---|\n"
P = "col_t <= fn('<time>', '%Y-%m-%d %H:%M:%S')"
NOTE = "标签甲(值仅示例)"
NOTES = [
    (P, "标签甲", "值仅示例"),
    ("col_g = 'G3'", "标签乙", "≥90%固定"),
    ("col_c = 'X'", "标签丙", "不固定"),
]
KINDS = ("FACT", "SCOPE", "FILTER", "CLASSIFICATION", "BOUNDARY")


def check_row(predicate, note, summary, value, conditions=(), kind="SCOPE"):
    source = span("s", HEADER + f"| {predicate} | {note} |")
    claim = _claim(summary, 3, kind="filter", conditions=list(conditions))
    return _codes((source, [claim], [_item(3, kind, value)]))


@pytest.mark.parametrize(
    "predicate", ["col_a =", "甲!", "= 'X'", "col_a <=", "col_a = ()", "col_a = *", "col_a IN ()"]
)
def test_incomplete_comparison_cannot_own_note(predicate):
    note = "标签甲(仅示例)"
    summary = f"{predicate}，标签甲，仅示例。"
    assert DRIFT in check_row(predicate, note, summary, note, ["仅示例"])
    assert DRIFT in check_row(predicate, note, f"| {predicate} | {note} |", note)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("summary,conditions", [(P, [NOTE]), (NOTE, [P]), ("col_t", [P, NOTE])])
def test_conditions_cannot_complete_a_partial_note_summary(kind, summary, conditions):
    assert DRIFT in check_row(P, NOTE, summary, NOTE, conditions, kind)


@pytest.mark.parametrize("separator", [":", "：", ",", "，", ";", "；", "()", "（）"])
def test_equivalent_condition_presentations(separator):
    note = f"标签甲{separator[0]}值仅示例{separator[1:]}"
    compact = P.replace(" <= ", "<=").replace(", ", ",")
    for conditions in ([note], [note + "。"], [compact], [compact, note, "值仅示例"]):
        assert not check_row(P, NOTE, f"| {P} | {NOTE} |", NOTE, conditions, "FACT")
        assert not check_row(P, NOTE, f"{compact}，{note}", NOTE, conditions)
    assert DRIFT in check_row(P, NOTE, f"{compact}，{note}", NOTE, [compact.replace("%H", "%h")])


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("predicate,owner,inner", NOTES)
def test_annotation_belongs_to_proved_predicate(kind, predicate, owner, inner):
    note = f"{owner}({inner})"
    for value in (note, inner):
        assert not check_row(predicate, note, f"{predicate}，{note}", value, kind=kind)
        summary = f"{predicate}，{owner}，{inner}。"
        assert not check_row(predicate, note, summary, value, [inner], kind)


@pytest.mark.parametrize("predicate,owner,inner", NOTES)
@pytest.mark.parametrize("template", ["{}({})", "{}（{}）", "{}，{}。", "{}：{}"])
def test_complete_summary_owns_each_repetition(predicate, owner, inner, template):
    note = f"{owner}({inner})"
    summary = f"{predicate}，{template.format(owner, inner)}"
    prose = f"{owner}，{inner}"
    for conditions in (
        [],
        [predicate],
        [predicate, note],
        [predicate, prose],
        [predicate, inner],
        [inner],
        [prose],
        [inner, predicate, note],
    ):
        assert not check_row(predicate, note, summary, note, conditions)


@pytest.mark.parametrize(
    "index,old,new",
    [
        (0, "<=", "<"),
        (0, "%m", "%M"),
        (0, "%H", "%h"),
        (0, "<time>", "<Time>"),
        (0, "值仅示例", "值固定"),
        (1, "≥90%", ">90%"),
        (1, "≥90%", ">=90%"),
        (1, "≥90%", "≥80%"),
        (1, "≥90%", "≥90"),
        (1, "G3", "G4"),
        (2, "不固定", "固定"),
    ],
)
def test_both_copies_must_be_exact(index, old, new):
    predicate, owner, inner = NOTES[index]
    note = f"{owner}({inner})"
    summary = f"{predicate}，{owner}，{inner}。"
    assert DRIFT in check_row(predicate, note, summary.replace(old, new), note, [predicate, inner])
    changed = [part.replace(old, new) for part in (predicate, inner)]
    assert DRIFT in check_row(predicate, note, summary, note, changed)
    if old in note:
        assert DRIFT in check_row(predicate, note, summary, note, [note.replace(old, new)])
    assert DRIFT in check_row(predicate, note, summary, note, [predicate, inner, *changed])


@pytest.mark.parametrize("kind", KINDS)
def test_adjacent_annotation_is_not_a_local_repetition(kind):
    first = f"| {P} | 标签甲(值仅示例) |"
    second = "| col_b = 'B' | 标签乙(必须) |"
    source = span("s", HEADER + first + "\n" + second)
    item = _item(3, kind, "标签甲(值仅示例)", 1, 2)
    for borrowed in ("必须", "标签乙(必须)", "col_b = 'B'"):
        claims = [_claim(first, 3, conditions=[P, borrowed]), _claim(second, 4)]
        assert DRIFT in _codes((source, claims, [item]))
    claims = [_claim(first, 3), _claim(second, 4)]
    assert not _codes((source, claims, [item]))
    for value in ("标签甲(值仅示例)", "值仅示例", "标签乙(必须)", "必须"):
        wrong = _item(4, kind, value, 1, 2, start=3)
        assert DRIFT in _codes((source, claims, [wrong]))


@pytest.mark.parametrize("kind", KINDS)
def test_header_and_only_data_row_are_one_physical_proof(kind):
    note = "标签甲（值仅示例）"
    source = span("s", HEADER + f"| `{P}` | {note} |")
    item = _item(3, kind, "值仅示例", start=1)
    claim = _claim(f"标签甲：值仅示例： `{P}`。", 1, 3, conditions=[P, "值仅示例"])
    assert not _codes((source, [claim], [item]))
    partial = _item(3, kind, "值仅示例", start=2)
    assert DRIFT in _codes((source, [claim], [partial]))
    claim["conditions"].append("值固定")
    assert DRIFT in _codes((source, [claim], [item]))


def test_row_proof_still_checks_classification_scope_and_time():
    note = "标签甲(值仅示例)"
    row = f"| {P} | {note} |"
    source = span("s", HEADER + row)
    item = _item(3, "FILTER", note)
    for fields in ({"scope": "项乙"}, {"effective_from": "2025-01-01"}):
        assert _codes((source, [_claim(row, 3, **fields)], [item]))
    assert "CLASSIFICATION_LOSS" in _codes((source, [_claim(row, 3, kind="reference")], [item]))


@pytest.mark.parametrize(
    "body",
    ["组合甲 = 项乙不固定，需验证", "项甲累计，标记③项乙", "项甲，fn('X', g(1))，`col_a`不固定"],
)
@pytest.mark.parametrize("pair", ["()", "（）"])
def test_heading_preserves_only_the_outer_presentation(body, pair):
    source = f"## 标题甲{pair[0]}{body}{pair[1]}"
    for summary in (f"标题甲({body})", f"标题甲（{body}）", f"标题甲，{body}。", f"标题甲：{body}"):
        assert not replay(source, summary)


@pytest.mark.parametrize(
    "changed",
    [
        "标题乙，项甲累计，标记③项乙",
        "标题甲，标记③项乙",
        "标题甲：标记③项乙，项甲累计",
        "标题甲，项甲累计，标记④项乙",
        "标题甲，项甲累计，③标记项乙",
        "标题甲，项甲累计，标记③项乙。。",
    ],
)
def test_heading_requires_ordered_clauses_and_ordinal(changed):
    assert DRIFT in replay("## 标题甲（项甲累计，标记③项乙）", changed)


@pytest.mark.parametrize(
    "old,new",
    [("不固定", "固定"), ("'X'", "'x'"), ("col_a", "col_b"), ("g(1)", "g（1）"), ("项甲，", "")],
)
def test_ordinary_heading_keeps_restrictions_and_calls(old, new):
    body = "项甲，fn('X', g(1))，`col_a`不固定"
    for summary in (f"标题甲({body})", f"标题甲，{body}。"):
        assert DRIFT in replay(f"## 标题甲（{body}）", summary.replace(old, new))


@pytest.mark.parametrize("body", ["组合甲 = 项乙不固定，需验证", "项甲累计，标记③项乙"])
def test_heading_requires_own_unfenced_line(body):
    heading = f"## 标题甲（{body}）"
    for text, line in [(f"{heading}\n{heading}", 1), (f"```\n{heading}\n```", 2)]:
        for summary in (f"标题甲({body})", f"标题甲，{body}。"):
            assert DRIFT in _codes(
                (span("s", text), [_claim(summary, line)], [_item(2, "FACT", None)])
            )


def test_mixed_heading_owner_keeps_restriction():
    source = "## 标题A（项目乙，不固定）"
    assert not replay(source, "标题A，项目乙，不固定")
    assert DRIFT in replay(source, "标题A，项目乙，固定")


@pytest.mark.parametrize("terminal", ["。", "."])
def test_heading_keeps_content_punctuation(terminal):
    source = f"## 标题甲（项甲不固定{terminal}）"
    assert not replay(source, f"标题甲，项甲不固定{terminal}")
    assert DRIFT in replay(source, f"标题甲，项甲不固定{terminal}{terminal}")
    assert not replay("## 标题甲（项甲不固定）", f"标题甲（项甲不固定）{terminal}")


@pytest.mark.parametrize("ordinal", ["", "③"])
def test_multiline_claim_requires_separate_proof_only_for_ordinal(ordinal):
    heading = f"## 标题甲（项甲{ordinal}不固定）"
    source = span("s", heading + "\n项乙")
    claim = _claim(heading, 1, 2)
    codes = _codes((source, [claim], [_item(1, "FACT", None)]))
    assert (DRIFT in codes) == bool(ordinal)


NAME = "| 名称 | 项甲 UNIT |"
TABLE = "| 数据表 | db_a.tbl_a |"
COLUMN = "| 物理字段 | col_a |"
ROWS = [NAME, TABLE, COLUMN]


def test_mapping_can_resolve_unique_name_without_extending_citation():
    for rows, term in [
        (ROWS, "项甲 UNIT"),
        (["| 名称 | 项甲 |", TABLE, COLUMN], "项甲"),
        ([*ROWS, "| 单位 | UNIT |"], "项甲"),
    ]:
        candidate, blocked = mapping(rows, (2, 3), term=term)
        assert not blocked
        assert (candidate["start_line"], candidate["end_line"]) == (2, 3)
        assert candidate["proposed_table_ref"] == "db_a.tbl_a"
        assert candidate["proposed_column"] == "col_a"


@pytest.mark.parametrize(
    "changes",
    [{"term": "项乙"}, {"proposed_table_ref": "db_b.tbl_b"}, {"proposed_column": "col_b"}],
)
def test_mapping_requires_exact_declarations(changes):
    assert_blocked(ROWS, (2, 3), **{"term": "项甲 UNIT", **changes})


@pytest.mark.parametrize(
    "extra",
    [
        "| 名称 | 项乙 |",
        "| 表名 | db_b.tbl_b |",
        "| 列 | col_b |",
        "| 备注 | col_b |",
        "| 单位 col_b | UNIT |",
        "| col_b | 甲 |",
        "| 备注 | 甲 | 乙 |",
        NAME,
        TABLE,
        COLUMN,
    ],
)
def test_mapping_rejects_competing_siblings(extra):
    assert_blocked([*ROWS, extra], (2, 3), term="项甲 UNIT")


@pytest.mark.parametrize(
    "rows,lines",
    [
        ([NAME, COLUMN, TABLE], (2, 3)),
        ([*ROWS, "| 备注 | 甲 | 乙 |", "| 列 | col_b |"], (2, 3)),
        (["| 名称 | 项乙 |", "|---|---|", *ROWS], (4, 5)),
        (["| 列 | col_b |", "| 备注 | 甲 | 乙 |", *ROWS], (4, 5)),
    ],
)
def test_inherited_name_requires_one_ordered_physical_table(rows, lines):
    assert_blocked(rows, lines, term="项甲 UNIT")


def test_mapping_name_must_be_in_the_same_frozen_span():
    def blocked(spans):
        result = Stage1ExtractResponse(
            mentions=[],
            source_coverage=[],
            candidates=[
                dict(
                    candidate_id="c",
                    term="项甲 UNIT",
                    summary="项甲",
                    section_id="section",
                    start_line=49,
                    end_line=50,
                    proposed_table_ref="db_a.tbl_a",
                    proposed_column="col_a",
                )
            ],
        )
        return result.sanitize(spans, "warehouse")[1]

    assert not blocked([span("s", "\n".join(ROWS), 48)])
    assert blocked([span("a", NAME, 48), span("b", TABLE + "\n" + COLUMN, 49)])


def test_mapping_cannot_cross_table_or_span_or_omit_physical_row():
    assert_blocked([NAME, "", TABLE, COLUMN], (3, 4), term="项甲 UNIT")
    assert_blocked([TABLE, COLUMN], (1, 2), term="项甲 UNIT")
    for line in (2, 3):
        assert_blocked(ROWS, (line, line), term="项甲 UNIT")
        assert_blocked([NAME, ROWS[line - 1]], (1, 2), term="项甲 UNIT")


def test_round2_compound_pred_spaced_note_call_headings_unit_key_and_unframed_row():
    # B1: compound AND predicates remain accepted as complete comparisons.
    compound = "col_t = fn('<time>') AND col_x = 1"
    assert not check_row(compound, NOTE, f"{compound}，标签甲，值仅示例。", NOTE, ["值仅示例"])
    broken = "col_t = 1 AND col_x ="
    assert DRIFT in check_row(broken, NOTE, f"{broken}，标签甲，值仅示例。", NOTE)
    # B3: spaced ASCII colon annotations on FACT remain accepted.
    assert not check_row(P, NOTE, f"{P}，标签甲: 值仅示例", NOTE, [P, "标签甲: 值仅示例"], "FACT")
    assert not check_row(P, NOTE, f"| {P} | {NOTE} |", NOTE, [P, "标签甲: 值仅示例"], "FACT")
    # B4: executable call owners with prefix or dotted qualifier cannot be flattened.
    assert DRIFT in replay("## 计算公式 SUM(ROUND(col_a))", "计算公式 SUM，ROUND(col_a)")
    assert DRIFT in replay("## db_a.fn(ROUND(col_a))", "db_a.fn，ROUND(col_a)")
    assert not replay("## 标题A（项目乙，不固定）", "标题A，项目乙，不固定。")
    assert DRIFT in replay("## 标题A（项目乙，不固定）", "标题A，项目乙，固定。")
    # B6: legitimate compound unit key 计价单位 passes while undeclared column in key stays blocked.
    assert not mapping([*ROWS, "| 计价单位 | UNIT |"], (2, 3), term="项甲 UNIT")[1]
    assert_blocked([*ROWS, "| 单位 col_b | UNIT |"], (2, 3), term="项甲 UNIT")
    # B7: unframed multi-cell pipe row cannot hide a subsequent competing column.
    assert_blocked([*ROWS, "备注 | 甲 | 乙", "列 | col_b"], (2, 3), term="项甲 UNIT")
