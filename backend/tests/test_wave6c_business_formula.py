"""Wave 6C classification and reducer dependency checks."""

import pytest
from test_semantic_reduce import claim

from semantica_agent.modules.distillation.business_formula import (
    FormulaAnalysis,
    FormulaClass,
    analyze_business_formula,
)
from semantica_agent.modules.distillation.semantic_reduce import _formula_references, _unresolved


def formula_rule(text, *, target="T", assertion=None):
    return claim(
        target=target,
        statement_type="formula",
        formula=text,
        assertion=text if assertion is None else assertion,
    )


@pytest.mark.parametrize(
    ("target", "text"),
    [
        ("Total Profit", "Total Profit\n= Order Profit\n+ Partner Margin\n+ API Fee"),
        ("总体指标", "总体指标\n= 分项一\n+ 分项二\n+ Alpha 分项\n+ Beta 费用"),
        ("T", "Ｔ\t＝ (Alpha Beta − Gamma Delta) × .25 / 2"),
    ],
)
def test_multiline_arithmetic_preserves_evidence(target, text):
    rule = formula_rule(text, target=target)
    assert not _unresolved(rule, {})
    assert _formula_references(rule) == ()
    assert rule.formula == text
    assert analyze_business_formula(rule) == FormulaAnalysis(FormulaClass.ARITHMETIC, ())


@pytest.mark.parametrize(
    "text",
    [
        "A、B、C、D 四类项目的汇总",
        "甲、乙、丙三组观测值",
        "Revenue minus direct fulfillment costs across active cohorts",
        "Net energy across monitored sites",
    ],
)
def test_grounded_prose_is_non_executable(text):
    rule = formula_rule(text, assertion="| T | " + text.replace(" ", " |\n") + " |")
    assert analyze_business_formula(rule) == FormulaAnalysis(FormulaClass.BUSINESS_COMPOSITION, ())
    assert _formula_references(rule) == ()
    assert not _unresolved(rule, {})


def test_prose_requires_grounding_and_formula_statement():
    text = "Alpha Beta Gamma"
    for rule in (
        formula_rule(text, assertion="Alpha Delta Gamma"),
        claim(formula=text, assertion=text, statement_type="definition"),
    ):
        assert analyze_business_formula(rule).kind == FormulaClass.INVALID
        assert _unresolved(rule, {})


@pytest.mark.parametrize(
    "text",
    [
        "A + * B",
        "A ++ B",
        "A + + B",
        "A * + B",
        "Alpha Beta ++ Gamma Delta",
        "Alpha Beta / / C",
        "T = A + * B",
        "A +",
        "* A",
        "1 2",
        "A 2 + B",
        "A + 2 B",
        "1 / 0",
        "A / (2 - 2)",
        "Alpha Beta / (2 - 2)",
        "Alpha Beta + 1e999",
        "A + (B",
        "A + B)",
        "A [B]",
        "A,,B",
        "A、",
        "A = B + C",
        "A >= B",
        "${x",
        "${}",
        "${ }",
        "${x}}",
        "${${x}}",
        "${x} B + C",
        "A ${x}",
        "a..b",
        ".a",
        "a.",
        "a . b",
        "db.tbl.col + 1",
        "a.b Alpha + C",
        "SELECT a FROM b",
        "CASE WHEN x > 0 THEN 1 END",
        "A WHERE B",
        "A ORDER BY B",
        "Alpha Beta + SELECT x",
        "Alpha Beta + FROM x",
        "A + B -- C",
        "a_zone/private/path",
        "/home/private/path",
        "doc_private",
        "sk-abcdefghijklmnop",
        "Alpha doc_private Beta",
        "file:///private/path",
        " + ".join(["Alpha Beta"] * 50),
        "(" * 40 + "Alpha Beta + B" + ")" * 40,
    ],
)
def test_invalid_even_when_grounded(text):
    rule = formula_rule(text)
    assert analyze_business_formula(rule) == FormulaAnalysis(FormulaClass.INVALID, ())
    assert _formula_references(rule) is None
    assert _unresolved(rule, {})


@pytest.mark.parametrize("text", [None, "  \t\n"])
def test_empty_formula_has_no_dependencies(text):
    rule = claim().model_copy(update={"formula": text})
    assert analyze_business_formula(rule) == FormulaAnalysis(FormulaClass.ARITHMETIC, ())
    assert not _unresolved(rule, {})


@pytest.mark.parametrize(
    ("text", "name"),
    [("${dep}", "dep"), ("Alpha Beta\n+ ${dep}", "dep"), ("a.b + 1", "a.b")],
)
def test_explicit_dependency_requires_definition(text, name):
    rule = formula_rule(text)
    assert analyze_business_formula(rule) == FormulaAnalysis(FormulaClass.ARITHMETIC, (name,))
    assert _unresolved(rule, {})
    context = (name, rule.business_domain, rule.object, rule.applicable_scope)
    assert not _unresolved(rule, {context: [claim(target=name)]})


@pytest.mark.parametrize(
    ("text", "target", "names"),
    [
        ("SUM(a.x)", "T", ()),
        ("T = SUM(CASE WHEN a.x = 'Ａ..Ｂ' THEN a.y ELSE 0 END)", "T", ()),
        ("a.b = SUM(c.d)", "a.b", ("a.b",)),
        ("a.b = ROUND(c.d, 2)", "a.b", ("a.b",)),
        ("SUM(CASE WHEN a.x = '${dep}' THEN a.y ELSE 0 END)", "T", ("dep",)),
        ("SUM(CASE WHEN a.x = 'A--B' THEN a.y ELSE 0 END)", "T", ()),
        ("ROUND(a.x, 2)", "T", ()),
    ],
)
def test_only_physical_rhs_columns_are_exempt(text, target, names):
    rule = formula_rule(text, target=target)
    assert analyze_business_formula(rule) == FormulaAnalysis(FormulaClass.PHYSICAL_SQL, names)
    assert _unresolved(rule, {}) == bool(names)
