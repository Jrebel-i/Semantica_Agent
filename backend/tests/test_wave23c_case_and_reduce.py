"""Synthetic CASE proofs and three-reviewer comparison requests."""

from collections import Counter
from itertools import combinations

import pytest
from test_wave19d_stage2_decision import evaluate, proof, rule
from test_wave19g_native_projection import build as build_native_plan
from test_wave_f_reduce_and_preview import Journal

from semantica_agent.modules.distillation import semantic_reduce as reducer
from semantica_agent.modules.distillation.business_formula import (
    FormulaClass,
    analyze_business_formula,
)
from semantica_agent.modules.distillation.evidence_identity import Rule, semantic_fingerprint

PRED = "col_type IN ('A', 'B')"
IN_NOTE = "col_type 的 IN 判定未为真时，该行以 0 计入求和。"
WHEN_NOTE = "WHEN 条件未判为真时，单行贡献为 0（ELSE 0）"


def formula_claim(source, predicate, note):
    return rule(source, "formula", target="指标甲", conditions=[predicate], exceptions=[note])


@pytest.mark.parametrize("note", [IN_NOTE, WHEN_NOTE])
def test_exact_sum_survives_stage_two(note):
    source = f"SUM(CASE WHEN {PRED} THEN col_val ELSE 0 END)"
    claim = formula_claim(source, PRED, note)
    assert analyze_business_formula(Rule(**claim)).kind == FormulaClass.PHYSICAL_SQL
    result, _ = evaluate(source, [claim], value="0")
    assert "s" in result.accepted_source_ids


@pytest.mark.parametrize("trigger", ["未为真", "未判为真", "不为真"])
@pytest.mark.parametrize("action", ["以 0 计入求和", "按 0 计入求和", "该行以 0 计入求和"])
def test_in_non_true_includes_unknown(trigger, action):
    note = f"col_type 的 IN 判定{trigger}时，{action}"
    assert proof(note, predicate=PRED, allow_named_column=True) == "complete"
    assert proof(note, predicate=PRED) is None


@pytest.mark.parametrize("grain", [False, True])
def test_unpinned_named_in_remains_blocked_in_native_projection(grain):
    source = "SUM(CASE WHEN col_z IN ('V1', 'V2') THEN col_b ELSE 0 END)"
    plan = build_native_plan(
        sql=source,
        conditions=("col_z IN ('V1', 'V2')",),
        exceptions=("col_z 的 IN 判定未为真时，该行以 0 计入求和。",),
        grain=grain,
    )
    assert not plan.docs
    codes = {b["code"] if isinstance(b, dict) else b.code for b in plan.review_blockers}
    assert codes == {"PUBLIC_TEXT_UNSAFE"}


@pytest.mark.parametrize("grain", [False, True])
def test_pinned_named_in_settles_in_native_projection(grain):
    source = "SUM(CASE WHEN col_a IN ('V1', 'V2') THEN col_b ELSE 0 END)"
    plan = build_native_plan(
        sql=source,
        conditions=("col_a IN ('V1', 'V2')",),
        exceptions=("col_a 的 IN 判定未为真时，该行以 0 计入求和。",),
        grain=grain,
    )
    assert not plan.review_blockers
    assert plan.claims[0].destination == ("metric" if grain else "pending_metrics")


@pytest.mark.parametrize("trigger", ["未为真", "未判为真", "不为真"])
@pytest.mark.parametrize("suffix", ["", "（ELSE 0）", "(ELSE 0)"])
def test_single_when_names_the_whole_test(trigger, suffix):
    note = f"WHEN 条件{trigger}时，单行贡献为 0{suffix}"
    assert proof(note, predicate="col_type = 'A'") == "complete"
    assert proof(note, predicate=f"NOT {PRED}") == "complete"


@pytest.mark.parametrize("note", [IN_NOTE, WHEN_NOTE])
@pytest.mark.parametrize("kind", [None, "AVG", "COUNT", "MIN", "MAX"])
def test_row_contribution_requires_sum(note, kind):
    assert proof(note, predicate=PRED, agg_kind=kind, allow_named_column=True) is None


@pytest.mark.parametrize("note", [IN_NOTE, WHEN_NOTE])
def test_exact_numeric_literal(note):
    decimal = note.replace("0", "-2.5")
    assert proof(decimal, predicate=PRED, fallback="-2.5", allow_named_column=True) == "complete"
    for value in ("1", "'0'", "NULL"):
        assert proof(note, predicate=PRED, fallback=value, allow_named_column=True) is None
    for value in ("'0'", "NULL"):
        assert (
            proof(note.replace("0", value), predicate=PRED, fallback=value, allow_named_column=True)
            is None
        )


@pytest.mark.parametrize(
    "predicate",
    [
        "col_type = 'A'",
        f"NOT {PRED}",
        f"{PRED} AND col_b = 1",
        f"a.{PRED}",
        PRED.replace("col_type", "col_other"),
        PRED.replace("col_type", "ABS(col_type)"),
    ],
)
def test_named_in_requires_exact_positive_column_predicate(predicate):
    assert proof(IN_NOTE, predicate=predicate, allow_named_column=True) is None


@pytest.mark.parametrize(
    "note",
    [
        IN_NOTE.replace("IN", "="),
        IN_NOTE.replace("未为真", "为真"),
        IN_NOTE.replace("未为真", "为假"),
        WHEN_NOTE.replace("未判为真", "为真"),
        WHEN_NOTE.replace("ELSE 0", "ELSE 1"),
        WHEN_NOTE.replace("为 0", "为 1"),
        WHEN_NOTE.replace("ELSE 0", "ELSE '0'"),
        WHEN_NOTE + " -- A",
    ],
)
def test_changed_annotation_is_rejected(note):
    assert proof(note, predicate=PRED, allow_named_column=True) is None


