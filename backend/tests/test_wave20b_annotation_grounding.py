"""Raw, ordered prose annotations in both structured comparison directions."""

import pytest
from test_wave18b_prose_grounding import _stage1, _stage2

from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.grounding import plain_structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def _stage2_subset(source, candidate):
    """Exercise Stage 2 binding with value_or_operator=None (allow_subset=True)."""
    item = ObligationItem(
        id="o1",
        source_span=source,
        kind="FACT",
        value_or_operator=None,
        polarity="REQUIRED",
        applies_to="甲项",
    )
    claim = SemanticClaimView("definition", candidate)
    evidence = ResolvedEvidence("s1", "", 1, 1, None, None, source)
    return {d.code for d in validate_semantic_binding(item, [claim], evidence)}


@pytest.fixture(params=[False, True], ids=["normal", "reverse-subset"])
def check(request):
    def compare(source, candidate):
        return {
            defect.code
            for defect in plain_structured_defects(source, candidate, allow_subset=request.param)
        }

    return compare


_PRESENTATION = [
    ("甲项（乙项，丙项）", "甲项：乙项，丙项。"),
    ("甲项（乙项 = 丙项，丁项）", "甲项：乙项 = 丙项，丁项。"),
    ("甲项（乙项，丙项）", "甲项:乙项；丙项."),
    ("甲项（乙项）", "甲项（ 乙项）"),
    ("甲项（乙/丙）", "甲项(乙 / 丙\t)"),
    ("甲项（AA/BB）", "甲项( AA / BB )"),
    ("甲项（乙 `f(1)`）", "甲项（乙 f(1)）"),
    ("甲项（如 `A`、`B`）", "甲项（如 A、B）"),
    ("甲项（乙 `f(1, g('A'))`）", "甲项：乙 f(1, g('A'))。"),
    ("甲项（乙项，丙项），丁项（戊项）", "甲项：乙项，丙项，丁项（戊项）"),
    ("甲项（乙项），丁项（戊项）", "甲项（乙项），丁项：戊项。"),
    ("甲项（乙项）；丁项（戊项）", "甲项：乙项；丁项：戊项。"),
    ("甲项（乙项，丙项），丁项（戊项）", "甲项(乙项； 丙项)，丁项( 戊项 )"),
    ("甲项（乙项）与丁项（戊项）", "甲项：乙项与丁项（戊项）"),
    ("甲项（乙项）与丁项（戊项）", "甲项（乙项）与丁项：戊项"),
    ("甲项（乙项），丁项（戊项）", "甲项（乙项）；丁项：戊项。"),
    ("甲项（乙项 = 丙项，丁项）", "甲项：乙项=丙项，丁项。"),
]


@pytest.mark.parametrize("source,candidate", _PRESENTATION)
def test_complete_rendering(check, source, candidate):
    assert not check(source, candidate)


