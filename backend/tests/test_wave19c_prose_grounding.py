"""Raw parenthetical ownership across both grounding stages."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _required
from test_wave18b_prose_grounding import _stage1, _stage2

from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.grounding import structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence

DRIFT = "FORMULA_OR_UNIT_DRIFT"
PREDICATE = "col_a <= STR_TO_TIME('x', '%Y')"
NOTE = "甲项说明(≥80%常驻)"
ROW = f"| {PREDICATE} | {NOTE} |"
MIXED = "甲项说明（按 col_a 排列）"


@pytest.fixture(params=[_stage1, _stage2])
def check(request):
    return request.param


def _structured_codes(source, candidate):
    return {d.code for d in structured_defects(source, candidate)}


def _binding_codes(source, claim):
    evidence = ResolvedEvidence("s1", "s", 1, 1, 0, len(source), source)
    obligation = ObligationItem(
        id="o1", kind="FACT", polarity="NEUTRAL", source_span=source, value_or_operator=source
    )
    return {d.code for d in validate_semantic_binding(obligation, [claim], evidence)}


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("本项为甲项（item）", "该项为甲项（item）"),
        ("本项为甲项（item）说明", "该项为甲项（item）说明"),
        ("甲侧乙项总数（丙项）", "甲侧的乙项总数（丙项）"),
        ("乙项为甲项（DATE）", "乙项为 DATE 类型的甲项"),
        ("为甲项（DATE）", "为 DATE 类型的甲项"),
        ("是甲项（DATE）", "是 DATE 类型的甲项"),
        ("日期类型的字段（DATE）", "日期类型的字段（DATE）"),
        ("甲项说明（按乙项排列）", "甲项说明，按乙项排列"),
        (MIXED, "甲项说明，按 col_a 排列"),
        ("此项为甲项（AAA/BBB）", "甲项（AAA/BBB）"),
        ("典型路径为甲地（AAA/BBB）", "甲地（AAA/BBB）"),
        (NOTE, "甲项说明，≥80%常驻"),
        (NOTE, "甲项说明：≥80%常驻"),
        ("本项为甲项（item）；SUM(col_a)", "该项为甲项（item）；SUM(col_a)"),
        ("乙项为甲项（DATE）；fn_a(col_a)", "乙项为 DATE 类型的甲项；fn_a(col_a)"),
    ],
)
def test_owned_rewording(check, source, candidate):
    assert not check(source, candidate)
    assert not structured_defects(source, candidate)
    assert not structured_defects(source, candidate, allow_subset=True)


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("本项为甲项（item）", "该项为甲项（other）"),
        ("本项为甲项（item）", "该项为甲项"),
        ("本项为甲项（item）说明", "该项为甲项（item）"),
        ("乙项为甲项（DATE）", "乙项为甲项"),
        (NOTE, "甲项说明"),
        ("本项为甲项（tag）", "该项为甲项（Tag）"),
        ("本项为甲项（tag）", "该项为乙项（tag）"),
        ("甲项（tag）", "乙项（tag）"),
        ("甲项（tag）", "甲项，Tag"),
        ("甲项（tag）", "非甲项，tag"),
        ("甲项（tag）", "非甲项 Tag"),
        ("甲项（tag）", "乙项，tag"),
        ("甲项（tag）", "乙项 tag"),
        ("甲项（tag）；fn_a(tag)", "甲项 Tag；fn_a(tag)"),
        ("甲项（tag）；乙项（tag）", "甲项 Tag；乙项（tag）"),
        ("样本甲项（tag）", "甲项 样本（tag）"),
        ("甲项为乙项（AAA/BBB）", "乙项（AAA/CCC）"),
        ("甲项为乙项（AAA/BBB）", "甲项为乙项（aaa/BBB）"),
        ("乙项为甲项（DATE）", "乙项为 date 类型的甲项"),
        ("乙项为甲项（DATE）", "乙项为 DATE 类型的丙项"),
        ("乙项为甲项（DATE）", "乙项为 DATE 类型的甲项 + col_a"),
        ("甲项说明（按乙项排列）", "甲项说明，按丙项排列"),
        ("甲项说明（按乙项排列）", "甲项说明，不按乙项排列"),
        ("甲项说明（按乙项排列）", "乙项说明，按乙项排列"),
        (MIXED, "甲项说明，按 col_b 排列"),
        (NOTE, "甲项说明，>80%常驻"),
        (NOTE, "甲项说明，≥70%常驻"),
        (NOTE, "甲项说明，≥80%非常驻"),
        (NOTE, "甲项说明 ≥80%非常驻"),
        (NOTE, "甲项说明，常驻"),
        (NOTE, "甲项说明，≥80%常驻；col_a > 2"),
        ("本项为甲项（x²）", "该项为甲项（x2）"),
        ("本项为甲项（xⁿ）", "该项为甲项（xn）"),
        ("本项为甲项（ｔａｇ）", "该项为甲项（tag）"),
        ("本项为甲项（a→b）", "该项为甲项（b→a）"),
    ],
)
def test_mutation(check, source, candidate):
    assert DRIFT in check(source, candidate)
    assert DRIFT in _structured_codes(source, candidate)


@pytest.mark.parametrize("separator", ["，", "：", " "])
@pytest.mark.parametrize(
    "before,after", [("x²", "x2"), ("xⁿ", "xn"), ("ｔａｇ", "tag"), ("a→b", "b→a")]
)
def test_raw_unpacked_tokens(check, separator, before, after):
    assert DRIFT in check(f"甲项（{before}）", f"甲项{separator}{after}")


@pytest.mark.parametrize("marker", ["非", "不", "排除", "仅"])
def test_prefix_polarity(check, marker):
    assert DRIFT in check(marker + "本项为甲项（tag）", "甲项（tag）")
    assert DRIFT in check("本项为甲项（tag）", marker + "甲项（tag）")


@pytest.mark.parametrize(
    "intro", ["甲项为", "除甲项外均为", "只允许甲项为", "甲项转为", "典型限定为"]
)
@pytest.mark.parametrize("inner", ["tag", "AAA/BBB"])
def test_subject_cannot_be_dropped(check, intro, inner):
    head = f"乙项（{inner}）"
    assert DRIFT in check(intro + head, head)


@pytest.mark.parametrize(
    "context",
    [
        "col_a + {}",
        "a.{}",
        "{} AND col_a",
        "{} LIKE col_a",
        "{} / col_a",
        "col_a +\n{}",
        "{}\n/ col_a",
        "SELECT\n{}\nFROM t",
        "SELECT DISTINCT\n{}\nAS val",
        "WHERE\n{}",
        "JOIN\n{}",
        "HAVING\n{}",
        "ORDER BY\n{}",
        "GROUP BY\n{}",
        "{}\n::int",
        "{}\n≈ col_a",
        "col_a ≈\n{}",
        "CASE WHEN x THEN\n{}\nELSE y END",
        "CAST(\n{}\nAS int)",
        "fn_a({})",
        "SUM({})",
        "COUNT({})",
        "COALESCE({}, 1)",
        "a.fn({})",
        "STR_TO_TIME({})",
    ],
)
def test_operands(check, context):
    assert DRIFT in check(context.format("本项为甲项(tag)"), context.format("该项为甲项(tag)"))
    assert DRIFT in check(context.format("甲项（DATE）"), context.format("DATE 类型的甲项"))


@pytest.mark.parametrize("field", ["formula", "filters", "conditions", "exceptions", "assertion"])
@pytest.mark.parametrize(
    "call", ["SUM(x)", "COUNT(x)", "COALESCE(x,y)", "STR_TO_TIME('x','%Y')", "fn_a(x)", "a.fn(x)"]
)
def test_stage2_unaccounted_calls(field, call):
    fields = {"assertion": "该项为甲项（tag）"}
    if field == "assertion":
        fields[field] += "\n" + call
    else:
        fields[field] = call if field == "formula" else (call,)
    assert DRIFT in _binding_codes("本项为甲项（tag）", SemanticClaimView("definition", **fields))


@pytest.mark.parametrize(
    "before,after",
    [
        ("col_a / col_b", "col_b / col_a"),
        ("SUM(col_a)", "COUNT(col_a)"),
        ("fn_a('x')", "fn_a('X')"),
        ("col_a > 5", "col_a >= 5"),
        ("5", "6"),
    ],
)
def test_other_clause(check, before, after):
    assert DRIFT in check(f"本项为甲项（tag）；{before}", f"该项为甲项（tag）；{after}")
    assert DRIFT in check(f"{NOTE}；{before}", f"甲项说明，≥80%常驻；{after}")


@pytest.mark.parametrize(
    "source,left,right",
    [
        ("乙项为甲项（DATE）", "乙项为 DATE", "类型的甲项"),
        ("本项为甲项（item）；仅乙项", "该项为甲项（item）", "仅乙项"),
        (NOTE, "甲项说明", "≥80%常驻"),
        (MIXED, "甲项说明", "按 col_a 排列"),
    ],
)
def test_split_claims(check, source, left, right):
    assert DRIFT in check(source, left, right)


def _row_stage1(predicate, note):
    claim = _claim(predicate, 1, kind="filter", conditions=[note])
    return _codes((span("p1_s1", ROW, 1), [claim], [_required(1, "FILTER", PREDICATE)]))


def _row_stage2(predicate, note):
    return _binding_codes(ROW, SemanticClaimView("filter", predicate, conditions=(note,)))


@pytest.mark.parametrize("bind", [_row_stage1, _row_stage2])
def test_qualification_belongs_to_unchanged_predicate(bind):
    assert not bind(PREDICATE, NOTE)
    assert not bind(PREDICATE, "甲项说明，≥80%常驻")
    assert not bind(PREDICATE, "甲项说明：≥80%常驻")
    for note in [
        "甲项说明，>80%常驻",
        "甲项说明，≥70%常驻",
        "甲项说明，≥80%非常驻",
        "甲项说明，常驻",
    ]:
        assert DRIFT in bind(PREDICATE, note), note
    assert DRIFT in bind(PREDICATE.replace("'x'", "'X'"), "甲项说明，≥80%常驻")


@pytest.mark.parametrize("note", [NOTE, "甲项说明，≥80%常驻"])
def test_field_and_two_conditions_keep_qualification(note):
    assert not structured_defects(ROW, f"col_a\n{PREDICATE}\n{note}")
    assert DRIFT in _structured_codes(ROW, f"col_a\n{PREDICATE}\n{note.replace('常驻', '非常驻')}")
    assert DRIFT in _structured_codes(ROW, f"col_a\n{PREDICATE}")


def test_raw_row_keeps_sql_literal_case():
    candidate = f"{PREDICATE}\n甲项说明，≥80%常驻"
    assert not structured_defects(ROW, candidate)
    assert DRIFT in _structured_codes(ROW, candidate.replace("'x'", "'X'"))


def test_sql_clause_default_qualifier_spacing_and_unchanged_percent_note(check):
    sql_src = "甲区（AA）；SELECT SUM(col_a) FROM tbl_a WHERE col_b = 'V1'"
    assert DRIFT in check(sql_src, "甲区（AA）；SELECT SUM(col_a) FROM tbl_a")
    assert DRIFT in check(sql_src, sql_src.replace("'V1'", "'V2'"))
    assert DRIFT in check("默认甲项为乙地（AAA/BBB）", "乙地（AAA/BBB）")
    assert not check(NOTE, NOTE)
    row_eq = "| col_a = 'V1' | 甲项说明(≥80%常驻) |"
    claim_s1 = _claim("col_a", 1, kind="filter", conditions=["col_a='V1'", NOTE])
    assert not _codes((span("p1_s1", row_eq, 1), [claim_s1], [_required(1, "FILTER", "=")]))
    assert not _binding_codes(
        row_eq, SemanticClaimView("filter", "col_a", conditions=("col_a='V1'", NOTE))
    )
