"""Synthetic CASE proofs and Stage 2 decisions."""

import pytest
from test_wave19d_stage2_decision import evaluate, rule

from semantica_agent.modules.distillation.semantic_decision import (
    _conditional_view,
    prove_case_fallback,
)
from semantica_agent.semantic_audit.binding import SemanticClaimView
from semantica_agent.semantic_audit.case_proof import (
    parse_case_spec,
    parse_condition_case_branch,
    prove_case_exception_coverage,
    prove_case_fallback_prose,
)

PRED = "col_a IN ('VAL_A', 'VAL_B')"
NEGATED = f"NOT {PRED}"
TAKE = f"{NEGATED} 时计入 col_b"
EXPLICIT_SUM = f"当 {PRED} 未判定为真时，该行按 0 计入求和。"
ROW_SUM = "CASE 条件未判定为真时逐行贡献为 0"
CLARIFIED_SUM = "CASE 条件未判定为真时，包括条件为假或未知时，逐行贡献为 0"
BRANCH = f"WHEN {NEGATED} THEN col_b ELSE 0"
NOTE = "col_a 不在指定集合内或为 NULL 时，未进入 CASE 的 THEN 分支，该行以 0 计入 SUM。"


def formula(predicate):
    return f"SUM(CASE WHEN {predicate} THEN col_b ELSE 0 END)"


def decide(
    predicate,
    condition,
    exception,
    *,
    source=None,
    obligation_kind="EXCEPTION",
    extra_conditions=(),
    candidate=None,
    value="0",
):
    source = source or formula(predicate)
    claim = rule(
        candidate or source,
        "formula",
        target="指标甲",
        conditions=[condition, *extra_conditions],
        exceptions=[exception] if exception is not None else [],
    )
    result, _ = evaluate(source, [claim], value=value, obligation_kind=obligation_kind)
    return result


@pytest.mark.parametrize(
    "predicate,condition,exception",
    [
        (PRED, PRED, NOTE),
        (PRED, PRED, EXPLICIT_SUM),
        (NEGATED, TAKE, "ELSE 0"),
        (NEGATED, NEGATED, ROW_SUM),
        (NEGATED, NEGATED, CLARIFIED_SUM),
        (NEGATED, BRANCH, PRED),
        (PRED, BRANCH.replace(NEGATED, PRED), NEGATED),
        (NEGATED, NEGATED, f"{PRED} OR col_a IS NULL"),
        (NEGATED, "col_a NOT IN ('VAL_B', 'VAL_A')", f"{PRED} OR col_a IS NULL"),
    ],
)
def test_complete_fallback_clears_both_defects(predicate, condition, exception):
    result = decide(predicate, condition, exception)
    assert not {d.code for d in result.defects_by_source["s"]} & {
        "FORMULA_OR_UNIT_DRIFT",
        "NEGATION_INVERSION",
    }
    assert "s" in result.accepted_source_ids


@pytest.mark.parametrize(
    "note",
    [
        NOTE,
        "col_a NOT IN ('VAL_A', 'VAL_B') 或为 NULL 时，按 0 计入 SUM",
        "col_a 不在指定集合内（含 NULL）以 0 计入",
    ],
)
def test_complete_prose(note):
    spec = parse_case_spec(formula(PRED))
    assert prove_case_fallback_prose(spec, note)
    assert prove_case_exception_coverage(spec, note, condition_has_explicit_else=False)


@pytest.mark.parametrize(
    "note",
    [
        "其余情况（含 NULL）以 0 计入",
        *[NOTE.replace(" 0 ", f"{space}0 ") for space in ("\v", "\f", "\r", "\u00a0")],
        NOTE.replace(" 0 ", " 1 "),
        NOTE.replace(" 0 ", " NULL "),
        "col_a 不在指定集合内时以 0 计入",
        NOTE.replace("col_a", "col_c"),
        NOTE.replace("不在", "在"),
        NOTE.replace("SUM", "AVG"),
        NOTE + "另加 col_c。",
        NOTE.replace("该行", "col_c 该行"),
        "col_a NOT IN ('VAL_A') 或为 NULL 时，按 0 计入 SUM",
    ],
)
def test_invalid_prose(note):
    spec = parse_case_spec(formula(PRED))
    assert not prove_case_fallback_prose(spec, note)
    assert not prove_case_exception_coverage(spec, note, condition_has_explicit_else=True)
    assert "s" not in decide(PRED, PRED, note).accepted_source_ids