@pytest.mark.parametrize("stage", [_stage1, _stage2, _stage2_subset])
@pytest.mark.parametrize("source,candidate", _PRESENTATION)
def test_claim_grounding(stage, source, candidate):
    assert not stage(source, candidate)


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("甲项（乙项，丙项）", "乙项，丙项。"),
        ("甲项（乙项，丙项）", "甲项：丙项，乙项。"),
        ("甲项（乙项，丙项）", "甲项：乙项。"),
        ("甲项（乙项，丙项）", "甲项：乙项，丙项。。"),
        ("甲项（乙项，丙项）", "甲项：乙项，丙项。g(x)"),
        ("甲项（乙项，丙项）", "甲项（乙项，丙项）；g(x)"),
        ("甲项（乙项）", "甲项（乙项）。。"),
        ("甲项（乙/丙）", "非 甲项（乙/丙）"),
        ("甲项（乙/丙），丁项（戊项）", "丁项（戊项），甲项（乙/丙）"),
        ("甲项（甲 = 乙，丙项）", "甲项：甲 != 乙，丙项。"),
        ("甲项（如 `A`、`B`）", "甲项（如 A、B）；q.g(x)"),
        ("甲项（乙项），丁项（戊项）", "甲项：戊项，丁项：乙项。"),
        ("甲项（乙项），丁项（戊项）", "甲项：乙项，非丁项（戊项）"),
        ("甲项（乙项），丁项（戊项）", "甲项（乙项），非丁项（戊项）"),
        ("仅甲项（乙项），丁项（戊项）", "甲项：乙项，丁项（戊项）"),
        ("甲项（乙项），丁项（戊项）", "甲项：乙项，丁项（戊项），g(x)"),
        ("甲项（从 A 到 B）", "甲项：从 B 到 A。"),
        ("甲项（乙 `f(1)`）", "甲项（乙 F(1)）"),
        ("甲项（乙 `f(1)`）", "甲项（乙 f(2)）"),
        ("甲项（乙 `f(1)`）", "甲项（乙）"),
        ("甲项（乙 `f(1,2)`）", "甲项（乙 f(1)）"),
        ("甲项（乙 `f(1)`）", "甲项（乙 f(1) g(x)）"),
        ("甲项（乙 `f(1)`）", "甲项（乙 f(1) f(1)）"),
        ("甲项（乙 `f(1)`）", "甲项（乙 `f(1)`）g(1)"),
        ("甲项（乙 `f(1)`）", "非甲项（乙 `f(1)`）"),
        ("甲项（乙 `f(1)`）", "甲项（乙 `f(1)`）；非乙项"),
        ("甲项（乙+丙）", "甲项：乙+丙。"),
        ("甲项（乙 `A`）", "甲项（乙 a）"),
        ("甲项（乙 `A`）", "甲项（乙 A）；g(x)"),
        ("甲项（乙项 = 'x，y'，丙项）", "甲项：乙项 = 'x,y'，丙项"),
        ("甲项（乙 `f('x = y')`）", "甲项（乙 f('x=y')）"),
        ("甲项（乙 `f(x)`）", "甲项（乙 NOT f(x)）"),
        ("甲项（乙 `f(x²)`）", "甲项（乙 f(x2)）"),
        ("甲项（如 `A`、`B`）", "甲项（如 A、b）"),
        ("甲项（x²）", "甲项：x2。"),
        ("甲项（Ａ）", "甲项( A )"),
        ("甲项（A→B）", "甲项：B→A。"),
        ("甲项（A->B）", "甲项：B->A。"),
        ("甲项（A->B）", "甲项：A- >B。"),
        ("甲项（乙 `q`.`x`）", "甲项（乙 q.x）"),
        ("甲项（乙 `f`(x)）", "甲项（乙 f(x)）"),
        ("甲项（乙 `x`y）", "甲项（乙 xy）"),
        ("甲项（乙 `x,y`）", "甲项（乙 x,y）"),
        ("甲项（乙 `q`．`x`）", "甲项（乙 q．x）"),
        ("甲项（乙 `A` + B）", "甲项：乙 A + B。"),
        ("甲项（`A` - B）", "甲项：A - B。"),
        ("甲项（乙项）丙项(x)", "甲项：乙项丙项(x)"),
        ("甲项（乙项）与求和(x + y)", "甲项：乙项与求和(x + y)"),
        ("甲项（A- >B）", "甲项（A->B）"),
        ("甲项（A- >B，丙项）", "甲项：A->B，丙项。"),
        ("甲项（A! =B）", "甲项（A!=B）"),
        ("甲项（乙项，丙项）。", "甲项：乙项，丙项。。"),
        ("ＳＥＬＥＣＴ 甲项(乙项,丙项)", "ＳＥＬＥＣＴ 甲项：乙项，丙项"),
        ("ＮＯＴ 甲项(乙项,丙项)", "ＮＯＴ 甲项：乙项，丙项"),
        ("甲项(乙项,丙项)[0]", "甲项：乙项，丙项[0]"),
        ("q.甲项（乙 `f(1)`）", "q.甲项：乙"),
        ("甲项（乙 `f(1,2)`）", "甲项（乙 f(1;2)）"),
        ("甲项（乙 `f(1,2)`）", "甲项（乙 f(2,1)）"),
        ("甲项（-20.0%）", "甲项：-20%。"),
        ("甲项（-20.0%）", "甲项：20.0%。"),
        ("甲项（-20.0%）", "甲项：-20.0。"),
        ("甲项（乙项 = 'x = y'，丙项）", "甲项：乙项 = 'x=y'，丙项。"),
    ],
)
def test_drift(check, source, candidate):
    assert "FORMULA_OR_UNIT_DRIFT" in check(source, candidate)


@pytest.mark.parametrize("context", ["SELECT {}", "x + {}", "{} / x", "q.{}", "g({})", "NOT {}"])
def test_executable_context(check, context):
    assert check(context.format("甲项(乙项,丙项)"), context.format("甲项：乙项，丙项。"))


def test_call_polarity(check):
    assert "NEGATION_INVERSION" in check("f(x)", "NOT f(x)")


def test_sql_nested_whitespace_and_subset_rejections():
    assert not _stage2_subset("SELECT 求和(ABS(甲))", "SELECT 求和(ABS( 甲 ))")
    for source, candidate in (
        ("甲项（`A` - B）", "甲项：A - B。"),
        ("甲项（乙项）与求和(x + y)", "甲项：乙项与求和(x + y)"),
        ("甲项（A- >B，丙项）", "甲项：A->B，丙项。"),
    ):
        assert "FORMULA_OR_UNIT_DRIFT" in _stage2_subset(source, candidate)
