"""Synthetic CASE annotations, single-operand prose and structural separators."""

from types import SimpleNamespace

import pytest
import sqlglot
from test_wave16_formula_sibling_reduction import FORMULA
from test_wave19d_stage2_decision import ROLES, evaluate, rule

from semantica_agent.modules.distillation import semantic_decision as decision
from semantica_agent.modules.distillation.business_formula import (
    FormulaClass,
    analyze_business_formula,
)
from semantica_agent.modules.distillation.synthesis_quarantine import _proof
from semantica_agent.modules.semantics.extensions import rule_has_expression

INVERSE = "col_a IN ('X', 'Y')"
PREDICATE = f"NOT {INVERSE}"
COMPLEMENT = f"{INVERSE} 时不计入 col_b"
FALLBACK = "WHEN 条件未成立或为未知时，该行贡献为 0"


def coverage(item, kind="SUM", predicate=PREDICATE, subjects=frozenset()):
    return decision.prove_case_fallback(
        item,
        predicate,
        "0",
        sqlglot.parse_one(predicate, read="doris"),
        agg_kind=kind,
        target="甲项",
        allowed_subjects=subjects,
    )


@pytest.mark.parametrize("kind", [None, "SUM", "COUNT", "AVG", "MIN", "MAX"])
@pytest.mark.parametrize(
    "item",
    [
        FALLBACK,
        FALLBACK + "（ELSE 0）",
        "该条件为假或未知时，该记录贡献记为0。",
        "条件为未知或不成立时，该行的贡献为0",
        "FALSE OR UNKNOWN 时，该行贡献 0",
        "UNKNOWN / FALSE → 贡献0",
        "否则该行对甲项的贡献为0",
    ],
)
def test_additive_contribution(item, kind):
    assert coverage(item, kind) == ("complete" if kind in (None, "SUM") else None)
    assert coverage("FALSE OR UNKNOWN 时，该行返回0", kind) == "complete"


@pytest.mark.parametrize(
    "item",
    [
        "FALSE 时，该行贡献为0",
        "UNKNOWN 时，该行贡献为0",
        "条件未成立时，该行贡献为0",
        "条件为未知时，该行贡献为0",
        FALLBACK.replace("0", "1"),
        FALLBACK.replace("贡献", "对乙项的贡献"),
        FALLBACK + "（ELSE 1）",
        FALLBACK + ";",
        FALLBACK + "/*x*/",
        FALLBACK + "--x",
        "条件未成立或未知时，该行对甲#备注的贡献为0",
    ],
)
def test_incomplete_or_conflicting_fallback(item):
    assert (
        decision.prove_case_fallback(
            item,
            PREDICATE,
            "0",
            sqlglot.parse_one(PREDICATE, read="doris"),
            agg_kind="SUM",
            target="甲#备注" if "#" in item else "甲项",
        )
        != "complete"
    )


def test_label_requires_single_predicate_column_and_independent_grounding():
    item = FALLBACK.replace("条件", "甲类")
    subjects = frozenset({"甲类"})
    assert coverage(item, subjects=subjects) == "complete"
    assert coverage(item) is None
    assert coverage(item, predicate=PREDICATE + " AND col_c = 1", subjects=subjects) is None


@pytest.mark.parametrize("kind,accepted", [("SUM", True), ("COUNT", False), ("AVG", False)])
@pytest.mark.parametrize("annotation", [FALLBACK, "ELSE 0"])
def test_negative_membership_and_quarantine_replay(kind, accepted, annotation):
    source = f"{kind}(CASE WHEN {PREDICATE} THEN col_b ELSE 0 END)"
    claim = rule(source, "formula", conditions=[PREDICATE], exceptions=[COMPLEMENT, annotation])
    result, receipts = evaluate(source, [claim], value="0")
    assert ("s" in result.accepted_source_ids) is accepted
    codes = sorted({d.code for d in result.defects_by_source["s"] if d.severity == "SUBSTANTIVE"})
    if accepted:
        # Supply a concrete plausible defect code so _proof() rejects due to replay acceptance.
        item = SimpleNamespace(fingerprint="s", reason="核验未通过 · FORMULA_OR_UNIT_DRIFT")
        with pytest.raises(ValueError):
            _proof(item, receipts, ROLES)
    else:
        item = SimpleNamespace(fingerprint="s", reason="核验未通过 · " + ",".join(codes))
        assert _proof(item, receipts, ROLES)
        mismatch = SimpleNamespace(fingerprint="s", reason="核验未通过 · CONDITION_OMISSION")
        with pytest.raises(ValueError):
            _proof(mismatch, receipts, ROLES)


