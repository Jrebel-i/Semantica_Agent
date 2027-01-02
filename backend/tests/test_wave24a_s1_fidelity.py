"""Wave 24-A synthetic V3 evidence and assertion replays."""

import pytest
from test_wave22a_s1_fidelity import DRIFT, INVERSION, receipt, replay

ALIAS = "| 指标甲 | 说明甲，对应 `db_a.tbl_a.col_a` |"
HEADER = ["| 键 | 值 |", "|---|---|"]
ROLES = ["| 名称 | 指标甲 |", "| 表名 | db_a.tbl_a |", "| 字段 | col_a |"]
TABLE = [*HEADER, *ROLES, "| 备注 | 甲 |"]


def mapping(rows, lines=None, **changes):
    fields = {"proposed_table_ref": "db_a.tbl_a", **changes}
    return receipt(rows, lines or (1, len(rows)), framed=False, **fields)


def assert_blocked(*args, **kwargs):
    candidate, blocked = mapping(*args, **kwargs)
    assert blocked and blocked[0]["code"] == "FABRICATED_MAPPING_BLOCKED"
    assert candidate["physical_mapping_blocked"]
    assert "proposed_column" not in candidate and "proposed_table_ref" not in candidate


def test_alias_cites_only_its_own_row():
    rows = [*HEADER, ALIAS, "| 指标乙 | db_b.tbl_b.col_b |"]
    assert not mapping(rows, (3, 3))[1]
    assert_blocked(rows, (3, 3), proposed_column="col_b")
    assert_blocked(rows, (3, 3), proposed_table_ref="db_b.tbl_b")
    assert_blocked(rows, (3, 4))
    assert_blocked(["```", ALIAS, "```"], (2, 2))
    assert_blocked([ALIAS, *ROLES], (1, 1))
    assert_blocked([ALIAS.replace("col_a`", "col_a`、`db_b.tbl_b.col_b`")])
    assert_blocked([ALIAS.replace("col_a`", "col_a`、col_b")])


@pytest.mark.parametrize("token", ["XX", "AB", "ABCDEF"])
def test_alias_allows_unquoted_acronym(token):
    row = ALIAS.replace("说明甲", f"说明甲中的 {token} 项")
    assert not mapping([row])[1]


@pytest.mark.parametrize(
    "token", ["`XX`", "`XX", "XX`", "XX.", ".XX", "XX_", "XX2", "Xx", "xx", "XX.AB"]
)
def test_alias_requires_standalone_acronym(token):
    assert_blocked([ALIAS.replace("说明甲", f"说明甲 {token}")])


@pytest.mark.parametrize(
    "term,subject,value",
    [
        ("指标甲", "指标乙", "db_a.tbl_a.col_a"),
        ("col_b", "col_b", "db_a.tbl_a.col_a"),
        ("col_a", "col_a", "db_a.tbl_a"),
        ("db_a.tbl_a", "db_a.tbl_a", "col_a"),
    ],
)
def test_alias_binds_subject_and_requires_both_identifiers_in_value(term, subject, value):
    assert_blocked([f"| {subject} | {value} |"], term=term)


OPERATORS = ("+", "-", "*", "/", "^", "−", "加", "减", "乘", "除", "大于", "小于", "等于", "不等于")


@pytest.mark.parametrize("op", [*OPERATORS, "或", "=", "二选一"])
def test_alias_rejects_competing_expression(op):
    assert_blocked([ALIAS.replace("col_a`", f"col_a` {op} 2")])


@pytest.mark.parametrize("start", [1, 3])
def test_complete_declaration_with_explanatory_tail(start):
    rows = [
        *TABLE,
        "",
        "- 按规则甲及规则乙计算术语甲，也可能涉及固定值。",
        "* 说明乙 `db_a.tbl_a`。",
        "- 直接汇总 `col_a`，保留已加工的负数和其他调整方向。",
        "- 术语甲已按方向纳入项乙，组合时相加，不再次减去该负数。",
        "+ 说明丙 XX col_a。",
    ]
    candidate, blocked = mapping(rows, (start, len(rows)))
    assert not blocked
    assert candidate["proposed_column"] == "col_a"
    assert candidate["end_line"] == len(rows)
    assert_blocked(rows, (4, len(rows)))


@pytest.mark.parametrize(
    "tail",
    [
        "| 说明 | 甲 |",
        "```",
        "~~~",
        "- `col_b`",
        "- db_a.tbl_b",
        "- db_b.tbl_a.col_a",
        "- col_a 或甲",
        "- 甲乙二选一",
        "- WHERE 甲",
        "- col_a IN (1)",
        "- SUM(col_a)",
        "- col_a 减去 col_b",
        "- col_a 减去 2",
        "- 甲乘以乙",
        "- 甲除以乙",
        "- 甲加上乙",
        "- `XX`",
        "- + 2",
        *[f"- col_a {op} 2" for op in (*OPERATORS, "<", ">", "=", "!=")],
    ],
)
def test_tail_cannot_change_declaration(tail):
    assert_blocked([*TABLE, "", "- 说明甲", tail])


