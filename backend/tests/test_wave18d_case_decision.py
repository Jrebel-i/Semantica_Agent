"""Synthetic CASE decisions. check() also reconstructs both audit rounds with _proof()."""

import pytest
from test_wave12_validator_fixes import check

from semantica_agent.modules.distillation.evidence_identity import Rule
from semantica_agent.modules.distillation.native_plan import _public_formula_annotations
from semantica_agent.modules.distillation.semantic_decision import (
    _conditional,
    _fallback_annotation,
)

POSITIVE = "col_k IN ('X', 'Y')"
NEGATED = f"NOT {POSITIVE}"
DRIFT = "FORMULA_OR_UNIT_DRIFT"
OMISSION = "EXCEPTION_OMISSION"
PROSE = "条件为假或未知时，取值为 0。"


def formula(predicate, fallback="0", operand="col_v"):
    return f"SUM(CASE WHEN {predicate} THEN {operand} ELSE {fallback} END)"


def verify(
    predicate,
    annotation,
    obligations,
    expected=None,
    *,
    conditions=None,
    source=None,
    candidate=None,
    applies_to=None,
    fallback="0",
):
    source = source or formula(predicate, fallback)
    claim = dict(
        statement_type="formula",
        assertion=candidate or source,
        formula=candidate or source,
        target="甲项",
        business_domain="乙项",
        object="丙项",
        applicable_scope="丁项",
        effective_from=None,
        effective_to=None,
        unit="u",
        precision="p",
        grain="g",
        conditions=[predicate] if conditions is None else conditions,
        exceptions=[] if annotation is None else [annotation],
    )
    check(source, claim, obligations, expected, applies_to=applies_to)
    return claim


@pytest.mark.parametrize(
    "annotation",
    [
        PROSE,
        "某条件为假或未知时取 0",
        "不满足上述条件或为未知时取值为 0",
        "条件不成立或未知时，计为0",
        "col_k为假或未知时取0",
        "为假或未知时记为 0。",
        "否则返回 0",
    ],
)
def test_complete_fallback(annotation):
    claim = verify(
        POSITIVE, annotation, [("CONDITION", POSITIVE, "REQUIRED"), ("EXCEPTION", "0", "REQUIRED")]
    )
    public = _public_formula_annotations(Rule(**claim), admitted=True)
    assert public.formula == formula(POSITIVE)
    assert not public.conditions and not public.exceptions


@pytest.mark.parametrize(
    "annotation",
    [
        "条件为假或未知时取1",
        "否则取'0'",
        "否则返回 NULL",
        "条件为假时取0",
        "条件为未知时取0",
        "条件为真或未知时取0",
        "仅当甲项为假或未知时取0",
        "甲项大于乙项为假或未知时取0",
        "甲项为真时乙项为假或未知时取0",
        "甲项且乙项为假或未知时取0",
        "甲项或乙项不成立或未知时取0",
        "不满足上述条件时取0",
        "否则取0或1",
        "否则取0，甲项为乙项",
        "否则取0;",
        "否则取0/*甲*/",
        "否则取0*/",
        "否则取0--",
        "否则取\u00a00",
        PROSE + "乙项",
    ],
)
def test_unproved_prose_replays_genuine_failure(annotation):
    verify(POSITIVE, annotation, [("CONDITION", POSITIVE, "REQUIRED")], DRIFT)


@pytest.mark.parametrize(
    "annotation",
    [
        "其他条件为假或未知时取0",
        "乙列为假或未知时取0",
        "反向条件为假或未知时取0",
        "限甲条件为假或未知时取0",
        "甲项不成立或未知时，计为0",
    ],
)
def test_unbound_subject_blocks_decision_and_projection(annotation):
    claim = verify(POSITIVE, annotation, [("CONDITION", POSITIVE, "REQUIRED")], DRIFT)
    assert _public_formula_annotations(Rule(**claim), admitted=True) is None
    verify(NEGATED, annotation, [("NEGATION", "'X'", "EXCLUDED")], DRIFT)


@pytest.mark.parametrize("marker", [";", "--", "/*", "*/"])
def test_only_exact_quoted_fallback_can_contain_sql_markers(marker):
    fallback = f"'A{marker}B'"
    annotation = f"ELSE {fallback}"
    obligations = [("CONDITION", POSITIVE, "REQUIRED")]
    verify(POSITIVE, annotation, obligations, fallback=fallback)
    predicate, test, value, *_ = _conditional(formula(POSITIVE, fallback))
    assert _fallback_annotation(annotation, predicate, value, test)
    assert not _fallback_annotation(annotation + marker, predicate, value, test)
    spaced = "'A\u00a0B'"
    assert not _fallback_annotation(f"ELSE {spaced}", predicate, spaced, test)
    assert not _fallback_annotation(f"ELSE {marker}{fallback}", predicate, value, test)


