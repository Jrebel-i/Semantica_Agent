"""Claim-local parenthetical evidence in both audit stages."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item

from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.grounding import structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def _stage1(source, *assertions):
    end = source.count("\n") + 1
    claims = [_claim(text, 1, end) for text in assertions]
    item = _item(end, "FACT", source, *range(1, len(claims) + 1), start=1)
    return _codes((span("p1_s1", source, 1), claims, [item]))


def _stage2(source, *assertions):
    evidence = ResolvedEvidence("s1", "s", 1, 1, 0, len(source), source)
    obligation = ObligationItem(
        id="o1", kind="FACT", polarity="NEUTRAL", source_span=source, value_or_operator=source
    )
    claims = [SemanticClaimView("definition", text) for text in assertions]
    return {d.code for d in validate_semantic_binding(obligation, claims, evidence)}


@pytest.mark.parametrize("check", [_stage1, _stage2])
@pytest.mark.parametrize(
    "source,candidate",
    [
        ("样本甲项（tag）", "样本 甲项 (tag)"),
        ("样本甲项：（tag）", "样本 甲项 (tag)"),
        ("样本甲项（tag），仅乙项", "样本 甲项 (tag)，仅乙项"),
        ("甲项（tag）", "甲项 （tag）"),
        ("样本甲项（a→b）", "样本 甲项：(a→b)"),
        ("样本标签（甲项）", "样本 标签， （甲项）"),
        ("样本甲项（tag），乙项（b）", "样本 甲项 (tag)，乙项(b)"),
        ("样本甲项(tag)，仅乙项", "样本甲项(tag)，仅 乙项"),
        ("样本甲项(tag)；仅乙项", "样本甲项(tag)；仅 乙项"),
        ("样本甲项(tag)。仅乙项", "样本甲项(tag)。仅 乙项"),
        ("样本甲项(tag)", "样本甲项(tag)。"),
        ("样本甲项(tag)；SUM(col_a)", "样本甲项(tag)；SUM( col_a )"),
        ("样本甲项(x2)", "样本 甲项(x2)"),
        ("样本甲项（tag）；fn_a(col_a)", "样本 甲项 (tag)；fn_a(col_a)"),
        ("样本甲项(tag)；col_a / col_b", "样本 甲项（tag）；col_a / col_b"),
        ("样本甲项(tag)；fn_a(123)", "样本 甲项(tag)；fn_a(123)"),
    ],
)
def test_label_spacing(check, source, candidate):
    assert not check(source, candidate)
    assert not structured_defects(source, candidate, allow_subset=True)


@pytest.mark.parametrize("check", [_stage1, _stage2])
@pytest.mark.parametrize(
    "source,candidate",
    [
        ("样本甲项（tag）", "样本 甲项 (other)"),
        ("样本甲项（tag）", "样本 甲项：(Tag)"),
        ("样本甲项（a→b）", "样本 甲项 (b→a)"),
        ("样本甲项（tag）", "非样本 甲项 (tag)"),
        ("仅样本甲项（tag）", "样本 甲项 (tag)"),
        ("样本甲项（tag）", "甲项 样本 (tag)"),
        ("样本甲项：（tag）", "样本 甲项，(other)"),
        ("样本甲项：（tag）", "样本 甲项(other)"),
        ("样本甲项（tag）", "样本甲项 (Tag)"),
        ("样本甲项（tag）", "非 样本甲项 (tag)"),
        ("样本甲项（tag）", "样本 甲项 (tag)；fn_a(col_a)"),
        ("样本甲项(tag)；fn_a('a')", "样本 甲项(tag)；fn_a('A')"),
        ("样本甲项（tag）", "样本 甲项 (tag) + col_a"),
        ("样本甲项（tag）", "样本 甲项 (tag) AND col_a > 1"),
        ("fn_a(样本甲项(tag))", "fn_a(样本 甲项(tag))"),
        ("a.样本甲项(tag)", "a.样本 甲项(tag)"),
        ("col_a + 样本甲项(tag)", "col_a + 样本 甲项(tag)"),
        ("样本甲项(tag) / col_a", "样本 甲项(tag) / col_a"),
        ("样本甲项(tag)；SUM(col_a)", "样本 甲项(tag)；COUNT(col_a)"),
        ("样本甲项(tag)；fn_a('a')", "样本 甲项(tag)；fn_a('b')"),
        ("样本SUM(col_a)", "样本 SUM(col_a)"),
        ("样本甲项(tag)", "样本 甲项(tag)；col_a > 1"),
        ("样本甲项(tag)；SUM(col_a)", "样本 甲项(tag)；SUM(col_a)；col_a > 1"),
        ("样本甲项(tag)；col_a / col_b", "样本 甲项(tag)；col_b / col_a"),
        ("样本甲项(tag)；乙项(b)", "样本 甲项(tag)；非 乙项(b)"),
        ("样本甲项(tag)；乙项(b)", "样本 甲项(tag)；乙项(B)"),
        ("样本甲项(tag)；乙项(b)", "乙项(b)；样本 甲项(tag)"),
        ("样本甲项(tag)；乙项(b)", "乙项(b)；样本甲项(tag)"),
        ("样本甲项(tag)；乙项(b)", "样本甲项(tag)；乙项(B)"),
        ("样本甲项(tag)；col_a / col_b", "样本甲项(tag)；col_b / col_a"),
        ("样本甲项(tag)；仅乙项", "样本 甲项(tag)；仅乙项；仅乙项"),
        (
            "样本甲项(tag)；STR_TO_TIME('x')；STR_TO_TIME('X')",
            "样本 甲项(tag)；STR_TO_TIME('X')；STR_TO_TIME('X')",
        ),
        ("样本甲项：(tag)", "样本 甲项：(tag)，col_a > 1"),
        (
            "样本甲项(tag)；STR_TO_TIME(';')；STR_TO_TIME('；')",
            "样本 甲项(tag)；STR_TO_TIME('；')；STR_TO_TIME('；')",
        ),
        ("样本甲项(x²)", "样本 甲项(x2)"),
        ("样本甲项(xⁿ)", "样本 甲项(xn)"),
        ("样本甲项(ｔａｇ)", "样本 甲项(tag)"),
        ("样本甲项(tag)；乙项(ｂ)", "样本 甲项(tag)；乙项(b)"),
        ("样本甲项(tag)；col_a / col_b²", "样本 甲项(tag)；col_a / col_b2"),
    ],
)
def test_mutations_veto_coverage(check, source, candidate):
    assert "FORMULA_OR_UNIT_DRIFT" in check(source, candidate)


@pytest.mark.parametrize("check", [_stage1, _stage2])
@pytest.mark.parametrize(
    "context",
    [
        "col_a +\n{}",
        "a.\n{}",
        "{}\n/ col_a",
        "{}\n% col_a",
        "col_a LIKE\n{}",
        "{}\nNOT IN (1,2)",
        "{}\nDIV col_a",
    ],
)
def test_expression_context_across_lines(check, context):
    source = context.format("样本甲项(tag)")
    candidate = context.format("样本 甲项(tag)")
    assert "FORMULA_OR_UNIT_DRIFT" in check(source, candidate)
    assert structured_defects(source, candidate)
    assert structured_defects(source, candidate, allow_subset=True)


@pytest.mark.parametrize("check", [_stage1, _stage2])
def test_qualification_cannot_move_between_claims(check):
    assert "FORMULA_OR_UNIT_DRIFT" in check("样本甲项（tag）", "样本 甲项", "乙项(tag)")
    assert "FORMULA_OR_UNIT_DRIFT" in check("样本甲项(tag)；仅乙项", "样本 甲项(tag)", "仅乙项")
    assert "FORMULA_OR_UNIT_DRIFT" in check("样本甲项：(tag)\n仅乙项", "样本 甲项：(tag)", "仅乙项")
    assert "FORMULA_OR_UNIT_DRIFT" in check("样本甲项(tag)", "样本", "甲项(tag)")


def test_raw_inner_content_before_compatibility_folding():
    source = "样本甲项(x²)"
    assert structured_defects(source, "样本甲项(x2)")
    assert not structured_defects(source, "样本 甲项（x²）")


def test_ambiguous_claim_ownership_fails_closed():
    label = "样本 甲项(tag)"
    owners = [SemanticClaimView("definition", label) for _ in range(2)]
    assert structured_defects("样本甲项(tag)", label, claims=owners)


def test_strict_mode_and_subset_direction():
    source = "样本甲项(tag)"
    candidate = "样本 甲项(tag)"
    assert structured_defects(source, candidate, allow_prose_parenthetical=False)
    assert structured_defects(source, candidate + "；fn_a(col_a)", allow_subset=True)
    assert structured_defects(source, candidate.replace("tag", "other"), allow_subset=True)