@pytest.mark.parametrize("extra", [*ROLES, "| 备注 | col_a + 1 |", "| 备注 | col_a = 1 |"])
def test_prose_cannot_rescue_unsafe_sibling(extra):
    assert_blocked([*TABLE, extra, "", "- 说明甲"])


def test_sibling_allows_metadata_but_rejects_competing_paths():
    rows = [*TABLE, "| 备注 | col_k、`db_a.tbl_a.col_a` |"]
    assert not mapping(rows)[1]
    assert_blocked([*rows, "| 备注 | 对应 db_b.tbl_b.col_b |"], (3, 5))


@pytest.mark.parametrize("op", OPERATORS)
def test_sibling_cannot_add_expression(op):
    assert_blocked([*TABLE, f"| 备注 | col_a {op} 2 |"])


PRED = "col_t <= f('X')"
NOTE = "说明甲(值仅示例)"
FILTER = "| 条件 | 说明 |\n|---|---|\n"
ROW = f"| {PRED} | {NOTE} |"


@pytest.mark.parametrize("separator", ["：", ": "])
@pytest.mark.parametrize("note", [NOTE, "说明甲（值仅示例）", "说明甲(≥90%固定)"])
def test_note_before_repeated_predicate(separator, note):
    source = FILTER + ROW.replace(NOTE, note)
    assert not replay(source, note + separator + PRED, "FILTER", conditions=[PRED, note])


@pytest.mark.parametrize("note", [NOTE, "说明甲（值仅示例）"])
def test_verbatim_row_can_repeat_inner_qualifier(note):
    row = ROW.replace(NOTE, note)
    assert not replay(FILTER + row, row, "FILTER", conditions=[PRED, "值仅示例"])


def test_verbatim_row_can_repeat_only_exact_numeric_qualifier():
    row = ROW.replace(NOTE, "说明甲(≥90%固定)")
    assert not replay(FILTER + row, row, "FILTER", conditions=[PRED, "≥90%固定"])
    assert DRIFT in replay(FILTER + row, row, "FILTER", conditions=[PRED, "≥91%固定"])


@pytest.mark.parametrize("newline", ["\n", "\r", "\r\n"])
def test_repeated_predicate_cannot_end_line_comment(newline):
    pred = "col_a = 1 -- AND col_b = 2"
    row = ROW.replace(PRED, pred)
    changed = pred.replace("--", "--" + newline)
    assert DRIFT in replay(FILTER + row, row, "FILTER", conditions=[changed, NOTE])


@pytest.mark.parametrize("delimiter", ["--", "/*", "*/"])
def test_repetition_preserves_comment_tokens(delimiter):
    pred = f"col_a = col_b {' '.join(delimiter)} col_c"
    row = ROW.replace(PRED, pred)
    changed = pred.replace(" ".join(delimiter), delimiter)
    assert DRIFT in replay(FILTER + row, row, "FILTER", conditions=[changed, "值仅示例"])
    assert DRIFT in replay(FILTER + row, f"{NOTE}：{changed}", "FILTER", conditions=[pred, NOTE])


@pytest.mark.parametrize(
    "change", [("<=", "<"), ("X", "Y"), ("col_t", "col_b"), ("值仅示例", "必须")]
)
def test_repetition_cannot_change_either_copy(change):
    source = FILTER + ROW
    summary = f"{NOTE}：{PRED}"
    assert DRIFT in replay(source, summary.replace(*change), "FILTER", conditions=[PRED, NOTE])
    for text, note in [(summary, NOTE), (ROW, "值仅示例")]:
        changed = [field.replace(*change) for field in (PRED, note)]
        assert DRIFT in replay(source, text, "FILTER", conditions=changed)


def test_qualifier_needs_the_complete_owning_note():
    source = FILTER + ROW.replace(NOTE, "说明乙(必须)") + "\n" + ROW
    assert DRIFT in replay(source, ROW, "FILTER", conditions=[PRED, "必须"])
    assert DRIFT in replay(
        source, ROW.replace(NOTE, "说明甲"), "FILTER", conditions=[PRED, "值仅示例"]
    )
    note = "说明甲(≥90%固定)"
    assert DRIFT in replay(
        FILTER + ROW.replace(NOTE, note),
        f"{note}：{PRED}".replace("90", "91"),
        "FILTER",
        conditions=[PRED, note],
    )


