"""Wave 6B regression and mutation cases at the deterministic binding boundary."""

import pytest

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.wire import ResolvedEvidence

DRIFT = "FORMULA_OR_UNIT_DRIFT"
INVERTED = "NEGATION_INVERSION"
OMITTED = "CONDITION_OMISSION"


def codes(source, literal, claim, *siblings, kind="CONDITION", polarity="REQUIRED"):
    item = ObligationItem(
        id="o", kind=kind, polarity=polarity, source_span=source, value_or_operator=literal
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, source)
    defects = validate_semantic_binding(item, [claim], evidence, related_claims=(claim, *siblings))
    return [defect.code for defect in defects]


@pytest.mark.parametrize(
    "owner,separator,local,literal",
    [
        (
            "Contains 14 sub-items",
            "; see details. ",
            "For totals only, use this spec without recomputing.",
            "For totals only, use this spec",
        ),
        ("共14个包裹", "；", "仅限本地配送", "本地配送"),
        ("lab.result >= 14.5%", ". ", "Review the sample", "sample"),
        ("容量至少14", "。", "按租户隔离", "隔离"),
    ],
)
def test_sibling_owns_a_separate_numeric_clause(owner, separator, local, literal):
    source = owner + separator + local
    linked = Claim("boundary", local)
    assert codes(source, literal, linked, Claim("definition", owner)) == []
    for broken in (owner.replace("14", "15"), "", "unrelated"):
        assert codes(source, literal, linked, Claim("definition", broken)) == [DRIFT]
    assert codes(source, literal, linked) == [DRIFT]


@pytest.mark.parametrize(
    "source,literal",
    [
        ("review 14; review", "review"),
        ("review; review; count 14", "review"),
        ("count 14; review", None),
        ("count 14; review", "14"),
        ("count 14; review", "count 14"),
        ("count 14; review", "missing"),
        ("count 14.5 review", "review"),
        ("count 14 x.review", "review"),
        ('count 14 "note; review"', "review"),
        ("count 14 (note; review)", "review"),
        ("数量14“note；review”", "review"),
        ("数量14（note。review）", "review"),
    ],
)
def test_unlocated_or_local_numbers_stay_linked(source, literal):
    assert codes(source, literal, Claim("boundary", "review"), Claim("definition", source)) == [
        DRIFT
    ]


@pytest.mark.parametrize("kind", ["FORMULA", "UNIT", "PERIOD"])
def test_specialized_obligations_cannot_borrow(kind):
    claim = Claim("boundary", "review", unit="review")
    assert codes("count 14; review", "review", claim, Claim("definition", "count 14"), kind=kind)


@pytest.mark.parametrize(
    "bad",
    [
        Claim("boundary", "other >= 14%"),
        Claim("boundary", "rate < 14%"),
        Claim("boundary", "rate >= 14"),
        Claim("boundary", "not rate >= 14%"),
        Claim("boundary", "rate >= 14%", unit="kg"),
        Claim("boundary", "rate >= 14%", interval=("2025-02-01", None)),
        Claim("boundary", "", exceptions=("rate >= 14%",)),
        Claim("skip", "rate >= 14%"),
    ],
)
def test_wrong_sibling_cannot_cover_threshold(bad):
    assert codes("rate >= 14%; review", "review", Claim("boundary", "review"), bad) == [DRIFT]


@pytest.mark.parametrize(
    "prefix,condition,consequence",
    [("主营利润扣减", "正常返利业务", "以负数计入"), ("Ward", "urgent samples", "expedite")],
)
def test_definition_needs_the_same_structured_antecedent(prefix, condition, consequence):
    clause = f"{condition}{' ' if condition.isascii() else ''}{consequence}"
    source = f"| Scope | {prefix}; {clause} |"
    claim = Claim("definition", source, conditions=(condition,))
    assert codes(source, consequence, claim) == []
    assert codes(source, consequence, claim, kind="FILTER") == [OMITTED]
    assert codes(source, consequence, claim, polarity="EXCLUDED") == ["EXCEPTION_OMISSION"]
    for conditions in ((), ("",), (prefix,), ("unrelated",)):
        assert codes(source, consequence, Claim("definition", source, conditions)) == [OMITTED]
    for assertion in (
        condition,
        consequence,
        f"{condition}; {consequence}",
        f"{consequence} {condition}",
    ):
        assert codes(source, consequence, Claim("definition", assertion, (condition,))) == [OMITTED]