@pytest.mark.parametrize("explicit", [True, False])
def test_only_authenticated_explicit_else_covers_unknown(explicit):
    spec = parse_case_spec(formula(NEGATED))
    branch = parse_condition_case_branch(
        BRANCH if explicit else BRANCH.removesuffix(" ELSE 0"), default_else=spec.else_expr
    )
    assert branch.matches(spec)
    assert branch.explicit_else is explicit
    assert (
        prove_case_exception_coverage(spec, PRED, condition_has_explicit_else=branch.explicit_else)
        is explicit
    )


@pytest.mark.parametrize(
    "condition",
    [
        BRANCH.replace("col_b", "col_b AT TIME ZONE 'UTC'"),
        BRANCH + " AT TIME ZONE 'UTC'",
        BRANCH.replace(" THEN ", " "),
        *[BRANCH.replace("col_b", value) for value in ("?", "()", "fn_a()")],
        BRANCH + " ELSE 1",
        BRANCH + " ELSE 0",
        BRANCH.replace("ELSE 0", "ELSE 1"),
        BRANCH + " /* col_c */",
        BRANCH + ";",
        BRANCH.replace("THEN", "THEN col_b WHEN col_c = 1 THEN"),
    ],
)
def test_invalid_condition(condition):
    assert parse_condition_case_branch(condition, default_else="0") is None
    assert "s" not in decide(NEGATED, condition, PRED).accepted_source_ids


@pytest.mark.parametrize(
    "condition",
    [
        BRANCH.replace("col_b", "col_c"),
        BRANCH.replace("col_a", "col_c"),
        BRANCH.replace("NOT ", ""),
        BRANCH.replace("VAL_B", "VAL_C"),
    ],
)
def test_condition_must_match_source(condition):
    branch = parse_condition_case_branch(condition)
    assert not branch.matches(parse_case_spec(formula(NEGATED)))
    assert "s" not in decide(NEGATED, condition, PRED).accepted_source_ids


@pytest.mark.parametrize(
    "exception",
    [
        PRED.replace("'VAL_B'", "'VAL_B', 'VAL_C'"),
        "col_a IN ('VAL_A')",
        PRED.replace("col_a", "col_c"),
        NEGATED,
        f"{PRED} OR col_a AT TIME ZONE 'UTC' IS NULL",
        f"{PRED} OR col_c IS NULL",
        f"{PRED} OR col_a IS NOT NULL",
        f"{PRED} OR col_a IS NULL OR col_c = 1",
        f"{PRED} /* col_c */",
        f"{PRED};",
    ],
)
def test_complement_is_exact_even_with_else(exception):
    spec = parse_case_spec(formula(NEGATED))
    assert not prove_case_exception_coverage(spec, exception, condition_has_explicit_else=True)
    assert_drift(decide(NEGATED, BRANCH, exception))
    assert_drift(decide(NEGATED, NEGATED, exception))


@pytest.mark.parametrize(
    "predicate,inverse",
    [
        (NEGATED, PRED),
        (PRED, NEGATED),
        ("col_a = 'VAL_A'", "col_a != 'VAL_A'"),
        ("col_a <> 'VAL_A'", "col_a = 'VAL_A'"),
    ],
)
def test_false_and_unknown_are_independent(predicate, inverse):
    spec = parse_case_spec(formula(predicate))
    assert not prove_case_exception_coverage(spec, inverse, condition_has_explicit_else=False)
    assert prove_case_exception_coverage(spec, inverse, condition_has_explicit_else=True)
    assert prove_case_exception_coverage(
        spec, f"({inverse}) OR col_a IS NULL", condition_has_explicit_else=False
    )


def assert_drift(result):
    assert "FORMULA_OR_UNIT_DRIFT" in {d.code for d in result.defects_by_source["s"]}
    assert "s" not in result.accepted_source_ids


@pytest.mark.parametrize("kind", ["FACT", "FORMULA", "CONDITION", "EXCEPTION"])
@pytest.mark.parametrize("predicate,inverse", [(PRED, NEGATED), (NEGATED, PRED)])
def test_complement_alone_does_not_discharge_else(kind, predicate, inverse):
    assert_drift(decide(predicate, predicate, inverse, obligation_kind=kind))


