"""Wave 15B eligibility and reducer dependency checks on synthetic verified rules."""

import pytest

from semantica_agent.modules.distillation.business_formula import (
    FormulaAnalysis,
    FormulaClass,
    analyze_business_formula,
)
from semantica_agent.modules.distillation.evidence_identity import Rule, semantic_fingerprint
from semantica_agent.modules.distillation.semantic_reduce import _unresolved


def formula(text, *, assertion=None, **changes):
    rule = Rule(
        target="T",
        object="O",
        display_label="Label A",
        business_domain="D",
        applicable_scope="S",
        effective_from=None,
        effective_to=None,
        statement_type="formula",
        assertion=text if assertion is None else assertion,
        formula=text,
        unit="UNIT_X",
        precision="不适用",
        grain="不适用",
        conditions=[],
        exceptions=[],
    )
    # Exercise missing/defaulted metadata even when normal wire validation forbids it.
    return rule.model_copy(update=changes)


def assert_blocked(rule):
    assert analyze_business_formula(rule).kind == FormulaClass.INVALID
    assert _unresolved(rule, {})
    assert _unresolved(rule, {}, defer_cross_target_refs=True)


@pytest.mark.parametrize(
    ("text", "unit", "kind"),
    [
        ("T kg = SUM(x)", "kg", FormulaClass.PHYSICAL_SQL),
        ("T UNIT_X\n= SUM(col_a)", "UNIT_X", FormulaClass.PHYSICAL_SQL),
        ("O UNIT_X = ROUND(a.x, 2)", "UNIT_X", FormulaClass.PHYSICAL_SQL),
        ("Ｌabel   A\tUNIT_X = A + B", "ＵNIT_X", FormulaClass.ARITHMETIC),
        ("T(UNIT_X) = SUM(a.x)", "UNIT_X", FormulaClass.PHYSICAL_SQL),
        ("O（UNIT_X） = SUM(col_a)", "UNIT_X", FormulaClass.PHYSICAL_SQL),
        ("T = SUM(col_a)", "不适用", FormulaClass.PHYSICAL_SQL),
    ],
)
def test_authorized_assignment_preserves_formula(text, unit, kind):
    rule = formula(text, unit=unit)
    before = semantic_fingerprint(rule)
    assert analyze_business_formula(rule) == FormulaAnalysis(kind, ())
    assert not _unresolved(rule, {})
    assert rule.formula == text and semantic_fingerprint(rule) == before


@pytest.mark.parametrize(
    ("lhs", "unit"),
    [
        ("T kg", "g"), ("Other kg", "kg"), ("T kg bonus", "kg"),
        ("Tkg", "kg"), ("T KG", "kg"), ("T kg g", "kg"), ("T kg g", "kg g"),
        ("T kg(g)", "kg"), ("T(kg) kg", "kg"), ("T kg/kg", "kg/kg"),
        ("T kg", None), ("T kg", ""), ("T kg", "  "), ("T kg", "不适用"),
        ("T 不适用", "不适用"), ("T N/A", "N/A"), ("T None", "None"),
        ("T unknown", "unknown"), ("T null", "null"),
    ],
)
def test_no_unit_inference_from_suffix_or_ambiguous_annotation(lhs, unit):
    assert_blocked(formula(f"{lhs} = SUM(x_kg)", unit=unit))


def test_defaulted_unit_cannot_authorize_suffix():
    assert_blocked(formula("T UNIT_X = SUM(x)", defaulted_fields=["unit"]))
    assert not _unresolved(formula("T UNIT_X = SUM(x)", defaulted_fields=["grain"]), {})


@pytest.mark.parametrize(
    "rhs", ["", "SUM(", "SUM()", "SUM(,x)", "SUM(x,)", "A + * B", "${}", "T UNIT_X + 甲、乙分组"]
)
def test_unit_does_not_authorize_broken_rhs_or_grouping_instruction(rhs):
    assert_blocked(formula(f"O UNIT_X = {rhs}"))


@pytest.mark.parametrize(
    ("rhs", "kind"),
    [
        ("${dep} + 1", FormulaClass.ARITHMETIC),
        ("SUM(CASE WHEN a.x = '${dep}' THEN a.y ELSE 0 END)", FormulaClass.PHYSICAL_SQL),
    ],
)
def test_unit_keeps_explicit_dependency_visible(rhs, kind):
    rule = formula(f"T UNIT_X = {rhs}")
    assert analyze_business_formula(rule) == FormulaAnalysis(kind, ("dep",))
    assert _unresolved(rule, {})
    key = ("dep", "D", "O", "S")
    dep = formula("SUM(x)", target="dep")
    assert not _unresolved(rule, {key: [dep]})
    assert _unresolved(rule, {key: [dep, dep]}, defer_cross_target_refs=True)
    assert _unresolved(formula("T UNIT_X = ${T}"), {}, defer_cross_target_refs=True)


