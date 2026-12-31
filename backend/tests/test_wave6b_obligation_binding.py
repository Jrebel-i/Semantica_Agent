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
        ("共14个节点", "；", "仅限本地处理", "本地处理"),
        ("lab.result >= 14.5%", ". ", "Review the sample", "sample"),
        ("容量至少14", "。", "按组隔离", "隔离"),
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
        ("count 14; review A and review B", "review"),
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


@pytest.mark.parametrize("quantity", ["10kg", "1e3", "2025-01-01"])
def test_local_quantity_cannot_be_dropped(quantity):
    linked = Claim("boundary", "review")
    owner = Claim("definition", "count 14")
    assert codes(f"count 14; review {quantity}", "review", linked, owner) == [DRIFT]


def test_sibling_cannot_replace_the_linked_literal():
    owner = Claim("definition", "count 14")
    linked = Claim("boundary", "unrelated")
    assert codes("count 14; review sample", "review sample", linked, owner) == [DRIFT]
    assert codes("count 14; review A", "review", Claim("boundary", "review B"), owner) == [DRIFT]


def test_round2_regression_guards():
    # B3: contradictory nonnumeric condition on sibling must fail
    contradictory = Claim("definition", "only A rate >= 14%", ("exclude A",))
    review = Claim("boundary", "review")
    assert codes("only A rate >= 14%; review", "review", review, contradictory) == [DRIFT]
    # B7: unrelated numeric clause in definition assertion must not satisfy original count
    bad_def = Claim("definition", "urgent samples expedite; other 14", ("urgent samples",))
    assert codes("urgent samples expedite; count 14", "expedite", bad_def) == [DRIFT]
    # B4: consequence token cannot be supplied as a condition
    conseq_cond = Claim(
        "definition", "urgent samples expedite dispatch", ("urgent samples", "dispatch")
    )
    assert codes("urgent samples expedite dispatch", "expedite", conseq_cond) == [OMITTED]
    # Numeric Markdown path destination must not block label-preserving reference
    ref_ok = Claim("reference", "See Visible Label")
    assert codes("See [Visible Label](./2025/topic.md)", None, ref_ok, kind="REFERENCE") == []
    ref_bad = Claim("reference", "See Policy")
    assert codes("See [2025 Policy](./2025/topic.md)", None, ref_bad, kind="REFERENCE") == [
        "MISSING_OBLIGATION"
    ]


@pytest.mark.parametrize("kind", ["FORMULA", "UNIT", "PERIOD"])
def test_specialized_obligations_cannot_borrow(kind):
    claim = Claim("boundary", "review", unit="review")
    sibling = Claim("definition", "count 14")
    assert codes("count 14; review", "review", claim, sibling, kind=kind) == [DRIFT]


@pytest.mark.parametrize(
    "bad",
    [
        Claim("boundary", "other >= 14%"),
        Claim("boundary", "rate < 14%"),
        Claim("boundary", "rate >= 14"),
        Claim("boundary", "not rate >= 14%"),
        Claim("boundary", "other >= 14%", conditions=("rate >= 14%",)),
        Claim("boundary", "rate >= 14%", unit="rate"),
        Claim("boundary", "rate >= 14%", conditions=("other = limit",)),
        Claim("boundary", "rate >= 14%", conditions=("other >= 14%",)),
        Claim("boundary", "rate >= 14%", exceptions=("rate < 14%",)),
        Claim("boundary", "rate >= 14%", exceptions=("count 15",)),
        Claim("boundary", "rate >= 14%", unit="kg"),
        Claim("boundary", "rate >= 14%", interval=("2025-02-01", None)),
        Claim("boundary", "", exceptions=("rate >= 14%",)),
        Claim("skip", "rate >= 14%"),
    ],
)
def test_wrong_sibling_cannot_cover_threshold(bad):
    assert codes("rate >= 14%; review", "review", Claim("boundary", "review"), bad) == [DRIFT]


@pytest.mark.parametrize(
    "source,sibling",
    [
        ("| A | count 14 | review |", "| B | count 14 |"),
        ("| A | 14% | review |", "| B | 14% |"),
        ("14%; review", "14%"),
        ("Currently, count 14; review", "Formerly, count 14"),
        ("Currently, count 14; review", "count 14"),
        ("count 14; review", "count 14; count < 14"),
        ("count 14; review", "count 14; other 14"),
        ("count 14; review", "count 14; other 10kg"),
    ],
)
def test_sibling_requires_an_unambiguous_owner(source, sibling):
    linked = Claim("boundary", "review")
    assert codes(source, "review", linked, Claim("definition", sibling)) == [DRIFT]


def test_sibling_preserves_visible_markdown_and_temporal_context():
    source = "Currently, [Label](path(nested)) >= 14%; review"
    linked = Claim("boundary", "review")
    owner = Claim("boundary", "Currently, Label >= 14%", unit="%")
    assert codes(source, "review", linked, owner) == []
    for bad in ("Other >= 14%", "Label < 14%", "Label >= 14", "Label >= 15%"):
        sibling = Claim("boundary", f"Currently, {bad}")
        assert codes(source, "review", linked, sibling) == [DRIFT]


