"""Source-bound CASE annotations, qualification lists and structural slashes."""

import pytest
from test_wave16_formula_sibling_reduction import FORMULA
from test_wave19d_stage2_decision import PRED, evaluate, proof, rule, sql

from semantica_agent.modules.distillation.business_formula import (
    FormulaClass,
    analyze_business_formula,
)
from semantica_agent.modules.semantics.extensions import rule_has_expression

OUTCOME = f"{PRED} 的谓词结果为 FALSE 或 UNKNOWN 时，该行对求和的贡献为 0。"
PARTICIPATION = "col_a条件未成立时，每行以 0 参与求和（ELSE 0）。"


@pytest.mark.parametrize(
    "item",
    [
        OUTCOME,
        "WHEN " + OUTCOME.replace(" 或 ", "/"),
        PARTICIPATION,
        PARTICIPATION.replace("（ELSE 0）", ", ELSE 0"),
    ],
)
def test_shared_sum_fallback(item):
    assert proof(item) == "complete"
    source = sql()
    claim = rule(source, "formula", conditions=[PRED], exceptions=[item])
    result, _ = evaluate(source, [claim], value="0")
    assert "s" in result.accepted_source_ids
    for field in ("formula", "assertion"):
        changed = {**claim, field: source.replace("col_b", "col_c")}
        result, _ = evaluate(source, [changed], value="0")
        assert "s" not in result.accepted_source_ids


def test_subject_requires_unique_grounding():
    item = PARTICIPATION.replace("col_a", "甲类")
    assert proof(item, allowed_subjects={"甲类"}) == "complete"
    assert proof(item, allowed_subjects={"乙类"}) is None
    assert proof(item, predicate=PRED + " AND col_c = 1", allowed_subjects={"甲类"}) is None


@pytest.mark.parametrize("item", [PARTICIPATION, OUTCOME])
@pytest.mark.parametrize("kind", ["COUNT", "AVG", "MAX", "MIN", None])
def test_contribution_requires_sum(item, kind):
    assert proof(item, agg_kind=kind) is None


def test_bare_case_and_non_numeric_fallback_rejected_for_new_additive_wording():
    bare_outcome = f"{PRED} 的谓词结果为 FALSE 或 UNKNOWN 时，该行的贡献为 0。"
    assert proof(bare_outcome, agg_kind=None) is None
    assert proof(OUTCOME.replace("为 0", "为 NULL"), fallback="NULL", agg_kind="SUM") is None
    assert proof(OUTCOME.replace("为 0", "为 'V3'"), fallback="'V3'", agg_kind="SUM") is None


@pytest.mark.parametrize(
    "item",
    [
        OUTCOME.replace("V1", "V3"),
        OUTCOME.replace("对求和", "对乙项求和"),
        OUTCOME.replace(" 或 UNKNOWN", ""),
        OUTCOME.replace("为 0", "为 1"),
        PARTICIPATION.replace("（ELSE 0）", ""),
        PARTICIPATION.replace("ELSE 0", "ELSE '0'"),
        PARTICIPATION.replace("以 0", "以 1"),
        PARTICIPATION.replace("col_a", "col_c"),
        PARTICIPATION.replace("（", "#（"),
        PARTICIPATION.replace("ELSE 0", "ELSE 1"),
    ],
)
def test_unproved_annotation(item):
    assert proof(item) != "complete"


def analyze(text):
    return analyze_business_formula(FORMULA.model_copy(update={"formula": text, "assertion": text}))


@pytest.mark.parametrize(
    "base,kind",
    [
        ("T U\n= SUM(col_a)", FormulaClass.PHYSICAL_SQL),
        ("SUM(col_a)", FormulaClass.PHYSICAL_SQL),
        ("按 col_a 求和", FormulaClass.BUSINESS_COMPOSITION),
        ("T = ${甲项} + ${乙项}", FormulaClass.ARITHMETIC),
    ],
)
def test_qualified_base(base, kind):
    qualified = (
        base + "\n+ 甲类/乙类条件\n+ col_b >= start_ts\n+ col_b < end_ts"
        "\n+ col_c IN ('X', 'Y')\n+ col_d != 2\n+ col_e = 1"
    )
    assert analyze(base).kind == kind
    assert analyze(qualified) == analyze(base)