@pytest.mark.parametrize(
    "text", ["直接汇总 `col_a`", "汇总 col_a", "Combine `_x2`", "Combine pairs `a.col_b`"]
)
def test_identifier_prose_preserves_evidence_and_adjustments(text):
    rule = formula(
        text,
        assertion=f"前文{text}，保留负值，不反转符号。",
        conditions=["保留负值"],
        exceptions=["不反转符号"],
    )
    before = rule.model_dump()
    assert analyze_business_formula(rule) == FormulaAnalysis(FormulaClass.BUSINESS_COMPOSITION, ())
    assert not _unresolved(rule, {})
    assert not _unresolved(rule, {}, defer_cross_target_refs=True)
    assert rule.model_dump() == before


@pytest.mark.parametrize(
    "assertion",
    [
        "汇总 col_b", "汇总 col_ab", "汇总 col_a.b", "汇总 COL_A", "汇总 `col_a`",
        "汇总 | col_a", "汇总 x，另见 col_a", "平均 col_a", "汇总 -col_a",
    ],
)
def test_prose_requires_same_operation_and_verbatim_operand(assertion):
    assert_blocked(formula("汇总 col_a", assertion=assertion))


def test_prose_requires_formula_claim():
    assert_blocked(formula("汇总 col_a", statement_type="definition"))


@pytest.mark.parametrize(
    "text",
    [
        "汇总 `col_a", "汇总 col_a`", "汇总 ``", "汇总 ``col_a``", "汇总 `a`.`b`",
        "汇总 `a.b.c`", "汇总 a.b", "汇总 .foo", "汇总 foo.", "汇总 `a..b`",
        "汇总 `1a`", "汇总 `a b`", "汇总 col_a col_b", "汇总 col_a;", "汇总 col_a ${dep}",
        "汇总 `${dep}`", "汇总 (col_a", "汇总 col_a)", "汇总 col_a + * B",
        "汇总 -col_a", "汇总 col_a + 反转符号", "保留负值 汇总 col_a (",
        "汇总 `SELECT`", "汇总 `a.from`", "汇总 " + "a_" * 65, "甲 " * 9 + "col_a",
        "汇总 col_a FROM t", "SELECT col_a FROM t", "汇总 col_a; DROP TABLE t",
    ],
)
def test_malformed_identifier_prose_is_blocked(text):
    assert_blocked(formula(text))


@pytest.mark.parametrize(
    "text", ["汇总 col_a，反转符号", "汇总 col_a，保留正值", "汇总 col_a，保留"]
)
def test_altered_or_truncated_adjustment_cannot_be_grounded(text):
    assert_blocked(formula(text, assertion="汇总 col_a，保留负值"))


@pytest.mark.parametrize("text", ["col_a + col_b", "A - col_a", "A_B + 1"])
def test_identifier_arithmetic_remains_valid(text):
    assert analyze_business_formula(formula(text)).kind == FormulaClass.ARITHMETIC


@pytest.mark.parametrize("operator", ["+", "-", "*", "/", "=", "<", ">", "!="])
def test_identifier_description_cannot_be_an_operand(operator):
    assert_blocked(formula(f"汇总 col_a {operator} x"))


@pytest.mark.parametrize("keyword", ["SELECT", "from", "WHERE", "JOIN", "union", "CASE", "DROP"])
def test_sql_tokens_inside_prose_are_blocked(keyword):
    assert_blocked(formula(f"汇总 {keyword} col_a"))


@pytest.mark.parametrize(
    "text",
    ["SAVEPOINT sp_1", "DEALLOCATE stmt_name", "汇总 EXEC proc_name", "汇总 EXECUTE proc_name"],
)
def test_b03_sql_commands_cannot_pass_identifier_prose(text):
    assert_blocked(formula(text))


@pytest.mark.parametrize(
    "assertion",
    [
        "不汇总 col_a",
        "汇总 col_a - col_b",
        "汇总 col_a >= 0",
        "汇总 col_aＸ",
        "汇总 col_a．b",
    ],
)
def test_b02_negated_truncated_or_continuing_assertions_blocked(assertion):
    assert_blocked(formula("汇总 col_a", assertion=assertion))