def test_paired_sum_exclusion_covers_false_and_unknown():
    result = decide(
        NEGATED, TAKE, f"{PRED} 时不计入 col_b；{CLARIFIED_SUM}", extra_conditions=(ROW_SUM,)
    )
    assert "s" in result.accepted_source_ids
    assert not {d.code for d in result.defects_by_source["s"]} & {
        "FORMULA_OR_UNIT_DRIFT",
        "NEGATION_INVERSION",
    }


@pytest.mark.parametrize("allow,expected", [(False, None), (True, "complete")])
def test_case_row_sum_requires_opt_in(allow, expected):
    test = parse_case_spec(formula(NEGATED)).predicate
    proof = prove_case_fallback(
        ROW_SUM, NEGATED, "0", test, agg_kind="SUM", allow_case_wording=allow
    )
    assert proof == expected


@pytest.mark.parametrize(
    "predicate,condition,exception",
    [(PRED, PRED, EXPLICIT_SUM), (NEGATED, TAKE, "ELSE 0"), (NEGATED, NEGATED, ROW_SUM)],
)
@pytest.mark.parametrize("aggregate", ["AVG", "COUNT", "MIN", "MAX", None])
def test_sum_wording_requires_sum(predicate, condition, exception, aggregate):
    sql = formula(predicate)
    source = sql.replace("SUM", aggregate) if aggregate else sql[4:-1]
    assert_drift(decide(predicate, condition, exception, source=source))


@pytest.mark.parametrize(
    "predicate,condition,exception",
    [(PRED, PRED, EXPLICIT_SUM), (NEGATED, TAKE, PRED), (NEGATED, NEGATED, ROW_SUM)],
)
def test_sum_wording_requires_one_when(predicate, condition, exception):
    source = formula(predicate).replace("ELSE", "WHEN col_c = 1 THEN col_b ELSE")
    assert_drift(decide(predicate, condition, exception, source=source))


@pytest.mark.parametrize(
    "condition",
    [
        TAKE.replace(NEGATED, PRED),
        TAKE.replace("col_b", "col_c"),
        TAKE.replace("col_a", "col_c"),
        TAKE.replace("VAL_B", "VAL_C"),
        TAKE + " /* col_c */",
        TAKE + ";",
    ],
)
def test_sum_take_requires_exact_when_and_then(condition):
    assert_drift(decide(NEGATED, condition, "ELSE 0"))


def test_sum_take_does_not_prove_unknown():
    assert_drift(decide(NEGATED, TAKE, PRED))


@pytest.mark.parametrize(
    "predicate,condition,exception",
    [(PRED, PRED, EXPLICIT_SUM), (NEGATED, TAKE, "ELSE 0"), (NEGATED, NEGATED, ROW_SUM)],
)
def test_sum_wording_accepts_matching_nonzero_numeric_else(predicate, condition, exception):
    source = formula(predicate).replace("ELSE 0", "ELSE 5")
    result = decide(
        predicate,
        condition,
        exception.replace("0", "5"),
        source=source,
        value="5",
    )
    assert "s" in result.accepted_source_ids


@pytest.mark.parametrize(
    "predicate,condition,exception,fallback",
    [
        (PRED, PRED, EXPLICIT_SUM.replace("0", "'0'"), "'0'"),
        (PRED, PRED, EXPLICIT_SUM.replace("0", "NULL"), "NULL"),
        (NEGATED, NEGATED, ROW_SUM.replace("0", "'0'"), "'0'"),
        (NEGATED, NEGATED, ROW_SUM.replace("0", "NULL"), "NULL"),
        (NEGATED, TAKE, "ELSE '0'", "'0'"),
        (NEGATED, TAKE, "ELSE NULL", "NULL"),
    ],
)
def test_sum_action_rejects_matching_nonnumeric_else(predicate, condition, exception, fallback):
    source = formula(predicate).replace("ELSE 0", f"ELSE {fallback}")
    assert_drift(decide(predicate, condition, exception, source=source, value=fallback))


@pytest.mark.parametrize("predicate,note", [(PRED, EXPLICIT_SUM), (NEGATED, ROW_SUM)])
@pytest.mark.parametrize("fallback", ["1", "'0'", "NULL"])
def test_sum_action_requires_matching_numeric_else(predicate, note, fallback):
    source = formula(predicate).replace("ELSE 0", f"ELSE {fallback}")
    assert_drift(decide(predicate, predicate, note, source=source))


