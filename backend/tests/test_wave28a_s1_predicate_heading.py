"""Stage 1 V3 evidence ownership for predicate notes and heading literals."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import DRIFT, _claim, _codes, _item
from test_wave26a_s1_where_headings_mapping import HEADER, NOTE, check_row

PREDICATE = "col_t <= fn_x('<time>', '%Y-%m-%d %H:%M:%S')"
ROW = f"| {PREDICATE} | {NOTE} |"
BODY = "标题甲（内容甲，标记③，非生成）"


@pytest.mark.parametrize("operator", ["<=", ">="])
@pytest.mark.parametrize("summary", [ROW, f"{NOTE}: {PREDICATE}"])
def test_condition_owns_complete_predicate_annotation(operator, summary):
    assert not check_row(
        PREDICATE.replace("<=", operator),
        NOTE,
        summary.replace("<=", operator),
        NOTE,
        kind="CONDITION",
    )


@pytest.mark.parametrize(
    "summary",
    [
        PREDICATE,
        NOTE,
        ROW.replace("<=", "<"),
        ROW.replace("col_t", "col_a"),
        ROW.replace("fn_x", "fn_y"),
        ROW.replace("<time>", "<time_a>"),
        ROW.replace("%H", "%h"),
        ROW.replace("'", '"'),
        ROW.replace("标签甲", "标签乙"),
        ROW.replace("值仅示例", "值固定"),
        ROW.replace("(值仅示例)", ""),
        f"| {NOTE} | {PREDICATE} |",
    ],
)
def test_condition_requires_both_original_cells(summary):
    assert DRIFT in check_row(PREDICATE, NOTE, summary, NOTE, kind="CONDITION")


@pytest.mark.parametrize(
    "summary,valid",
    [
        ("{pred} | {note}", True),
        ("| {pred} | {note}", False),
        ("{pred} | {note} |", False),
        ("{pred} || {note}", False),
        ("{pred} | 甲 | {note}", False),
        ("{note} | {pred}", False),
    ],
)
def test_condition_summary_without_outer_pipes_requires_exactly_two_cells(summary, valid):
    note = "时间筛选(值仅示例)"
    rendered = summary.format(pred=PREDICATE, note=note)
    codes = check_row(PREDICATE, note, rendered, note, kind="CONDITION")
    assert not codes if valid else DRIFT in codes


@pytest.mark.parametrize(
    "bad_pred,bad_note",
    [
        (PREDICATE.replace("<=", ">="), "时间筛选(值仅示例)"),
        (PREDICATE.replace("col_t", "col_b"), "时间筛选(值仅示例)"),
        (PREDICATE, "时间筛选(值固定)"),
    ],
)
def test_unframed_summary_rejects_cell_mutations(bad_pred, bad_note):
    note = "时间筛选(值仅示例)"
    assert DRIFT in check_row(
        PREDICATE, note, f"{bad_pred} | {bad_note}", note, kind="CONDITION"
    )


@pytest.mark.parametrize(
    "malformed_note",
    ["时间筛选(值仅示例", "时间筛选(值仅示例）", "时间筛选(值仅示例))"],
)
def test_malformed_parenthetical_note_is_rejected_even_with_exact_cells(malformed_note):
    for literal in (malformed_note, None, "时间筛选", "值仅示例"):
        assert DRIFT in check_row(
            PREDICATE,
            malformed_note,
            f"{PREDICATE} | {malformed_note}",
            literal,
            kind="CONDITION",
        )
        assert DRIFT in check_row(
            PREDICATE,
            malformed_note,
            f"| {PREDICATE} | {malformed_note} |",
            literal,
            kind="CONDITION",
        )


def test_numeric_parenthetical_note_stays_accepted_with_balanced_parens():
    note = "时间筛选(最近7天)"
    assert not check_row(PREDICATE, note, f"| {PREDICATE} | {note} |", note, kind="CONDITION")
    assert not check_row(PREDICATE, note, f"{PREDICATE} | {note}", note, kind="CONDITION")


def test_prose_summary_with_embedded_pipe_literal_stays_accepted():
    note = "时间筛选(值仅示例)"
    pred = r"col_a = 'A\|B'"
    assert not check_row(pred, note, f"{note}: `{pred}`", note, kind="CONDITION")


def test_predicate_only_summary_cannot_borrow_note_from_conditions():
    assert DRIFT in check_row(PREDICATE, NOTE, PREDICATE, NOTE, [NOTE], kind="CONDITION")


def test_formula_cannot_use_condition_annotation_proof():
    assert DRIFT in check_row(PREDICATE, NOTE, ROW, NOTE, kind="FORMULA")


@pytest.mark.parametrize("literal", [NOTE, "值仅示例"])
@pytest.mark.parametrize(
    "predicate",
    [
        "col_a =",
        "col_a = *",
        "col_a = ()",
        "col_a = (col_b = *)",
        "col_a = (col_b = ())",
        "col_a = fn_x(,2)",
        "col_a = fn_x(1,)",
        "col_a = fn_x(1,,2)",
        "SUM(*) > 1",
    ],
)
def test_condition_annotation_requires_complete_comparison(predicate, literal):
    assert DRIFT in check_row(
        predicate, NOTE, f"| {predicate} | {NOTE} |", literal, kind="CONDITION"
    )


@pytest.mark.parametrize("literal", [NOTE, "值仅示例"])
@pytest.mark.parametrize(
    "predicate",
    [
        "col_a = (col_b + 1)",
        "col_a = (col_b = 1)",
        "col_a = fn_x(1, 2)",
        "col_a = fn_x('a,,b', ',')",
        "COUNT(*) > 1",
        "COUNT(1) > 1",
    ],
)
def test_condition_accepts_complete_nested_operands(predicate, literal):
    assert not check_row(predicate, NOTE, f"| {predicate} | {NOTE} |", literal, kind="CONDITION")


def test_condition_cannot_borrow_an_identical_row_or_span_two_rows():
    source = span("s", HEADER + ROW + "\n" + ROW)
    claims = [_claim(ROW, line, kind="filter") for line in (3, 4)]
    assert DRIFT in _codes((source, claims, [_item(4, "CONDITION", NOTE, 1)]))
    assert DRIFT in _codes((source, claims, [_item(4, "CONDITION", NOTE, 1, 2, start=3)]))


def test_condition_annotation_cannot_reverse_polarity():
    claim = _claim(ROW, 3, kind="filter", exceptions=[NOTE])
    item = _item(3, "CONDITION", NOTE, polarity="REQUIRED")
    assert DRIFT in _codes((span("s", HEADER + ROW), [claim], [item]))


def excluded_codes(predicate, note=NOTE):
    row = f"| {predicate} | {note} |"
    claim = _claim(row, 3, kind="filter")
    item = _item(3, "CONDITION", note, polarity="EXCLUDED")
    return _codes((span("s", HEADER + row), [claim], [item]))


@pytest.mark.parametrize(
    "payload", ["'<time>'", "'a'", "'not'", "'without'", '"not"', "'排除'", "'!='"]
)
def test_excluded_condition_rejects_positive_filter(payload):
    assert excluded_codes(PREDICATE.replace("'<time>'", payload)) == {"NEGATION_INVERSION"}


@pytest.mark.parametrize("predicate", ["col_a != 'a'", "col_a <> 'a'", "col_a NOT IN ('a', 'b')"])
def test_excluded_condition_preserves_negative_operator(predicate):
    assert not excluded_codes(predicate)


@pytest.mark.parametrize("note", ["排除乙", "不取乙"])
def test_excluded_condition_preserves_unquoted_note(note):
    assert not excluded_codes(PREDICATE, note)


def heading_codes(body, summary, *, prefix=False):
    heading = "## " + body
    literal = heading if prefix else body
    return _codes((span("s", heading), [_claim(summary, 1)], [_item(1, "FACT", literal)]))


@pytest.mark.parametrize("prefix", [True, False])
@pytest.mark.parametrize(
    "summary",
    [
        "## " + BODY,
        BODY,
        "标题甲 (内容甲，标记③，非生成)",
        "标题甲，内容甲，标记③，非生成",
        BODY + "。",
        BODY.replace("③", "3"),
        BODY.replace("③", " ③ "),
    ],
)
def test_complete_heading_literal_retains_ownership(prefix, summary):
    assert not heading_codes(BODY, summary, prefix=prefix)


NESTED = "标题甲（内容甲，标记③，fn_x(g(1), '甲')）"


@pytest.mark.parametrize("body", [NESTED, "标题甲（内容甲，非生成）"])
def test_parenthetical_literal_allows_lossless_heading_gap(body):
    assert not heading_codes(body, body.replace("（", " （"))


@pytest.mark.parametrize(
    "old,new",
    [
        ("③", "④"),
        ("标题甲", "标题乙"),
        ("内容甲", "内容乙"),
        ("g(1)", "g(2)"),
        ("g(1)", "g（1）"),
        ("'甲'", '"甲"'),
        ("'甲'", "'乙'"),
        ("，", ";"),
        ("）", "）。。"),
    ],
)
def test_heading_literal_cannot_mask_mutations(old, new):
    assert DRIFT in heading_codes(NESTED, NESTED.replace(old, new))


@pytest.mark.parametrize("owner", ["fn_x", "标题甲 fn_x"])
@pytest.mark.parametrize(
    "summary", ["fn_x(fn_y(col_a))", "fn_x，fn_y(col_a)", "fn_x (fn_y(col_a))"]
)
def test_executable_fact_literal_is_not_a_prose_heading(owner, summary):
    assert DRIFT in heading_codes(f"{owner}(fn_y(col_a))", summary.replace("fn_x", owner))


@pytest.mark.parametrize("prefix", [True, False])
@pytest.mark.parametrize(
    "body", [BODY + "。", "第一节 A（条目甲）", "标题甲（内容甲，标记③）（附录甲）"]
)
def test_complete_prose_heading_retains_ownership(body, prefix):
    assert not heading_codes(body, body, prefix=prefix)


@pytest.mark.parametrize("delimiter", ["→", "%", "。", "·", "!"])
def test_heading_cannot_flatten_outer_call_after_punctuation(delimiter):
    owner = f"标题{delimiter}fn_x"
    assert DRIFT in heading_codes(f"{owner}(fn_y(col_a))", f"{owner}，fn_y(col_a)")


@pytest.mark.parametrize(
    "body",
    [
        "fn_x()",
        "计算公式 SUM(ROUND(col_a))",
        "计算公式 SUM（ROUND(col_a)）",
        "db_a.fn（ROUND(col_a)）",
    ],
)
def test_executable_fact_heading_rejects_exact_copy(body):
    assert DRIFT in heading_codes(body, body)


def test_heading_literal_cannot_borrow_identical_heading_on_another_line():
    source = span("s", f"## {BODY}\n## {BODY}")
    assert DRIFT in _codes((source, [_claim(BODY, 1)], [_item(2, "FACT", BODY)]))
