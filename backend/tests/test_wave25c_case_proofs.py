"""Synthetic Stage 2 proofs for complementary exclusions and non-TRUE fallbacks."""

import pytest
import sqlglot
from test_wave19d_stage2_decision import proof
from test_wave19g_native_projection import build as build_native_plan
from test_wave24c_case_semantic_proofs import NAMED, NEGATED, PRED, accepted

from semantica_agent.modules.distillation.semantic_decision import (
    _conditional_view,
    prove_case_complementary_prose,
)
from semantica_agent.semantic_audit.binding import SemanticClaimView

EXCLUSION = f"{PRED} 的记录不按 col_val 计入。"
CONTRIBUTION = "CASE 条件未判定为真时，该记录对求和的贡献为 0。"
EXPLICIT = "CASE 条件不为真时，ELSE 0"


def test_repaired_formula_with_both_verifiers_passing():
    assert accepted(NEGATED, [EXCLUSION, CONTRIBUTION], conditions=[NEGATED])
    assert accepted(NEGATED, [EXCLUSION], conditions=[NEGATED, EXPLICIT])


@pytest.mark.parametrize("trigger", ["未判定为真", "不为真", "未为真", "未判为真", "为假或未知"])
@pytest.mark.parametrize("noun", ["贡献", "贡献值"])
def test_case_sum_contribution(trigger, noun):
    note = f"cAsE 条件{trigger}时，该记录对求和的{noun}为 -2.5。"
    assert proof(note, predicate=NEGATED, fallback="-2.5") is None
    assert proof(note, predicate=NEGATED, fallback="-2.5", allow_case_wording=True) == "complete"
    assert proof(note, predicate=NEGATED, fallback="-2.50", allow_case_wording=True) is None


@pytest.mark.parametrize("literal", ["0", "-2.5", "'A'", "NULL"])
def test_explicit_else_matches_typed_literal(literal):
    note = f"CASE 条件不为真时，ELSE {literal}"
    assert proof(note, fallback=literal, agg_kind=None) is None
    assert proof(note, fallback=literal, agg_kind=None, allow_case_wording=True) == "complete"
    assert proof(note, fallback="1", allow_case_wording=True) is None
    assert proof(note + " + 1", fallback=literal, allow_case_wording=True) is None


@pytest.mark.parametrize("suffix", ["", ".", "。", ",其贡献为 0.", "，其贡献值为 0。"])
def test_complement_cannot_cover_unknown(suffix):
    note = EXCLUSION[:-1] + suffix
    assert proof(note, predicate=NEGATED) is None
    assert accepted(NEGATED, [note, "ELSE 0"])
    assert not accepted(NEGATED, [note])
    assert not accepted(NEGATED, [note, "FALSE -> 0"])


def test_optional_value_requires_exact_sum_fallback():
    note = EXCLUSION[:-1] + "，其贡献值为 -2.5。"
    assert accepted(NEGATED, [note, "ELSE -2.5"], fallback="-2.5")
    assert not accepted(NEGATED, [note, "ELSE 0"])
    assert accepted(NEGATED, [EXCLUSION, EXPLICIT], kind=None)
    assert not accepted(NEGATED, [EXCLUSION[:-1] + "，其贡献为 0", EXPLICIT], kind=None)
    assert not accepted(NEGATED, [EXCLUSION, "ELSE 1"], fallback="1")
    assert not accepted(NEGATED, [EXCLUSION, CONTRIBUTION], fallback="1")
    assert not accepted(NEGATED, [EXCLUSION, "ELSE 1"])


@pytest.mark.parametrize("kind", ["AVG", "COUNT", "MIN", "MAX"])
def test_non_additive_aggregates_reject_each_annotation(kind):
    assert not accepted(NEGATED, [EXCLUSION, EXPLICIT], kind=kind)
    assert proof(CONTRIBUTION, predicate=NEGATED, agg_kind=kind) is None


@pytest.mark.parametrize("literal", ["'0'", "NULL"])
def test_contribution_requires_numeric_sum(literal):
    assert proof(CONTRIBUTION.replace("0", literal), fallback=literal) is None
    assert proof(CONTRIBUTION, agg_kind=None) is None