@pytest.mark.parametrize("fallback", ["'X'", "NULL", "-2.5", "col_v", "0 + 1"])
def test_prose_requires_literal_type_and_exact_spelling(fallback):
    predicate, test, value, *_ = _conditional(formula(POSITIVE, fallback))
    assert _fallback_annotation(f"否则取{fallback}", predicate, value, test) == (
        fallback in {"'X'", "NULL", "-2.5"}
    )
    assert not _fallback_annotation("否则取0", predicate, value, test)
    assert not _fallback_annotation(f"否则取{fallback}\u00a0", predicate, value, test)


@pytest.mark.parametrize("predicate", [NEGATED, "col_k NOT IN ('X', 'Y')"])
def test_excluded_members_and_complete_filter(predicate):
    verify(
        predicate,
        "ELSE 0",
        [
            ("NEGATION", "'X'", "EXCLUDED"),
            ("EXCEPTION", "'Y'", "EXCLUDED"),
            ("FILTER", predicate, "EXCLUDED"),
        ],
    )


@pytest.mark.parametrize("kind, target", [("NEGATION", "'X'"), ("FILTER", NEGATED)])
def test_membership_requires_matching_owner(kind, target):
    obligations = [(kind, target, "EXCLUDED")]
    verify(NEGATED, "ELSE 0", obligations, OMISSION, applies_to="col_q")
    for owner in ("col_k", NEGATED, "甲项", "丙项", "甲项的条件", "col_k的条件"):
        verify(NEGATED, "ELSE 0", obligations, applies_to=owner)


@pytest.mark.parametrize(
    "member",
    "NULL TRUE FALSE UNKNOWN AND OR NOT IN IS CASE WHEN THEN ELSE END SELECT FROM WHERE "
    "col_v col_k CoL_V nUlL".split(),
)
def test_ambiguous_members_require_quotes(member):
    predicate = f"NOT col_k IN ('{member}', 'Y')"
    verify(predicate, "ELSE 0", [("NEGATION", member, "EXCLUDED")], OMISSION)
    verify(predicate, "ELSE 0", [("NEGATION", f"'{member}'", "EXCLUDED")])


@pytest.mark.parametrize("annotation", ["FALSE -> 0", "UNKNOWN -> 0"])
def test_one_sided_fallback_cannot_prove_membership(annotation):
    verify(NEGATED, annotation, [("NEGATION", "'X'", "EXCLUDED")], OMISSION)


@pytest.mark.parametrize(
    "annotation",
    [
        "FALSE 或 UNKNOWN -> 0",
        "UNKNOWN 或 FALSE -> 0",
        "FALSE/UNKNOWN -> 0",
        "条件不为真时，取0（ELSE 0）",
    ],
)
def test_complete_outcomes_prove_membership(annotation):
    verify(NEGATED, annotation, [("NEGATION", "'X'", "EXCLUDED")])


@pytest.mark.parametrize("member", ["X", "Y", "'X'", "'Y'"])
def test_individual_exclusion_with_prose_fallback(member):
    verify(NEGATED, PROSE, [("NEGATION", member, "EXCLUDED")])


@pytest.mark.parametrize("target", ["'X', 'Y'", "('X','Y')", NEGATED])
def test_complete_set_preserves_nonzero_quantity(target):
    verify(NEGATED, "ELSE 7", [("FILTER", target, "EXCLUDED")], fallback="7")


@pytest.mark.parametrize(
    "target",
    [
        "'Z'",
        "Z",
        "'x'",
        "'XY'",
        "'X', 'Z'",
        "('X', 'Y', 'Z')",
        "col_k",
        "col_v",
        "NOT col_q IN ('X', 'Y')",
        NEGATED + " AND col_v > 0",
    ],
)
def test_unproved_target_replays_omission(target):
    verify(NEGATED, "ELSE 0", [("FILTER", target, "EXCLUDED")], OMISSION)


@pytest.mark.parametrize(
    "predicate", [POSITIVE, "col_k != 'X'", "NOT col_k IN ('X', col_v)", NEGATED + " AND col_v > 1"]
)
def test_only_negated_literal_membership_supplies_exclusions(predicate):
    verify(predicate, "ELSE 0", [("NEGATION", "'X'", "EXCLUDED")], OMISSION)


@pytest.mark.parametrize(
    "changed",
    [POSITIVE, NEGATED.replace("'Y'", "'Z'"), "NOT col_k IN ('X')", NEGATED + " AND col_q = 1"],
)
def test_changed_condition_or_formula_replays_drift(changed):
    obligations = [("NEGATION", "'X'", "EXCLUDED")]
    verify(NEGATED, "ELSE 0", obligations, DRIFT, conditions=[changed])
    verify(NEGATED, "ELSE 0", obligations, DRIFT, candidate=formula(changed))