def test_arithmetic_list_retains_dependencies():
    result = analyze("T = ${甲项}\n+ ${乙项}")
    assert result.references == ("甲项", "乙项")


@pytest.mark.parametrize("base", ["U = SUM(col_a)", "T = SUM(", "T = 1 / 0"])
def test_invalid_base_is_not_repaired(base):
    assert analyze(base + "\n+ col_b = 1").kind == FormulaClass.INVALID


@pytest.mark.parametrize(
    "term",
    [
        "col_b",
        "SUM(col_b)",
        "100",
        "指标乙",
        "col_b + 1",
        "col_b >= 1 + col_c",
        "甲值/乙值",
        "col_c = 1 # x",
        "col_d IN ()",
        "col_b = '${乙项}'",
        "col_b = `乙项`",
        "甲项/乙项相除条件",
        "甲项/乙项比率条件",
        "甲值/乙值范围",
        "col_a IN ('A',, 'B')",
        "col_a IN (,'B')",
        "col_a IN ('A',)",
    ],
)
def test_mixed_list_cannot_drop_operands(term):
    assert analyze(f"T = SUM(col_a)\n+ col_b < end_ts\n+ {term}").kind == FormulaClass.INVALID


@pytest.mark.parametrize(
    "line",
    [
        "col_b = '${乙项}'",
        "col_b = `乙项`",
        "col_a IN ('A',, 'B')",
        "col_a IN (,'B')",
        "col_a IN ('A',)",
    ],
)
def test_single_unsafe_qualification_is_rejected(line):
    assert analyze(f"T = SUM(col_a)\n+ {line}").kind == FormulaClass.INVALID
    assert analyze(f"T = ${{甲项}} + ${{乙项}}\n+ {line}").kind == FormulaClass.INVALID


@pytest.mark.parametrize("line", ["甲项/乙项相除条件", "甲项/乙项比率条件", "甲值/乙值范围"])
def test_arithmetic_looking_qualification_never_stripped_to_physical_sql(line):
    assert analyze(f"T = SUM(col_a)\n+ {line}").kind != FormulaClass.PHYSICAL_SQL
    assert analyze(f"T = SUM(col_a)\n+ col_b = 1\n+ {line}").kind == FormulaClass.INVALID


@pytest.mark.parametrize(
    "text",
    [
        "| 类别A / 类别B | col_a | 说明 |",
        "类别A / 类别B",
        "甲类 / AB",
        "按甲项/乙项范围统计",
        "说明，按甲项/乙项范围统计。",
        "类别A / 类别B · 说明",
        "甲项/乙项类字段说明",
        "| 甲项 / AB | col_a | 甲项/乙项类字段说明 |",
    ],
)
def test_structural_slash(text):
    assert not rule_has_expression(text)


@pytest.mark.parametrize(
    "text",
    [
        "甲值/乙值",
        "| 甲值 / 乙值 | col_a | 说明 |",
        "甲值 / AB",
        "结果：甲值 / AB",
        "甲值/乙值范围",
        "销售额/UV",
        "| 计算公式 | 甲项 / AB |",
        "计算公式为甲项/乙项类字段说明",
        "甲项/乙项范围统计 + 1",
        "100 / 2",
        "SUM(col_a) / COUNT(col_b)",
        "甲类 / SELECT",
        "甲类 / JOIN",
        "甲类 / SUM",
        "甲类 / GROUP",
        "甲类 / ORDER",
        "甲类 / BY",
        "甲类 / AB = 1",
        "甲类 / AB / 2",
        "甲项/乙项范围统计，甲值/乙值",
        "甲项 - 乙项",
    ],
)
def test_arithmetic_still_detected(text):
    assert rule_has_expression(text)
