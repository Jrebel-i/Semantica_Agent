"""Single-branch CASE conditions in live decisions and frozen receipt replay."""

import pytest
from test_wave12_validator_fixes import check

PREDICATE = "k IN ('X', 'Y')"
DRIFT = "FORMULA_OR_UNIT_DRIFT"


@pytest.fixture(params=[PREDICATE, "NOT " + PREDICATE])
def predicate(request):
    return request.param


@pytest.fixture(params=["conditions", "exceptions"])
def placement(request):
    return request.param


def verify(
    predicate,
    placement,
    *,
    annotation="ELSE 0",
    conditions=None,
    exceptions=None,
    value="v",
    expected=None,
    fallback="0",
    candidate=None,
):
    source = f"SUM(CASE WHEN {predicate} THEN v ELSE {fallback} END)"
    if conditions is None:
        conditions = [f"{predicate} THEN v"]
    if exceptions is None:
        exceptions = (
            [PREDICATE] if predicate.startswith("NOT ") and placement == "conditions" else []
        )
    claim = dict(
        statement_type="formula",
        assertion=candidate or source,
        formula=candidate or source,
        target="t",
        business_domain="d",
        object="o",
        applicable_scope="s",
        effective_from=None,
        effective_to=None,
        unit="u",
        precision="p",
        grain="g",
        conditions=list(conditions),
        exceptions=list(exceptions),
    )
    if annotation is not None:
        claim[placement].append(annotation)
    check(source, claim, [("CONDITION", value, "REQUIRED")], expected)


def test_then_operand_preserves_proved_fallback(predicate, placement):
    verify(predicate, placement)


def test_nonzero_fallback_without_complement(predicate, placement):
    verify(
        predicate, placement, fallback="7", annotation="FALSE OR UNKNOWN -> ELSE 7", exceptions=[]
    )


@pytest.mark.parametrize("bad", ["ELSE 1", "ELSE NULL", "ELSE '0'", "TRUE -> ELSE 0"])
def test_wrong_fallback_is_rejected(predicate, placement, bad):
    verify(predicate, placement, annotation=bad, expected="NEGATION_INVERSION")


@pytest.mark.parametrize("mutation", ["operand", "polarity", "drop", "replace"])
def test_wrong_branch_is_rejected(predicate, placement, mutation):
    branch = f"{predicate} THEN v"
    changed = {
        "operand": branch.replace("THEN v", "THEN w"),
        "polarity": branch.removeprefix("NOT ") if branch.startswith("NOT ") else "NOT " + branch,
        "drop": branch.replace(", 'Y'", ""),
        "replace": branch.replace("'Y'", "'Z'"),
    }[mutation]
    verify(predicate, placement, conditions=[changed], expected=DRIFT)
    verify(predicate, placement, candidate=f"SUM(CASE WHEN {changed} ELSE 0 END)", expected=DRIFT)


def test_missing_then_operand_is_not_supplied_by_formula(predicate, placement):
    verify(predicate, placement, conditions=[predicate], expected="CONDITION_OMISSION")


def test_missing_conditions_are_rejected(predicate):
    verify(predicate, "exceptions", conditions=[], expected="CONDITION_OMISSION")
    verify(predicate, "conditions", conditions=[], expected=DRIFT)


def test_extra_constraints_are_rejected(predicate, placement):
    verify(predicate, placement, conditions=[f"{predicate} THEN v", "q"], expected=DRIFT)
    verify(predicate, placement, exceptions=["q"], expected=DRIFT)
    verify(predicate, placement, exceptions=[predicate], expected=DRIFT)


def test_complement_alone_cannot_supply_fallback(predicate):
    inverse = PREDICATE if predicate.startswith("NOT ") else "NOT " + PREDICATE
    verify(predicate, "conditions", annotation=None, exceptions=[inverse], expected=DRIFT)


@pytest.mark.parametrize("value", ["1", "v + 1", "w"])
def test_wrong_obligation_is_rejected(predicate, placement, value):
    verify(predicate, placement, value=value, expected=DRIFT)


@pytest.mark.parametrize("colliding", ["k IN ('v', 'Y')", "prev_v IN ('X', 'Y')"])
def test_missing_then_operand_is_not_masked_by_predicate_substring(predicate, placement, colliding):
    pred = f"NOT {colliding}" if predicate.startswith("NOT ") else colliding
    verify(pred, placement, conditions=[pred], exceptions=[], expected=DRIFT)


@pytest.mark.parametrize(
    ("then_expr", "fallback"),
    [("NULLIF(v, 0)", "0"), ("v + 7.00", "7")],
)
def test_repeated_non_fallback_quantity_is_not_masked(predicate, placement, then_expr, fallback):
    source = f"SUM(CASE WHEN {predicate} THEN {then_expr} ELSE {fallback} END)"
    claim = dict(
        target="m",
        display_label="m",
        business_domain="d",
        object="o",
        applicable_scope="s",
        effective_from=None,
        effective_to=None,
        statement_type="formula",
        assertion=source,
        formula=source,
        unit="u",
        precision="p",
        grain="g",
        conditions=[predicate],
        exceptions=[],
    )
    claim[placement].append(f"ELSE {fallback}")
    check(source, claim, [("CONDITION", "k", "REQUIRED")], DRIFT)

