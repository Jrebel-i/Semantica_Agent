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
        ("T", "Net Profit\n^ 2"),
        ("T", "Total Hours\n% Daily Hours"),
        ("T", "Group Revenue + Group Expenses"),
        ("T", "Gross sales by region * 15%"),
        ("T", "Gross sales with tax / Active Users"),
        ("T", "a/b/c"),
        ("T", "Revenue / Cost / Factor"),
        ("T", "Net Cost / ABS(ROUND(-2, 1))"),
        ("T", "Net Cost / SQRT(2)"),
        ("T", "Net Cost / COALESCE(NULLIF(1, 1), 2)"),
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
        "Gross sales by region",
        "Gross sales with tax",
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
        "SHOW TABLES",
        "USE analytics",
        "GRANT ALL ON t TO u",
        "REVOKE ALL ON t FROM u",
        "EXPLAIN orders",
        "BEGIN TRANSACTION",
        "A PARTITION BY B",
        "Group Revenue + Group By Dept",
        "private report /home/private/path",
        "See details /workspace/results/report",
        "Net Cost + MOD(3, 0)",
        "Net Cost + MOD(amount, ABS(0))",
        "Net Cost + SQRT(-1)",
        "Net Cost + POW(0, -1)",
        "A / ABS(0)",
        "A / ROUND(0, 2)",
        "A + SQRT(-1)",
        "Net Cost / NULLIF(0, 0)",
        "Net Cost / ROUND(1, -50000)",
        "Net Cost / ABS(0)",
        "Net Cost / ROUND(0, 2)",
        "Net Cost / ABS(ROUND(0, 1))",
        "Net Cost / FLOOR(.9)",
        "Net Cost / CEIL(-.5)",
        "Net Cost / CEILING(-.5)",
        "Net Cost / POWER(0, 2)",
        "Net Cost / SQRT(0)",
        "Net Cost / MOD(4, 2)",
        "Net Cost / TRUNC(.09, 1)",
        "Net Cost / TRUNCATE(.9, 0)",
        "Net Cost / LEAST(0, 2)",
        "Net Cost / GREATEST(0, -2)",
        "Net Cost / COALESCE(NULLIF(1, 1), 0)",
        "Net Cost / NULLIF(0, 1)",
        "Net Cost / IFNULL(0, 1)",
        "Net Cost / NVL(0, 1)",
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
        ("SUM(a.x + -1)", "T", ()),
        ("SUM(CASE WHEN a.x = '{x}' THEN a.y ELSE 0 END)", "T", ()),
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


@pytest.mark.parametrize(
    ("text", "assertion"),
    [("paid orders", "unpaid orders"), ("net cost", "Internet costs"), ("net cost", "net costs")],
)
def test_prose_requires_whole_words(text, assertion):
    rule = formula_rule(text, assertion=assertion)
    assert analyze_business_formula(rule).kind == FormulaClass.INVALID
    assert _unresolved(rule, {})


@pytest.mark.parametrize("name", ["a.b.c", "a..b", ".a", "a."])
@pytest.mark.parametrize("template", ["{}", "SUM(CASE WHEN a.x = '{}' THEN a.y ELSE 0 END)"])
def test_invalid_reference_even_with_matching_definition(name, template):
    rule = formula_rule(template.format("${" + name + "}"))
    context = (name, rule.business_domain, rule.object, rule.applicable_scope)
    assert _unresolved(rule, {context: [claim(target=name)]})
    assert analyze_business_formula(rule).kind == FormulaClass.INVALID


@pytest.mark.parametrize("field", ["object", "display_label"])
def test_aggregate_with_label_preserves_explicit_dependencies(field):
    text = "Gross Sales = SUM(CASE WHEN a.x = '${dep}' THEN a.y ELSE 0 END)"
    rule = formula_rule(text).model_copy(update={field: "Ｇross  Sales"})
    assert analyze_business_formula(rule) == FormulaAnalysis(FormulaClass.PHYSICAL_SQL, ("dep",))


@pytest.mark.parametrize("field", ["object", "display_label"])
@pytest.mark.parametrize("rhs", ["Net Cost + Tax", "SUM(a.x)", "ROUND(a.x, 2)"])
def test_assignment_accepts_normalized_rule_labels(field, rhs):
    rule = formula_rule(f"Gross Sales = {rhs}").model_copy(update={field: "Ｇross  Sales"})
    assert not _unresolved(rule, {})


def test_round2_chained_division_and_fractional_powers():
    assert analyze_business_formula(
        formula_rule("SUM(a.duration_ms)\n/1000/60")
    ) == FormulaAnalysis(FormulaClass.PHYSICAL_SQL, ())
    assert analyze_business_formula(
        formula_rule("ROUND(a.x * POWER(4, 0.5), 2)")
    ) == FormulaAnalysis(FormulaClass.PHYSICAL_SQL, ())
    assert analyze_business_formula(
        formula_rule("Principal Amount * POWER(1.05, 1/12)")
    ) == FormulaAnalysis(FormulaClass.ARITHMETIC, ())
    assert analyze_business_formula(
        formula_rule("Net Cost / POWER(0, 2)")
    ) == FormulaAnalysis(FormulaClass.INVALID, ())