@pytest.mark.parametrize(
    "predicate,note",
    [
        (PRED, EXPLICIT_SUM.replace("0", "1")),
        (PRED, EXPLICIT_SUM.replace("VAL_B", "VAL_C")),
        (PRED, EXPLICIT_SUM.replace("col_a", "col_c")),
        (PRED, EXPLICIT_SUM.replace("('VAL_A'", "(,'VAL_A'")),
        (PRED, EXPLICIT_SUM + "另加 col_c。"),
        (PRED, EXPLICIT_SUM.replace(PRED, PRED + " /* col_c */")),
        (NEGATED, ROW_SUM.replace("0", "1")),
        (NEGATED, ROW_SUM + ";"),
        (NEGATED, CLARIFIED_SUM.replace("或未知", "")),
        (NEGATED, CLARIFIED_SUM.replace("假或", "")),
    ],
)
def test_sum_fallback_requires_exact_proof(predicate, note):
    assert_drift(decide(predicate, predicate, note))


@pytest.mark.parametrize("kind", ["FORMULA", "FACT"])
def test_multi_when_rejects_compact_take_without_exceptions(kind):
    source = formula(PRED).replace("ELSE", "WHEN col_c = 1 THEN col_b ELSE")
    assert_drift(
        decide(PRED, f"{PRED} 时计入col_b", None, source=source, obligation_kind=kind)
    )


@pytest.mark.parametrize("verb", ["时取", "时计入"])
def test_quoted_take_verb_inside_literal_does_not_split_predicate(verb):
    predicate = "NOT col_a IN ('VAL_A时计入X', 'VAL_B')"
    result = decide(predicate, f"{predicate} {verb} col_b", "ELSE 0")
    assert "s" in result.accepted_source_ids


def test_take_preserves_adjacent_quoted_literals_and_backtick_operands():
    eq_pred = "col_a = 'VAL_A'"
    assert "s" in decide(eq_pred, f"{eq_pred} 时取 col_b", "ELSE 0").accepted_source_ids
    bt_sql = formula(PRED).replace("col_b", "`col_b`")
    for verb in ("时取", "时计入"):
        res = decide(PRED, f"{PRED} {verb} `col_b`", "ELSE 0", source=bt_sql)
        assert "s" in res.accepted_source_ids
    multi_bt = bt_sql.replace("ELSE", "WHEN col_c = 1 THEN col_d ELSE")
    for kind in ("FACT", "FORMULA"):
        assert_drift(
            decide(PRED, f"{PRED} 时计入`col_b`", None, source=multi_bt, obligation_kind=kind)
        )


@pytest.mark.parametrize(
    "paired",
    [
        f"{PRED} 时不计入 col_b;{ROW_SUM}",
        f"{ROW_SUM};{PRED} 时不计入 col_b",
        f"{PRED} 时不计入 col_b;{CLARIFIED_SUM}",
    ],
)
def test_paired_exception_rejects_ascii_semicolon_for_new_wording(paired):
    assert_drift(decide(NEGATED, TAKE, paired))


@pytest.mark.parametrize("space", ["\v", "\f", "\r", "\u00a0"])
def test_sum_wording_rejects_nonstandard_whitespace(space):
    assert_drift(decide(PRED, PRED, EXPLICIT_SUM.replace(" 0", space + "0")))
    assert_drift(decide(NEGATED, TAKE.replace(" col_b", space + "col_b"), "ELSE 0"))
    assert_drift(decide(NEGATED, NEGATED, ROW_SUM.replace("时", "时" + space)))
    assert_drift(decide(NEGATED, NEGATED, f"{PRED} 时不计入 col_b；{space}{CLARIFIED_SUM}"))
    for predicate, condition, exception in (
        (PRED, PRED, EXPLICIT_SUM),
        (NEGATED, TAKE, "ELSE 0"),
        (NEGATED, NEGATED, ROW_SUM),
    ):
        bad_sql = formula(predicate).replace("ELSE 0", f"ELSE{space}0")
        assert_drift(decide(predicate, condition, exception, source=bad_sql))
    for boundary in (space + TAKE, TAKE + space):
        claim = SemanticClaimView(
            "formula",
            formula(NEGATED),
            (boundary,),
            ("ELSE 0",),
            formula(NEGATED),
            target="指标甲",
        )
        assert _conditional_view(formula(NEGATED), claim).drift


