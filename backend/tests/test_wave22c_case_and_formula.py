"""Wave 22-C. Source-bound CASE annotations and qualification grammar."""

import logging
from types import SimpleNamespace

import pytest
from test_wave12_validator_fixes import check
from test_wave19d_stage2_decision import evaluate, proof, rule

from semantica_agent.modules.distillation.business_formula import (
    FormulaClass,
    analyze_business_formula,
)
from semantica_agent.modules.distillation.evidence_identity import Rule
from semantica_agent.modules.distillation.semantic_reduce import reduce_rules_v2

MEMBERS = "'T1', 'T2'"
PRED = f"col_type IN ({MEMBERS})"
NEGATED = f"NOT {PRED}"
CONTRIBUTION = f"当 {PRED} 未判定为真时，该行对求和的贡献为 0。"
FALLBACK = f"WHEN {NEGATED} 未判为真时，ELSE 0"
OWNER = "指标甲中不计入 col_val 的类别甲"
BASE = "某维度指标\n= 基础指标"
LINE = "按已确认的维度甲、维度乙或维度丙字段筛选或分组"


def case(predicate, condition, exception):
    source = f"SUM(CASE WHEN {predicate} THEN col_val ELSE 0 END)"
    claim = rule(source, "formula", target="指标甲", conditions=[condition], exceptions=[exception])
    return source, claim


@pytest.mark.parametrize("prefix", ["", "当 "])
@pytest.mark.parametrize("word", ["未判定为真", "未判为真", "不为真", "未成立或为未知"])
def test_branch_annotation_and_complete_outcome(prefix, word):
    exception = CONTRIBUTION.replace("未判定为真", word)
    source, claim = case(PRED, f"{prefix}{PRED} 时取 col_val", exception)
    result, _ = evaluate(source, [claim], value="0")
    assert "s" in result.accepted_source_ids
    item = FALLBACK.replace("未判为真", word).replace("IN", "in").replace(", ", ",")
    assert proof(item, predicate=NEGATED) == "complete"


@pytest.mark.parametrize(
    "condition",
    [
        f"{PRED} 时取 col_other",
        f"{NEGATED} 时取 col_val",
        f"{PRED.replace('T2', 'T3')} 时取 col_val",
        f"{PRED} 时取 col_val + 1",
        f"{PRED} 时取 col_val -- x",
    ],
)
def test_branch_annotation_requires_exact_branch(condition):
    source, claim = case(PRED, condition, "ELSE 0")
    result, _ = evaluate(source, [claim], value="0")
    assert "s" not in result.accepted_source_ids


@pytest.mark.parametrize("kind", [None, "COUNT", "AVG", "MIN", "MAX"])
def test_contribution_requires_sum(kind):
    assert proof(CONTRIBUTION, predicate=PRED, agg_kind=kind) is None


@pytest.mark.parametrize("value", ["NULL", "'0'"])
def test_contribution_requires_number(value):
    item = CONTRIBUTION.replace(" 0。", f" {value}。")
    assert proof(item, predicate=PRED, fallback=value) is None
    assert proof(FALLBACK, predicate=NEGATED, fallback=value) is None
    typed = FALLBACK.replace("ELSE 0", f"ELSE {value}")
    assert proof(typed, predicate=NEGATED, fallback=value) == "complete"


@pytest.mark.parametrize(
    "exception",
    [
        PRED,
        f"当 {PRED} 时为 0",
        FALLBACK.replace("NOT ", ""),
        FALLBACK.replace("T2", "T3"),
        FALLBACK.replace("未判为真", "未成立"),
        FALLBACK.replace("ELSE 0", "ELSE 1"),
        FALLBACK.replace("ELSE 0", "ELSE NULL"),
        FALLBACK.replace("ELSE 0", "ELSE '0'"),
        FALLBACK + ";",
    ],
)
def test_false_only_or_changed_fallback_fails(exception):
    source, claim = case(NEGATED, NEGATED, exception)
    result, _ = evaluate(source, [claim], value="0")
    assert "s" not in result.accepted_source_ids