@pytest.mark.parametrize("note", ["f(值仅示例)", "说明甲(乙(值仅示例))", "说明甲（值仅示例)"])
def test_inner_repetition_requires_unambiguous_prose(note):
    row = ROW.replace(NOTE, note)
    assert DRIFT in replay(FILTER + row, row, "FILTER", conditions=[PRED, "值仅示例"])


EXCLUSION = "| 不包含 | 项甲、项乙、项丙 |"


@pytest.mark.parametrize("sep", ["", ":", "："])
def test_complete_exclusion(sep):
    assert not replay(EXCLUSION, f"不包含{sep}项甲、项乙、项丙。", "NEGATION")


@pytest.mark.parametrize(
    "summary",
    [
        "不包含项甲、项乙",
        "不包含：项甲、项乙",
        "包含项甲、项乙、项丙",
        "乙不包含项甲、项乙、项丙",
        "不包含项甲、项乙、项丙，但包含项乙",
        "不包含：项甲、项乙、项丙。包含项甲。",
        "不包含",
    ],
)
def test_exclusion_keeps_every_member_and_polarity(summary):
    assert INVERSION in replay(EXCLUSION, summary, "NEGATION")


def test_verbatim_exclusion_cannot_promote_a_member_to_condition():
    assert not replay(EXCLUSION, EXCLUSION, "NEGATION")
    source = "## 标题甲\n" + EXCLUSION
    assert not replay(source, EXCLUSION, "NEGATION", conditions=["标题甲"])
    assert INVERSION in replay(source, EXCLUSION, "NEGATION", conditions=["标题"])
    assert INVERSION in replay(EXCLUSION, EXCLUSION, "NEGATION", conditions=["项甲"])


@pytest.mark.parametrize("key", ["仅甲时", "在甲场景下", "前提甲", "甲期间", "符合甲"])
def test_description_cannot_detach_a_scope(key):
    row = f"| {key} | col_a，表示甲，不是乙 |"
    assert INVERSION in replay(row, "col_a 表示甲，并非乙。", "NEGATION")


@pytest.mark.parametrize(
    "row,fragment",
    [
        ("| 字段甲 | col_a，表示甲，不是乙 |", "不是乙"),
        ("| 在甲场景下 | col_a，表示甲，不是乙 |", "不是乙"),
        ("| 前提甲 | col_a，表示甲，不是乙 |", "不是乙"),
        ("| 甲期间 | col_a，表示甲，不是乙 |", "不是乙"),
        ("| 属性甲 | 以 col_k 为属性；不在本场景声明项甲 |", "不在本场景声明项甲"),
    ],
)
def test_negative_fragment_cannot_drop_subject(row, fragment):
    assert INVERSION in replay(row, fragment, "NEGATION")


def test_round2_guards_linebreaks_quoted_paths_and_measure_arithmetic():
    pred = "col_a = 1 -- AND col_b = 2"
    broken = "col_a = 1 --\n AND col_b = 2"
    row = ROW.replace(PRED, pred)
    assert DRIFT in replay(FILTER + row, f"{broken}，{NOTE}", "FILTER", conditions=[pred, NOTE])
    assert_blocked([*TABLE, "| 备注 | 对应 `db_b`.`tbl_b`.`col_b` |", "", "- 说明甲"])
    for expr in ("甲值乘乙数", "甲额减乙额", "甲量除乙数", "甲值加乙额"):
        assert_blocked([*TABLE, f"| 备注 | {expr} |", "", "- 说明甲"])
        assert_blocked([*TABLE, "", f"- {expr}"])
    candidate, blocked = mapping([*TABLE, "", "- 直接汇总 col_a 加工后的结果。"])
    assert not blocked
    assert candidate["proposed_column"] == "col_a"


@pytest.mark.parametrize(
    "row,summary,changed",
    [
        ("| 字段甲 | col_a，表示甲，并非乙 |", "col_a 表示甲，不是乙。", "col_a 表示乙，不是甲。"),
        ("| 字段甲 | col_a，表示甲，不是乙 |", "col_a 表示甲，并非乙。", "col_b 表示甲，并非乙。"),
        (
            "| 属性甲 | 以 col_k 为属性；不在本场景声明项甲 |",
            "属性为 col_k，不据此声明项甲。",
            "属性为 col_b，不据此声明项甲。",
        ),
    ],
)
def test_description_requires_same_subject_and_conclusion(row, summary, changed):
    assert not replay(row, summary, "NEGATION")
    assert INVERSION in replay(row, changed, "NEGATION")
    assert INVERSION in replay(row, summary + "乙例外。", "NEGATION")