def test_implicit_else_does_not_discharge_unknown():
    assert_drift(decide(NEGATED, BRANCH.removesuffix(" ELSE 0"), PRED))


@pytest.mark.parametrize(
    "predicate,inverse,note", [(PRED, NEGATED, NOTE), (NEGATED, PRED, "ELSE 0")]
)
def test_separate_complete_annotation_covers_unknown(predicate, inverse, note):
    result = decide(predicate, predicate, inverse, extra_conditions=(note,))
    assert "s" in result.accepted_source_ids


@pytest.mark.parametrize(
    "source",
    [
        formula(PRED).replace("ELSE", "WHEN col_a IS NULL THEN col_d ELSE"),
        formula(PRED).replace(" END", ""),
        formula(PRED).replace("ELSE 0", "ELSE 0 ELSE 1"),
        formula(PRED) + " col_x",
        formula(PRED).replace("SUM(", "SUM(DISTINCT "),
        *[
            formula(PRED).replace("col_b", value)
            for value in ("?", "()", "fn_a()", "col_b AT TIME ZONE 'UTC'")
        ],
        formula(PRED).replace(" THEN ", " "),
        formula(PRED).replace(" WHEN ", " "),
        *[formula(PRED).replace("ELSE 0", f"ELSE {value}") for value in ("?", "()", "fn_a()")],
    ],
)
def test_unsupported_source_cannot_authenticate_prose(source):
    assert_drift(decide(PRED, PRED, NOTE, source=source))
    assert parse_case_spec(source) is None


@pytest.mark.parametrize("aggregate", ["AVG", "COUNT"])
def test_changed_aggregate_cannot_authenticate_prose(aggregate):
    changed = formula(PRED).replace("SUM", aggregate)
    assert_drift(decide(PRED, PRED, NOTE, source=changed))
    assert_drift(decide(PRED, PRED, NOTE, candidate=changed))
    assert_drift(decide(PRED, PRED, NOTE, source=changed, candidate=formula(PRED)))


@pytest.mark.parametrize(
    "text",
    [
        formula("col_a IN ('VAL_A', NULL)"),
        formula("col_a IN (col_c)"),
        formula(PRED + " AND col_c = 1"),
        formula(PRED) + " col_c",
        formula(PRED).replace("ELSE", "WHEN col_c = 1 THEN col_b ELSE"),
        formula(PRED).replace("ELSE 0", "ELSE 0 ELSE 1"),
        formula(PRED).replace("SUM(", "SUM(DISTINCT "),
    ],
)
def test_unsupported_case_shape(text):
    assert parse_case_spec(text) is None


@pytest.mark.parametrize("column", ["col_a", "src_a.col_a", "`col_a`"])
@pytest.mark.parametrize("predicate", [PRED, NEGATED])
def test_unqualified_prose_never_proves_a_complement(column, predicate):
    predicate = predicate.replace("col_a", column)
    note = "其余情况（含 NULL）以 0 计入"
    assert not prove_case_fallback_prose(parse_case_spec(formula(predicate)), note)
    assert_drift(decide(predicate, predicate, note))


def test_exact_predicate_only():
    spec = parse_case_spec(formula(NEGATED))
    assert spec.matches_predicate(NEGATED)
    assert spec.matches_predicate("col_a NOT IN ('VAL_B', 'VAL_A')")
    assert not spec.matches_predicate(PRED)
    assert not spec.matches_predicate(NEGATED.replace("VAL_B", "VAL_C"))
    assert not spec.matches_predicate(NEGATED + " OR col_a IS NULL")
    malformed = NEGATED.replace("IN (", "IN (,")
    assert not spec.matches_predicate(malformed)
    assert parse_condition_case_branch(f"WHEN {malformed} THEN col_b ELSE 0") is None
    assert "s" not in decide(NEGATED, BRANCH.replace(NEGATED, malformed), PRED).accepted_source_ids


def test_mutating_returned_ast_cannot_change_proof():
    spec = parse_case_spec(formula(PRED))
    spec.predicate.set("expressions", [])
    assert len(spec.predicate.expressions) == 2
    assert spec == parse_case_spec(formula(PRED))
    assert prove_case_fallback_prose(spec, NOTE)