@pytest.mark.parametrize("action", ["不计入 col_val", "不纳入 col_val", "排除于 col_val 之外"])
def test_excluded_list_proved_by_same_case(action):
    source, claim = case(NEGATED, NEGATED, FALLBACK)
    owner = f"指标甲中{action}的类别甲"
    check(source, claim, [("EXCEPTION", MEMBERS, "EXCLUDED")], applies_to=owner)


@pytest.mark.parametrize(
    "owner,members",
    [
        (OWNER.replace("指标甲", "指标乙"), MEMBERS),
        ("指标乙和" + OWNER, MEMBERS),
        (OWNER + "或指标乙", MEMBERS),
        (OWNER.replace("col_val", "col_type"), MEMBERS),
        (OWNER.replace("col_val", "col_other"), MEMBERS),
        (OWNER, "'T1'"),
        (OWNER, "'T2', 'T1'"),
        (OWNER, "'T1', 'T3'"),
    ],
)
def test_excluded_list_cannot_borrow_ownership(owner, members):
    source, claim = case(NEGATED, NEGATED, "ELSE 0")
    check(
        source, claim, [("EXCEPTION", members, "EXCLUDED")], "EXCEPTION_OMISSION", applies_to=owner
    )


@pytest.mark.parametrize(
    "item", [CONTRIBUTION.replace("T1", "T3"), CONTRIBUTION.replace("为 0", "为 1")]
)
def test_contribution_requires_exact_predicate_and_value(item):
    assert proof(item, predicate=PRED) is None


def test_ambiguous_case_cannot_supply_excluded_list():
    source = f"SUM(CASE WHEN {NEGATED} THEN col_val WHEN col_other = 1 THEN col_alt ELSE 0 END)"
    claim = rule(source, "formula", target="指标甲", conditions=[NEGATED], exceptions=[FALLBACK])
    check(
        source, claim, [("EXCEPTION", MEMBERS, "EXCLUDED")], "FORMULA_OR_UNIT_DRIFT",
        applies_to=OWNER,
    )


def test_competing_claims_cannot_supply_excluded_list():
    source, claim = case(NEGATED, NEGATED, FALLBACK)
    other = {**claim, "target": "指标乙"}
    result, _ = evaluate(source, [claim, other], value=MEMBERS, scopes=(OWNER, OWNER))
    assert "s" not in result.accepted_source_ids
    assert "EXCEPTION_OMISSION" in {d.code for d in result.defects_by_source["s"]}


def test_annotation_cannot_rewrite_a_quoted_literal():
    predicate = "col_type = 'T1 THEN T2'"
    condition = "col_type = 'T1 时取 T2' THEN col_val"
    source, claim = case(predicate, condition, "ELSE 0")
    result, _ = evaluate(source, [claim], value="0")
    assert "s" not in result.accepted_source_ids


def formula(text):
    return Rule(**rule(text, "formula", target="某维度指标", conditions=[], exceptions=[]))


@pytest.mark.parametrize(
    "line", [LINE, "按甲类、乙类维度筛选/分组", "按已确认的维度甲或维度乙筛选或分组"]
)
@pytest.mark.parametrize("base", [BASE, "某维度指标 = ${指标甲} + ${指标乙}"])
def test_qualification_retains_base_and_references(line, base):
    expected = analyze_business_formula(formula(base))
    assert expected.kind != FormulaClass.INVALID
    qualified = formula(f"{base}\n+ {line}")
    assert analyze_business_formula(qualified) == expected
    unsupported = qualified.model_copy(update={"assertion": base})
    assert analyze_business_formula(unsupported).kind == FormulaClass.INVALID


