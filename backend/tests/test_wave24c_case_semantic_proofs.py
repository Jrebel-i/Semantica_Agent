"""Synthetic single-branch CASE proofs through Stage 2 and native projection."""

import pytest
import sqlglot
from test_wave12_validator_fixes import check as check_binding
from test_wave19d_stage2_decision import evaluate, proof, rule
from test_wave19g_native_projection import build as build_native_plan

from semantica_agent.modules.distillation.semantic_decision import prove_case_complementary_prose

PRED = "col_type IN ('A', 'B')"
NEGATED = f"NOT {PRED}"
EXPLICIT = "WHEN 条件不为真时，ELSE 0"
NAMED = "col_type 的 IN 判断未返回 TRUE（包括 FALSE 和 NULL）时，该行的求和项为 0。"
CONTRIBUTION = "WHEN 条件为假或未知时，该记录对求和的贡献值为 0。"
EXCLUSION = f"{PRED} 的记录不计入 col_val"
COMPLEMENT = f"{EXCLUSION}，其贡献值为 0。"


def accepted(predicate, exceptions, *, conditions=None, kind="SUM", fallback="0", extra=""):
    case = f"CASE WHEN {predicate} THEN col_val{extra} ELSE {fallback} END"
    source = f"{kind}({case})" if kind else case
    claim = rule(
        source,
        "formula",
        target="指标甲",
        conditions=[predicate] if conditions is None else conditions,
        exceptions=exceptions,
    )
    result, _ = evaluate(source, [claim], value=fallback)
    return "s" in result.accepted_source_ids


def test_repaired_positive_and_negative_membership():
    assert accepted(PRED, [NAMED], conditions=[PRED, EXPLICIT])
    assert accepted(NEGATED, [COMPLEMENT, CONTRIBUTION])
    assert accepted(NEGATED, [COMPLEMENT], conditions=[NEGATED, EXPLICIT])


@pytest.mark.parametrize("trigger", ["不为真", "未为真", "未判为真"])
@pytest.mark.parametrize("kind", [None, "SUM", "AVG", "COUNT", "MIN", "MAX"])
def test_explicit_else_in_either_field(trigger, kind):
    note = f"WHEN 条件{trigger}时，ELSE 0"
    predicate = "col_a = col_b AND col_c > 2"
    assert accepted(predicate, [note], kind=kind)
    assert accepted(predicate, [], conditions=[predicate, note + "。"], kind=kind)
    for literal in ("'A'", "NULL", "-2.5"):
        typed = note.replace("0", literal)
        assert proof(typed, predicate=predicate, fallback=literal, agg_kind=kind) == "complete"
        assert proof(note, predicate=predicate, fallback=literal, agg_kind=kind) is None


@pytest.mark.parametrize("word", ["判断", "判定"])
@pytest.mark.parametrize(
    "trigger",
    [
        "未返回 TRUE（包括 FALSE 和 NULL）",
        "未返回 TRUE(包括 FALSE 和 NULL)",
        "未返回 TRUE（含 FALSE 和 NULL）",
        "未为真",
        "未判为真",
        "未判定为真",
        "不为真",
    ],
)
@pytest.mark.parametrize(
    "action", ["该行的求和项为 0", "求和项为 0", "该行以 0 计入求和", "单行贡献为 0"]
)
def test_named_in_requires_stage_two_opt_in(word, trigger, action):
    note = f"col_type 的 IN {word}{trigger}时，{action}。"
    assert proof(note, predicate=PRED, allow_named_column=True) == "complete"
    assert proof(note, predicate=PRED) is None


@pytest.mark.parametrize(
    "action", ["该记录对求和的贡献值为 0", "贡献为 0", "单行贡献为 0", "以 0 计入求和"]
)
def test_false_or_unknown_sum_actions(action):
    assert accepted(NEGATED, [COMPLEMENT, f"WHEN 条件为假或未知时，{action}。"])


@pytest.mark.parametrize("suffix", ["", "。", ".", ",其贡献为 0.", "，其贡献值为 0。"])
def test_exclusion_is_false_only(suffix):
    item = EXCLUSION + suffix
    assert proof(item, predicate=NEGATED) is None
    assert accepted(NEGATED, [item, "ELSE 0"])
    assert not accepted(NEGATED, [item])
    assert not accepted(NEGATED, [item, "FALSE -> 0"])


@pytest.mark.parametrize("kind", [None, "AVG", "COUNT", "MIN", "MAX"])
def test_sum_only_annotations(kind):
    assert not accepted(NEGATED, [COMPLEMENT, "ELSE 0"], kind=kind)
    for item in (NAMED, CONTRIBUTION):
        assert proof(item, predicate=PRED, allow_named_column=True, agg_kind=kind) is None