def test_prose_cannot_repair_changed_formula():
    verify(
        POSITIVE,
        PROSE,
        [("FORMULA", formula(POSITIVE), "REQUIRED")],
        DRIFT,
        candidate=formula(POSITIVE, "1"),
    )


@pytest.mark.parametrize("annotation", [PROSE, "ELSE 0"])
@pytest.mark.parametrize("predicate", [POSITIVE, NEGATED])
@pytest.mark.parametrize("suffix", [" WHEN col_q THEN col_w ELSE 0", ""])
def test_unsupported_case_rejects_unproved_fallback(annotation, predicate, suffix):
    source = f"SUM(CASE WHEN {predicate} THEN col_v{suffix} END)"
    obligation = (
        ("NEGATION", "'X'", "EXCLUDED")
        if predicate == NEGATED
        else ("CONDITION", predicate, "REQUIRED")
    )
    verify(predicate, annotation, [obligation], DRIFT, source=source)


def test_multi_branch_without_fallback_annotation_remains_valid():
    source = formula(POSITIVE, operand="col_v WHEN col_q THEN col_w")
    verify(POSITIVE, None, [("FORMULA", source, "REQUIRED")], source=source)


def test_missing_or_ambiguous_evidence_does_not_supply_members():
    obligations = [("NEGATION", "'X'", "EXCLUDED")]
    verify(NEGATED, None, obligations, OMISSION)
    verify(NEGATED, "ELSE 0", obligations, OMISSION, conditions=[])
    verify(
        NEGATED,
        "ELSE 0",
        obligations,
        OMISSION,
        source=formula(NEGATED, operand="NULLIF(col_v, 0)"),
    )
    verify(NEGATED, "ELSE 1", obligations, DRIFT)


def test_fallback_does_not_cover_unrelated_quantity():
    verify(
        NEGATED,
        "ELSE NULL",
        [("FILTER", "('X', 'Y')", "EXCLUDED")],
        DRIFT,
        source=formula(NEGATED, fallback="NULL", operand="col_v + 7"),
    )


def test_exclusion_view_does_not_leak_to_other_obligations():
    verify(
        NEGATED,
        "ELSE 0",
        [("NEGATION", "'X'", "EXCLUDED"), ("CONDITION", "'X'", "EXCLUDED")],
        OMISSION,
    )
    verify(NEGATED, "ELSE 0", [("EXCEPTION", "'X'", "REQUIRED")], OMISSION)


@pytest.mark.parametrize("applies_to", ["甲项的col_q", "col_k的col_q"])
@pytest.mark.parametrize("kind", ["NEGATION", "FILTER", "EXCEPTION"])
def test_compound_owner_with_unrelated_column_is_rejected(applies_to, kind):
    verify(NEGATED, "ELSE 0", [(kind, "'X'", "EXCLUDED")], OMISSION, applies_to=applies_to)


@pytest.mark.parametrize("kw", ["CURRENT_DATE", "JOIN", "LIKE", "BETWEEN", "UNION", "ORDER"])
def test_sql_token_keywords_cannot_match_string_members_unquoted(kw):
    predicate = f"NOT col_k IN ('{kw}', 'Y')"
    verify(predicate, "ELSE 0", [("NEGATION", kw, "EXCLUDED")], OMISSION)
    verify(predicate, "ELSE 0", [("NEGATION", f"'{kw}'", "EXCLUDED")])


@pytest.mark.parametrize(
    "source,annotation,in_conditions",
    [
        ("SUM(CASE WHEN col_k IN ('X', 'Y') THEN col_v END)", "条件为假时取0", False),
        ("SUM(CASE WHEN col_k IN ('X', 'Y') THEN col_v END)", "ELSE 0", True),
        ("SUM(CASE col_k WHEN 'X' THEN col_v END)", PROSE, False),
    ],
)
def test_unsupported_case_variants_reject_fallback_annotations(source, annotation, in_conditions):
    conds = [POSITIVE, annotation] if in_conditions else [POSITIVE]
    exc = None if in_conditions else annotation
    verify(
        POSITIVE,
        exc,
        [("CONDITION", POSITIVE, "REQUIRED")],
        DRIFT,
        source=source,
        conditions=conds,
    )


@pytest.mark.parametrize("fallback", ["COALESCE(v, 'A;B')", "'O\\'Brien;Ltd'"])
def test_exact_quoted_and_compound_fallbacks_with_semicolons_survive(fallback):
    verify(POSITIVE, f"ELSE {fallback}", [("CONDITION", POSITIVE, "REQUIRED")], fallback=fallback)