@pytest.mark.parametrize(
    "predicate,reversed_condition,note",
    [
        (PRED, "col_type NOT IN ('A', 'B')", IN_NOTE),
        (PRED, "col_type NOT IN ('A', 'B')", WHEN_NOTE),
        ("col_type = 'A'", "col_type != 'A'", WHEN_NOTE),
        ("col_type != 'A'", "col_type = 'A'", WHEN_NOTE),
    ],
)
def test_reversed_condition_is_rejected_in_stage_two(predicate, reversed_condition, note):
    source = f"SUM(CASE WHEN {predicate} THEN col_val ELSE 0 END)"
    claim = formula_claim(source, reversed_condition, note)
    result, _ = evaluate(source, [claim], value="0")
    assert "s" not in result.accepted_source_ids
    assert result.defects_by_source["s"]


@pytest.mark.parametrize("note", [IN_NOTE, WHEN_NOTE])
def test_multi_when_cannot_bind_annotation(note):
    source = f"SUM(CASE WHEN {PRED} THEN col_val WHEN col_b = 1 THEN col_c ELSE 0 END)"
    result, _ = evaluate(source, [formula_claim(source, PRED, note)], value="0")
    assert "FORMULA_OR_UNIT_DRIFT" in {d.code for d in result.defects_by_source["s"]}


@pytest.mark.parametrize(
    "predicate,inverse",
    [(PRED, "col_type NOT IN ('A', 'B')"), ("col_type = 'A'", "col_type != 'A'")],
)
def test_false_only_does_not_prove_unknown(predicate, inverse):
    assert proof(inverse, predicate=predicate) != "complete"
    assert proof("FALSE -> 0", predicate=predicate) == "partial"


def restriction(text, *conditions, exceptions=()):
    return Rule(**rule(text, "filter", conditions=list(conditions), exceptions=list(exceptions)))


def test_comparison_preserves_inheritance_examples_mandatory_filters_and_origins():
    inherited = restriction("继承上级约束", "继承上级约束")
    example = restriction("示例甲", "col_a >= 2", "仅示例", exceptions=["col_b = 'A'"])
    required = restriction("约束甲", "col_a >= 2", "必须满足")
    rules = {"a": [inherited], "b": [example], "c": [required], "d": [example]}
    journal = Journal()
    texts = {key: item.assertion for key, (item,) in rules.items()}
    reps, blocked = reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    assert not blocked
    assert reducer.REDUCER_REVISION == "reduce-tile-v4"
    assert reps == {semantic_fingerprint(r): r for r in (inherited, example, required)}
    assert [role for role, _, _ in journal.requests] == ["primary", "verifier_1", "verifier_2"]
    for _, _, payload in journal.requests:
        expected_pairs = Counter(combinations(sorted(reps), 2))
        assert Counter(tuple(pair) for pair in payload["pairs"]) == expected_pairs
        assert payload["source_ids"][semantic_fingerprint(example)] == ["b", "d"]
        assert payload["comparison_context"]["inherited_constraint_indices"] == [
            sorted(reps).index(semantic_fingerprint(inherited))
        ]
        assert payload["rules"] == {
            key: r.model_dump(exclude={"display_label"}) for key, r in reps.items()
        }


def test_overlapping_formula_restrictions_keep_explicit_conditions():
    formula = "SUM(col_val)"
    rules = [
        Rule(**rule(formula, "formula", conditions=[c], exceptions=[]))
        for c in ("col_a >= 1", "col_a >= 2")
    ]
    journal = Journal()
    reps, blocked = reducer.reduce_rules_v2({"a": rules}, journal=journal)
    assert not blocked and len(reps) == 2
    assert len(journal.requests) == 3
    for _, _, payload in journal.requests:
        for r in rules:
            sent = payload["rules"][semantic_fingerprint(r)]
            assert sent["formula"] == formula and sent["conditions"] == r.conditions


@pytest.mark.parametrize("dissent", ["primary", "verifier_1", "verifier_2", None])
def test_unresolved_inheritance_blocks_all_affected_sources_even_with_two_agreements(dissent):
    inherited = restriction("继承外层条件", "继承外层条件")
    example = restriction("示例甲", "col_a = 'A'", "仅示例")
    other = restriction("约束乙", "col_b > 1")
    pair = {semantic_fingerprint(inherited), semantic_fingerprint(example)}
    journal = Journal()
    journal.verdict = lambda a, b, role: (
        "INSUFFICIENT_EVIDENCE"
        if {a, b} == pair and (dissent is None or role == dissent)
        else "COMPLEMENTARY"
    )
    _, blocked = reducer.reduce_rules_v2(
        {"a": [inherited], "b": [example], "c": [example], "d": [other]}, journal=journal
    )
    assert blocked == dict.fromkeys("abc", reducer._REVIEW)


def test_missing_audit_cannot_complete_comparison():
    journal = Journal()
    journal.run_calls_parallel = lambda specs: [journal.run_call(**specs[0])]
    rules = {"a": [restriction("继承外层条件")], "b": [restriction("示例甲", "col_a = 'A'")]}
    with pytest.raises(reducer.ReducerProtocolError):
        reducer.reduce_rules_v2(rules, journal=journal)


def test_contradiction_propagates_to_every_origin():
    left = restriction("必须满足甲", "col_a = 'A'")
    right = restriction("必须排除甲", "col_a != 'A'")
    journal = Journal()
    journal.verdict = lambda a, b, role: "CONTRADICTORY"
    _, blocked = reducer.reduce_rules_v2({"a": [left], "b": [right], "c": [left]}, journal=journal)
    assert len(journal.requests) == 3
    assert blocked == dict.fromkeys("abc", reducer._CONFLICT)