@pytest.mark.parametrize(
    "line",
    [
        LINE + "; SELECT 1",
        LINE + " + 1",
        LINE + "\n+ 指标乙",
        LINE.replace("维度甲", "${指标甲}"),
        "按已确认的甲加上乙筛选或分组",
        "按已确认的甲与乙相乘筛选或分组",
        "按已确认的甲减乙筛选或分组",
        "按已确认的甲/乙筛选或分组",
        "按已确认的甲+乙筛选或分组",
        "按已确认的甲筛选或分组 +",
        "按已确认的甲筛选或分组 -- x",
    ],
)
def test_invalid_qualification_cannot_be_arithmetic(line):
    assert analyze_business_formula(formula(f"{BASE}\n+ {line}")).kind == FormulaClass.INVALID


@pytest.mark.parametrize("base", ["指标乙 = 基础指标", BASE + " +", "某维度指标 = 1 / 0", ""])
def test_qualification_does_not_repair_base(base):
    assert analyze_business_formula(formula(f"{base}\n+ {LINE}")).kind == FormulaClass.INVALID


@pytest.mark.parametrize(
    "text,counts",
    [
        (BASE + " +", "invalid_formula=1 unresolved_dependency=0"),
        ("某维度指标 = ${指标乙}", "invalid_formula=0 unresolved_dependency=1"),
    ],
)
def test_reducer_attribution_preserves_contract(text, counts, caplog):
    with caplog.at_level(logging.INFO, logger=reduce_rules_v2.__module__):
        _, blocked = reduce_rules_v2({"s": [formula(text)]}, journal=SimpleNamespace(calls=None))
    assert blocked == {"s": "UNRESOLVED_REFERENCE"}
    assert counts in caplog.text
    assert "指标" not in caplog.text


def test_w22c_r1_review_regressions():
    import sqlglot

    from semantica_agent.modules.distillation.semantic_decision import prove_case_fallback

    # N2: SQL equality starting with 按 and containing 分组 must still parse as SQL qualification.
    assert (
        analyze_business_formula(formula(f"{BASE}\n+ 按键 = '分组'")).kind
        == FormulaClass.ARITHMETIC
    )
    # R2: Existing 条件/要求/范围 qualifications starting with 按 must stay PHYSICAL_SQL.
    for qual in ("按区域筛选条件", "按类别分组要求"):
        assert (
            analyze_business_formula(formula(f"SUM(col_a)\n+ {qual}")).kind
            == FormulaClass.PHYSICAL_SQL
        )

    # B3: Quoted literal containing 时取 must still parse as plain SQL condition.
    quoted_pred = "col_a = '甲时取乙'"
    source, claim = case(quoted_pred, quoted_pred, "ELSE 0")
    check(source, claim, [("FORMULA", source, "REQUIRED")])

    # B4: Existing grounded prose fallback wording must not regress.
    test_expr = sqlglot.parse_one("col_a = 'A'", read="doris")
    assert (
        prove_case_fallback(
            "WHEN 条件未判定为真时，取 0", "col_a = 'A'", "0", test_expr, agg_kind="SUM"
        )
        == "complete"
    )

    # N1: Parenthesized predicate matches symmetrically.
    assert (
        prove_case_fallback(
            "WHEN (col_a = 'A') 未判定为真时，ELSE 0",
            "col_a = 'A'",
            "0",
            test_expr,
            agg_kind="SUM",
        )
        == "complete"
    )

    # B2: Competing ownership phrases in excluded inventory scope must fail with EXCEPTION_OMISSION.
    neg_source, neg_claim = case(NEGATED, NEGATED, FALLBACK)
    for bad_scope in (
        "指标甲中不计入 col_val 的类别甲另含指标乙",
        "指标甲中不计入 col_val 的类别暨指标乙",
        "指标甲中不计入 col_val 的类别并归属指标乙",
    ):
        check(
            neg_source,
            neg_claim,
            [("EXCEPTION", MEMBERS, "EXCLUDED")],
            expected="EXCEPTION_OMISSION",
            applies_to=bad_scope,
        )