@pytest.mark.parametrize(
    "replacement",
    ["not expedite", "expedite < 14%", "expedite >= 15%", "expedite >= 14", "expedite previously"],
)
def test_definition_consequence_drift(replacement):
    source = "urgent samples expedite >= 14% currently"
    claim = Claim("definition", f"urgent samples {replacement}", ("urgent samples",))
    assert codes(source, "expedite", claim)


@pytest.mark.parametrize(
    "negative,positive,literal,negator",
    [
        (
            "When X is unsupported, must not allocate or force-join; exclude X from total",
            "and state clearly in output",
            "state clearly",
            "do not ",
        ),
        ("不得转运；排除已退回包裹", "并在清单中明确说明", "明确说明", "不得"),
    ],
)
def test_positive_requirement_in_mixed_exception(negative, positive, literal, negator):
    source = f"{negative}, {positive}."
    claim = Claim("exception", source, exceptions=tuple(negative.split(";")))
    assert codes(source, literal, claim) == []
    assert codes(positive, literal, Claim("exception", positive)) == [INVERTED]
    for assertion, exceptions in [
        (negative, (negative,)),
        (negative, (negative, literal)),
        (source, (negative, positive)),
        (source, (negative, literal)),
        (source.replace(literal, negator + literal), (negative,)),
        (source + " " + negator + literal, (negative,)),
    ]:
        assert codes(source, literal, Claim("exception", assertion, exceptions=exceptions)) == [
            INVERTED
        ]
    for ambiguous in (None, negative, "missing"):
        assert codes(source, ambiguous, claim) == [INVERTED]
    assert codes(source + " " + positive, literal, claim) == [INVERTED]


@pytest.mark.parametrize(
    "source,owner",
    [
        ("count 14; review", "count 14"),
        ("rate >= 14%; review", "rate>=14%"),
        ("rate >= 14%; review", "rate at least 14%"),
        ("登记14人；review", "登记14人"),
    ],
)
def test_local_binding_keeps_direct_and_structured_checks(source, owner):
    sibling = Claim("boundary", owner)
    assert codes(source, "review", Claim("boundary", "review"), sibling) == []
    for bad in ("review 15", "review other >= 14%", "review other < 14%"):
        assert codes(source, "review", Claim("boundary", bad), sibling) == [DRIFT]


def test_sibling_must_keep_the_period_and_the_unit():
    linked = Claim("boundary", "review")
    owner = "currently count 14 kg"
    for bad in ("formerly count 14 kg", "currently count 14 g", "currently count 14"):
        assert codes(f"{owner}; review", "review", linked, Claim("definition", bad)) == [DRIFT]
    assert codes(f"{owner}; review", "review", linked, Claim("definition", owner)) == []


def test_mixed_exception_checks_all_fields_for_stolen_positive_facts():
    source = "exclude pending; rate >= 14%; publish results"
    for claim in (
        Claim("exception", source, exceptions=("rate >= 14%",)),
        Claim("exception", source, conditions=("never publish results",)),
        Claim("exception", "exclude pending; rate >= 14%", conditions=("publish results",)),
    ):
        assert codes(source, "publish results", claim) == [INVERTED]
    assert codes(source, "exclude pending", Claim("exception", source)) == [INVERTED]


def test_literal_cannot_cross_table_cells_to_find_a_condition():
    source = "| Ward | urgent samples expedite |"
    assert codes(source, "expedite", Claim("definition", source, ("Ward",))) == [OMITTED]
    assert (
        codes(
            source, "expedite", Claim("definition", "urgent samples expedite", ("urgent samples",))
        )
        == []
    )