@pytest.mark.parametrize(
    "note",
    [
        EXCLUSION.replace("col_val", "col_b"),
        EXCLUSION.replace("col_val", "COL_VAL"),
        EXCLUSION.replace("'B'", "'C'"),
        EXCLUSION.replace(PRED, NEGATED),
        EXCLUSION.replace(PRED, PRED + " /* A */"),
        EXCLUSION.replace("col_val", "col_val + col_b"),
        EXCLUSION + " + 1",
        EXCLUSION + " -- A",
    ],
)
def test_changed_exclusion_fails_even_with_complete_fallback(note):
    assert not accepted(NEGATED, [note, CONTRIBUTION])


@pytest.mark.parametrize("operand", ["col_b", "col_val /* A */", "t.*", "col_val + col_b"])
def test_then_requires_exact_uncommented_column(operand):
    note = EXCLUSION if operand == "col_b" else EXCLUSION.replace("col_val", operand)
    assert not prove_case_complementary_prose(
        note,
        sqlglot.parse_one(PRED, read="doris"),
        sqlglot.parse_one(operand, read="doris"),
        "0",
        agg_kind="SUM",
    )


@pytest.mark.parametrize("note", [EXPLICIT, CONTRIBUTION])
@pytest.mark.parametrize("suffix", [" /* A */", " -- A", ";", " + 1"])
def test_fallback_rejects_comments_and_trailing_tokens(note, suffix):
    assert proof(note + suffix, predicate=NEGATED) is None


@pytest.mark.parametrize(
    "note",
    [
        EXCLUSION,
        EXCLUSION.replace("不按 col_val 计入", "不按col_val计入"),
        EXCLUSION.replace("col_val", "`col x`"),
        EXCLUSION.replace("col_val", "t.`col x`"),
        EXPLICIT,
        "CASE 条件不为真时，ELSE\n0",
        "CASE 条件不为真时，ELSE\r\n0",
        CONTRIBUTION,
    ],
)
def test_multi_when_cannot_bind_a_single_branch_note(note):
    source = f"SUM(CASE WHEN {NEGATED} THEN col_val WHEN col_b = 1 THEN col_b ELSE 0 END)"
    claim = SemanticClaimView(
        "formula", source, conditions=(NEGATED,), exceptions=(note,), formula=source
    )
    assert _conditional_view(source, claim).drift
    assert not accepted(NEGATED, [note], extra=" WHEN col_b = 1 THEN col_b")


@pytest.mark.parametrize(
    "predicate",
    [
        "col_type = '的记录不按 col_val 计入'",
        'col_type = "的记录不按 col_val 计入"',
        'col_flag = "条件甲时不计入项乙"',
    ],
)
def test_multi_when_preserves_sql_literal_containing_exclusion_words(predicate):
    source = f"SUM(CASE WHEN {predicate} THEN col_val WHEN col_b = 1 THEN col_b ELSE 0 END)"
    claim = SemanticClaimView("formula", source, conditions=(predicate,), formula=source)
    assert not _conditional_view(source, claim).drift
    then_fragment = f"{predicate} THEN col_val"
    claim_then = SemanticClaimView(
        "formula", source, conditions=(then_fragment,), formula=source
    )
    assert not _conditional_view(source, claim_then).drift


@pytest.mark.parametrize("note", [EXPLICIT, CONTRIBUTION])
def test_native_projection_blocks_case_wording_without_opt_in(note):
    sql = f"SUM(CASE WHEN {NEGATED} THEN col_z ELSE 0 END)"
    plan = build_native_plan(sql=sql, conditions=(NEGATED,), exceptions=(note,), grain=False)
    assert not plan.docs
    assert {b["code"] if isinstance(b, dict) else b.code for b in plan.review_blockers} == {
        "PUBLIC_TEXT_UNSAFE"
    }
    avg_plan = build_native_plan(
        sql=sql.replace("SUM(", "AVG(").replace("col_z", "col_b"),
        conditions=(NEGATED,),
        exceptions=(EXPLICIT,),
        grain=True,
    )
    assert not avg_plan.docs
    assert {b["code"] if isinstance(b, dict) else b.code for b in avg_plan.review_blockers} == {
        "PUBLIC_TEXT_UNSAFE"
    }


def test_named_column_still_requires_explicit_opt_in():
    assert proof(NAMED, predicate=PRED) is None
    assert proof(NAMED, predicate=PRED, allow_named_column=True) == "complete"