@pytest.mark.parametrize(
    "prefix,condition,consequence",
    [("常规批次按负向标记", "常规流程", "以负数记录"), ("Ward", "urgent samples", "expedite")],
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
    "replacement,expected",
    [
        ("expedite >= 14% currently", []),
        ("not expedite", [INVERTED]),
        ("expedite < 14%", [DRIFT]),
        ("expedite >= 15%", [DRIFT]),
        ("expedite >= 14", [DRIFT]),
        ("expedite previously", [OMITTED]),
        ("not expedite >= 14% currently", [INVERTED]),
        ("expedite < 14% currently", [DRIFT]),
        ("expedite >= 15% currently", [DRIFT]),
        ("expedite >= 14 currently", [DRIFT]),
        ("expedite >= 14% previously", [OMITTED]),
    ],
)
def test_definition_consequence_drift(replacement, expected):
    source = "urgent samples expedite >= 14% currently"
    claim = Claim("definition", f"urgent samples {replacement}", ("urgent samples",))
    assert codes(source, "expedite", claim) == expected


@pytest.mark.parametrize(
    "negative,positive,literal,negator",
    [
        (
            "When X is unsupported, must not allocate or force-join; exclude X from total",
            "and state clearly in output",
            "state clearly",
            "do not ",
        ),
        ("不得移位；排除已标记节点", "并在清单中明确说明", "明确说明", "不得"),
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
        ("标记14次；review", "标记14次"),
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
    conflicting = Claim("definition", owner, conditions=("formerly",))
    assert codes(f"{owner}; review", "review", linked, conflicting) == [DRIFT]
    assert codes(f"{owner}; review", "review", linked, Claim("definition", owner, unit="kg")) == []
    assert codes(f"{owner}; review", "review", linked, Claim("definition", owner)) == []


@pytest.mark.parametrize("extra", ["priority >= 15%", "", "unrelated", "expedite immediately"])
def test_every_definition_condition_must_be_grounded(extra):
    source = "urgent samples expedite"
    claim = Claim("definition", source, ("urgent samples", extra))
    assert codes(source, "expedite", claim) == [OMITTED]


@pytest.mark.parametrize(
    "negator",
    [
        "don't",
        "doesn't",
        "didn't",
        "won't",
        "can't",
        "cannot",
        "mustn't",
        "shouldn't",
        "isn't",
        "aren't",
        "wasn't",
        "weren't",
        "never",
        "not",
        "no longer",
        "without",
        "can’t",
        "cannot,",
        "never —",
    ],
)
def test_negated_requirement_is_not_affirmed(negator):
    source = "exclude pending; publish results"
    claim = Claim("exception", f"exclude pending; {negator} publish results")
    assert codes(source, "publish results", claim) == [INVERTED]


@pytest.mark.parametrize("word", ["exceptional", "exceptionally"])
def test_affirmative_adjectives_do_not_license_exceptions(word):
    source = f"record {word} clear outcomes; publish results"
    assert codes(source, "publish results", Claim("exception", source)) == [INVERTED]


@pytest.mark.parametrize("other", ["notify owner", "rate >= 14.5%"])
def test_mixed_exception_protects_other_requirements(other):
    source = f"exclude pending; publish results; {other}"
    assert codes(source, "publish results", Claim("exception", source)) == []
    for claim in (
        Claim("exception", source, exceptions=(other,)),
        Claim("exception", source.replace(other, f"never {other}")),
    ):
        assert codes(source, "publish results", claim) == [INVERTED]


def test_decimal_comparison_cannot_move_to_exceptions_with_different_spacing():
    source = "exclude pending; rate >= 14.5%; publish results"
    claim = Claim("exception", source, exceptions=("rate>=14.5%",))
    assert codes(source, "publish results", claim) == [INVERTED]


def test_mixed_exception_checks_all_fields_for_stolen_positive_facts():
    source = "exclude pending; rate >= 14%; publish results"
    for claim in (
        Claim("exception", source, exceptions=("rate >= 14%",)),
        Claim("exception", source, conditions=("never publish results",)),
        Claim("exception", "exclude pending; rate >= 14%", conditions=("publish results",)),
    ):
        assert codes(source, "publish results", claim) == [INVERTED]
    assert codes(source, "exclude pending", Claim("exception", source)) == [INVERTED]


@pytest.mark.parametrize(
    "source", ["| Ward | urgent samples expedite |", "Ward | urgent samples expedite"]
)
def test_literal_cannot_cross_table_cells_to_find_a_condition(source):
    assert codes(source, "expedite", Claim("definition", source, ("Ward",))) == [OMITTED]
    assert (
        codes(
            source, "expedite", Claim("definition", "urgent samples expedite", ("urgent samples",))
        )
        == []
    )