def test_b02_dropped_or_reversed_adjustment_clauses_blocked():
    assertion = "口径按时间汇总 col_a，保留负值扣减，不再次翻转符号。"
    good = formula(
        "汇总 col_a",
        assertion=assertion,
        conditions=["按时间汇总", "保留负值扣减"],
        exceptions=["不再次翻转符号"],
    )
    assert analyze_business_formula(good) == FormulaAnalysis(FormulaClass.BUSINESS_COMPOSITION, ())
    assert not _unresolved(good, {})
    for bad in (
        formula(
            "汇总 col_a",
            assertion=assertion,
            conditions=["按时间汇总"],
            exceptions=["不再次翻转符号"],
        ),
        formula(
            "汇总 col_a",
            assertion=assertion,
            conditions=["按时间汇总", "保留负值扣减"],
            exceptions=[],
        ),
        formula(
            "汇总 col_a",
            assertion=assertion,
            conditions=["按时间汇总", "保留负值扣减"],
            exceptions=["再次翻转符号"],
        ),
    ):
        assert_blocked(bad)


@pytest.mark.parametrize(
    ("text", "updates"),
    [
        ("T _ = SUM(x)", {"unit": "_"}),
        ("T 暂无 = SUM(x)", {"unit": "暂无"}),
        ("T kg kg = SUM(x)", {"display_label": "T kg", "unit": "kg"}),
        ("T(kg) kg = SUM(x)", {"object": "T(kg)", "unit": "kg"}),
        ("T kg = SUM(x)", {"unit": "kg", "assertion": "T g = SUM(x)"}),
    ],
)
def test_b04_placeholder_repeated_or_ungrounded_unit_labels_blocked(text, updates):
    assert_blocked(formula(text, **updates))


@pytest.mark.parametrize(
    "rhs",
    [
        "SUM(DISTINCT)",
        "SUM(CASE WHEN x > 0 x ELSE 0 END)",
        "SUM(x,y)",
    ],
)
def test_b05_malformed_aggregate_rhs_blocked_on_unit_qualified_lhs(rhs):
    assert_blocked(formula(f"T kg = {rhs}", unit="kg"))


@pytest.mark.parametrize("text", ["A -col_a", "A - col_a", "Net Sales_US + Tax"])
def test_n01_existing_arithmetic_preserved(text):
    assert analyze_business_formula(formula(text)).kind == FormulaClass.ARITHMETIC


@pytest.mark.parametrize("text", ["汇总 -col_a", "汇总 -col_a + 1"])
def test_n01_signed_described_identifier_blocked(text):
    assert_blocked(formula(text))


@pytest.mark.parametrize(
    "ident",
    ["order2_id", "_x2", "v2_amount", "col_a", "`col_a`"],
)
def test_b01_native_plan_never_leaks_identifier_prose_into_public_ontology(ident):
    from types import SimpleNamespace

    from semantica_agent.modules.distillation.native_plan import Claim, NativePlan, PlanBlocker
    from semantica_agent.modules.semantics.native import PendingMetric

    expr = f"汇总 {ident}"
    raw_ident = ident.strip("`")
    with pytest.raises(ValueError, match="业务公式不能包含 SQL 或物理表列"):
        PendingMetric(
            ref="metric:d__t",
            display_name="T",
            business_formula=expr,
            pending_reason="待确认",
        )
    f_rule = formula(expr, assertion=f"口径说明：{expr}。")
    d_rule = Rule(
        target="T",
        object="O",
        display_label="T",
        business_domain="D",
        applicable_scope="S",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        assertion="口径说明。",
        formula=None,
        unit="不适用",
        precision="不适用",
        grain="不适用",
        conditions=[],
        exceptions=[],
    )
    anchor = {
        "doc_id": "d1",
        "version_id": "v1",
        "start_line": 1,
        "end_line": 1,
        "excerpt": f"口径说明：{expr}。",
    }
    src = SimpleNamespace(anchor=anchor, rules=[])
    plan = NativePlan(
        {},
        [Claim(f_rule, [src]), Claim(d_rule, [src])],
        True,
        restricted_identifiers={raw_ident},
    )
    with pytest.raises(PlanBlocker) as exc:
        plan.build()
    assert exc.value.code == "BINDING_UNPROVEN"
    for content in plan.docs.values():
        assert raw_ident not in content