@pytest.mark.parametrize("literal", ["1", "-2.5", "'0'", "NULL"])
def test_contribution_requires_exact_numeric_fallback(literal):
    numeric = literal in ("1", "-2.5")
    for item in (NAMED, CONTRIBUTION):
        assert proof(item, predicate=PRED, fallback=literal, allow_named_column=True) is None
        result = proof(
            item.replace("0", literal), predicate=PRED, fallback=literal, allow_named_column=True
        )
        assert (result == "complete") is numeric
    assert prove_case_complementary_prose(
        COMPLEMENT.replace("0", literal),
        sqlglot.parse_one(PRED, read="doris"),
        sqlglot.parse_one("col_val", read="doris"),
        literal,
        agg_kind="SUM",
    ) is numeric


@pytest.mark.parametrize(
    "item",
    [
        COMPLEMENT.replace("0", "1"),
        COMPLEMENT.replace("col_val", "col_z"),
        COMPLEMENT.replace("'B'", "'C'"),
        COMPLEMENT.replace(PRED, NEGATED),
        COMPLEMENT + "另含甲",
    ],
)
def test_changed_complement_is_blocked_even_with_complete_fallback(item):
    assert not accepted(NEGATED, [item, CONTRIBUTION])


@pytest.mark.parametrize(
    "predicate,note", [(PRED, NAMED), (PRED, EXPLICIT), (NEGATED, CONTRIBUTION)]
)
def test_changed_branch_is_blocked(predicate, note):
    inverse = NEGATED if predicate == PRED else PRED
    assert not accepted(predicate, [note], fallback="1")
    assert not accepted(predicate, [note], conditions=[inverse, EXPLICIT])
    assert not accepted(predicate, [note], extra=" WHEN col_z = 1 THEN col_b")


def test_changed_negative_membership_is_blocked():
    assert not accepted(NEGATED, [COMPLEMENT, "ELSE 1"])
    assert not accepted(NEGATED, [COMPLEMENT, CONTRIBUTION], fallback="1")
    assert not accepted(PRED, [COMPLEMENT, CONTRIBUTION])
    assert not accepted(PRED, [NAMED], conditions=[PRED, EXPLICIT.replace("0", "1")])


@pytest.mark.parametrize("outcome", ["为假", "为未知", "未返回 TRUE（包括 FALSE）", "为真"])
def test_named_in_rejects_incomplete_or_reversed_outcome(outcome):
    note = NAMED.replace("未返回 TRUE（包括 FALSE 和 NULL）", outcome)
    assert not accepted(PRED, [note])


@pytest.mark.parametrize(
    "predicate", [NEGATED, f"{PRED} AND col_b = 1", "a." + PRED, PRED.replace("col_type", "col_z")]
)
def test_named_in_must_match_whole_predicate(predicate):
    assert not accepted(predicate, [NAMED])


def test_multi_when_blocks_complementary_prose():
    extra = " WHEN col_z = 1 THEN col_b"
    assert not accepted(NEGATED, [COMPLEMENT], extra=extra)
    assert not accepted(NEGATED, [COMPLEMENT.replace("col_val", "col_b")], extra=extra)
    assert not accepted(NEGATED, [COMPLEMENT], kind="COUNT", extra=extra)


@pytest.mark.parametrize("literal", ["0", "1", "-2.5", "NULL", "'Z'"])
def test_partial_else_span_accepts_conditions_only_fallback(literal):
    source = f"SUM(CASE WHEN {PRED} THEN col_val ELSE {literal} END)"
    note = f"WHEN 条件不为真时，ELSE {literal}"
    claim = rule(source, "formula", target="指标甲", conditions=[PRED, note], exceptions=[])
    check_binding(
        source,
        claim,
        [("EXCEPTION", literal, "NEUTRAL")],
        spans={"EXCEPTION": f"ELSE {literal}"},
    )
    wrong = "1" if literal == "0" else "0"
    check_binding(
        source,
        claim,
        [("EXCEPTION", wrong, "NEUTRAL")],
        "EXCEPTION_OMISSION",
        spans={"EXCEPTION": f"ELSE {literal}"},
    )


def test_conditions_only_fallback_discharges_excluded_membership():
    source = f"SUM(CASE WHEN {NEGATED} THEN col_val ELSE 0 END)"
    claim = rule(
        source,
        "formula",
        target="指标甲",
        conditions=[NEGATED, EXPLICIT],
        exceptions=[COMPLEMENT],
    )
    check_binding(
        source,
        claim,
        [("EXCEPTION", "'A', 'B'", "EXCLUDED")],
        applies_to="指标甲中不计入 col_val 的类型",
    )
    check_binding(
        source,
        claim,
        [("EXCEPTION", "'A', 'B'", "EXCLUDED")],
        "EXCEPTION_OMISSION",
        applies_to="指标乙中不计入 col_val 的类型",
    )


@pytest.mark.parametrize("grain", [True, False])
def test_native_projection_blocks_unpinned_named_in(grain):
    predicate = PRED.replace("col_type", "col_z")
    plan = build_native_plan(
        sql=f"SUM(CASE WHEN {predicate} THEN col_b ELSE 0 END)",
        conditions=(predicate,),
        exceptions=(NAMED.replace("col_type", "col_z"),),
        grain=grain,
    )
    assert not plan.docs
    assert {b["code"] if isinstance(b, dict) else b.code for b in plan.review_blockers} == {
        "PUBLIC_TEXT_UNSAFE"
    }