@pytest.mark.parametrize(
    "item,operand,fallback,kind,expected",
    [
        (COMPLEMENT, "col_b", "0", None, True),
        (COMPLEMENT, "col_b", "0", "SUM", True),
        (COMPLEMENT, "col_b", "0", "AVG", False),
        (COMPLEMENT, "col_b", "0", "COUNT", False),
        (COMPLEMENT, "col_c", "0", "SUM", False),
        (COMPLEMENT, "col_b", "'0'", "SUM", False),
        (COMPLEMENT + " + 1", "col_b + 1", "0", "SUM", False),
        ("NOT " + COMPLEMENT, "col_b", "0", "SUM", False),
        (COMPLEMENT.replace("'X'", "'Z'"), "col_b", "0", "SUM", False),
        (COMPLEMENT.replace(" 时", "; 时"), "col_b", "0", "SUM", False),
        ("/*x*/" + COMPLEMENT, "col_b", "0", "SUM", False),
        (COMPLEMENT + "--x", "col_b", "0", "SUM", False),
    ],
)
def test_complement_requires_exact_inverse_and_operand(item, operand, fallback, kind, expected):
    inverse = sqlglot.parse_one(INVERSE, read="doris")
    then = sqlglot.parse_one(operand, read="doris")
    assert (
        decision.prove_case_complementary_prose(item, inverse, then, fallback, agg_kind=kind)
        is expected
    )


@pytest.mark.parametrize(
    "phrase", ["使用 col_a 汇总", "按 col_a 求和", "取 col_a 合计", "以 `col_a` 计算"]
)
def test_grounded_single_operand(phrase):
    candidate = FORMULA.model_copy(update={"assertion": phrase, "formula": phrase})
    assert analyze_business_formula(candidate).kind == FormulaClass.BUSINESS_COMPOSITION


@pytest.mark.parametrize(
    "phrase,assertion",
    [
        ("不使用 col_a 汇总", None),
        ("使用 col_a 汇总", "不得使用 col_a 汇总"),
        ("使用 col_a 汇总", "不得单独使用 col_a 汇总"),
        ("使用 col_a 汇总", "严禁单独使用 col_a 汇总"),
        ("使用 col_a 汇总", "不建议使用 col_a 汇总"),
        ("使用 col_a 汇总", "col_b + 使用 col_a 汇总"),
        ("使用 col_a 汇总", "使用 col_b 汇总"),
        ("使用 col_a 汇总", "使用 col_a 汇总 + col_b"),
        ("使用 col_a 汇总", "使用 col_a 汇总，另取 col_b"),
        ("使用 a、b 汇总", None),
        ("使用 a，b 汇总", None),
        ("使用 a/b 汇总", None),
        ("使用 a+b 汇总", None),
        ("使用 a\n汇总 b", None),
        ("使用 a 汇总 / b", None),
        ("使用 a 汇总 + 1", None),
        ("使用 col_a 汇总 col_b", None),
        ("使用 a 汇总 b", None),
        ("使用 a 汇总 col_b", None),
        ("使用 col_a 汇总 b", None),
        ("使用 a col_b 汇总", None),
        ("使用 col_a + col_b 汇总", None),
        ("使用 col_a 汇总 /", None),
        ("使用 t.col_a 汇总", None),
        ("使用 col_a 任意", None),
    ],
)
def test_unproven_prose_is_invalid(phrase, assertion):
    candidate = FORMULA.model_copy(update={"assertion": assertion or phrase, "formula": phrase})
    assert analyze_business_formula(candidate).kind == FormulaClass.INVALID


@pytest.mark.parametrize(
    "assertion,conditions",
    [
        ("使用 col_a 汇总 col_b", ["col_b"]),
        ("使用 col_a 汇总，减去 col_b", ["减去 col_b"]),
        ("使用 col_a 汇总，另取 col_b", ["另取 col_b"]),
    ],
)
def test_structured_metadata_cannot_bypass_extra_operand(assertion, conditions):
    candidate = FORMULA.model_copy(
        update={"assertion": assertion, "formula": "使用 col_a 汇总", "conditions": conditions}
    )
    assert analyze_business_formula(candidate).kind == FormulaClass.INVALID


def test_definition_cannot_classify_as_summary_formula():
    candidate = FORMULA.model_copy(
        update={
            "statement_type": "definition",
            "assertion": "使用 col_a 汇总",
            "formula": "使用 col_a 汇总",
        }
    )
    assert analyze_business_formula(candidate).kind == FormulaClass.INVALID


@pytest.mark.parametrize("text", ["类型A/类型B维度", "甲/乙分组说明", "## 甲类/乙类说明"])
def test_structural_separator_is_not_division(text):
    assert not rule_has_expression(text)


@pytest.mark.parametrize(
    "text",
    [
        "a / b",
        "a/b",
        "col_a / 100",
        "1/2",
        "甲值 / 乙值",
        "甲值/乙值",
        "计算公式为甲值/乙值说明",
        "甲/乙分组说明 | 公式为甲值/乙值",
        "甲/乙分组说明 | 销售额/人数",
        "甲/乙分组说明 > 0",
        "甲/乙分组说明 + 1",
        "SELECT 甲/乙分组说明 FROM t",
        "'a' - 'b'",
        "甲/乙分组说明，a/b",
    ],
)
def test_real_expressions_stay_restricted(text):
    assert rule_has_expression(text)
