"""Measurement obligations in the deterministic binder and Stage 2 quorum."""

from types import SimpleNamespace

import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_verify as stage2
from semantica_agent.modules.distillation.evidence_identity import Rule
from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import (
    ObligationDisposition,
    ObligationItem,
    SourceAuditVerdict,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def rule(**changes):
    fields = dict(
        target="Mass",
        business_domain="Measurements",
        object="Sample",
        applicable_scope="Lab",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        assertion="Mass",
        formula=None,
        unit="kg",
        precision="2 decimals",
        grain="order_id",
        conditions=[],
        exceptions=[],
    )
    return Rule(**(fields | changes))


def evidence(source):
    return ResolvedEvidence("s", "p", 1, 1, None, None, source)


def bind(source, literal, kind="FACT", *, applies_to=None, **changes):
    item = ObligationItem(
        id="o",
        kind=kind,
        polarity="REQUIRED",
        source_span=source,
        value_or_operator=literal,
        applies_to=applies_to,
    )
    claim = SemanticClaimView.from_rule(rule(**changes))
    return [d.code for d in validate_semantic_binding(item, [claim], evidence(source))]


@pytest.mark.parametrize(
    "source,fields,accepted",
    [
        ("Mass (kg), precision 2 decimals", dict(precision="2 decimals"), True),
        ("Mass (kg), precision 2 decimals", dict(precision="3 decimals"), False),
        ("Mass (kg). Volume (L) has precision 2 decimals", dict(precision="3 decimals"), True),
        ("Mass (kg); must be >= 10", {}, False),
        ("Mass (kg), precision 2 decimals", {}, False),
        ("Mass (kg), precision 2 decimals", dict(assertion="Mass precision 2 decimals"), True),
        ("Mass (kg), grain day", dict(assertion="Mass grain day"), True),
        (
            "Mass (kg), precision 2 decimals, quantity 2",
            dict(assertion="Mass precision 2 decimals"),
            False,
        ),
        (
            "Mass (kg), precision 2 decimals",
            dict(assertion="Mass precision 2 decimals", precision="3 decimals"),
            False,
        ),
        ("Mass (kg), grain day", dict(assertion="Mass grain day", grain="week"), False),
        (
            "Mass (kg), precision 2 decimals, effective from 2025-02-02",
            dict(precision="2 decimals"),
            False,
        ),
    ],
)
def test_stage2_with_two_complete_pass_votes(monkeypatch, source, fields, accepted):
    roles = ("first", "second")
    policy = SimpleNamespace(verifiers=[SimpleNamespace(role=r) for r in roles])
    journal = SimpleNamespace(calls=SimpleNamespace(policy=policy))
    frozen = frozen_source(source)
    key = frozen["id"]
    data = rule().model_dump(exclude={"precision", "grain"}, exclude_none=True) | fields
    batch = stage2.materialize_stage2_extract_v3(
        "Mass", [frozen], dict(claims=[dict(source_id=key, lines=[7, 7], rule=data)])
    )
    (claim,) = batch.grouped()[key]
    defaults = [field for field in ("precision", "grain") if field not in fields]
    assert claim.defaulted_fields == defaults
    assert all(getattr(claim.rule, field) == "不适用" for field in defaults)
    views = []
    from_rule = SemanticClaimView.from_rule

    def record_view(*args, **kwargs):
        view = from_rule(*args, **kwargs)
        views.append(view)
        return view

    monkeypatch.setattr(SemanticClaimView, "from_rule", staticmethod(record_view))
    votes, inventories = {}, {}
    index = SimpleNamespace(bindings=[], obligation_evidence={})
    for role in roles:
        item = ObligationItem(
            id=role,
            kind="UNIT",
            source_span=source,
            polarity="REQUIRED",
            value_or_operator="kg",
            applies_to="Mass",
        )
        inventories[role] = [SourceObligationInventory(source_id=key, obligations=[item])]
        link = ObligationDisposition(
            obligation_id=role, disposition="COVERED", claim_ids=[claim.id]
        )
        votes[role] = [SourceAuditVerdict(source_id=key, verdict="PASS", dispositions=[link])]
        index.obligation_evidence[role, key, role] = evidence(source)
    monkeypatch.setattr(stage2, "_parallel", lambda *args, **kwargs: votes)
    decision = stage2._audit(journal, [frozen], batch, inventories, 0, index)
    assert views and all(getattr(v, name) == "" for v in views for name in defaults)
    if accepted:
        assert decision.accepted_source_ids == {key}, decision.defects_by_source
        assert not decision.repairable_source_ids
    else:
        assert decision.repairable_source_ids == {key}
        assert {d.code for d in decision.defects_by_source[key]} == {"FORMULA_OR_UNIT_DRIFT"}


def test_structured_measurements_are_not_interchangeable():
    assert not bind("Mass precision 2 decimals", "2 decimals")
    assert not bind("Mass grain order_id", "order_id")
    assert bind("Mass grain order_id", "order_id", grain="day", precision="order_id")
    assert bind(
        "Mass precision 2 decimals", "2 decimals", precision="3 decimals", grain="2 decimals"
    )


@pytest.mark.parametrize(
    "literal",
    [
        None,
        "precision",
        "2",
        "2 decimals",
        "precision 2 decimals",
        "Mass (kg), precision 2 decimals",
    ],
)
def test_precision_may_be_structured_or_inline(literal):
    source = "Mass (kg), precision 2 decimals"
    assert not bind(source, literal)
    assert not bind(source, literal, assertion="Mass precision 2 decimals", precision="不适用")
    assert bind(source, literal, precision="不适用", conditions=["version 2"])


@pytest.mark.parametrize("value", ["day", "per day", "order_id", "2 hours", "id_2"])
def test_grain_has_to_match_its_field(value):
    source = f"Mass (kg), grain: {value}"
    assert not bind(source, value, grain=value)
    assert bind(source, value, grain="week")
    assert bind(source, "kg", "UNIT", grain="week")


@pytest.mark.parametrize("separator", [". ", "; ", "。", "\n", " | ", ", ", "，"])
@pytest.mark.parametrize(
    "peer", ["Volume (L) has precision 2 decimals", "Volume (L) >= 10", "Volume (kg) grain 2 hours"]
)
def test_unit_does_not_inherit_peer_numbers(separator, peer):
    for source in (f"Mass (kg){separator}{peer}", f"{peer}{separator}Mass (kg)"):
        assert not bind(source, "kg", "UNIT", precision="3 decimals")
        assert bind(source, "kg", "UNIT", unit="g")


@pytest.mark.parametrize(
    "kind,literal",
    [
        ("BOUNDARY", ">= 2"),
        ("FACT", "2"),
        ("FACT", "version 2"),
        ("FACT", "quantity 2"),
        ("FILTER", "2"),
        ("CONDITION", "2"),
        ("EXCEPTION", "2"),
        ("PERIOD", "2025-02-02"),
    ],
)
def test_measurements_do_not_supply_other_fields(kind, literal):
    source = f"Mass (kg), precision 2 decimals, {literal}"
    assert bind(source, literal, kind, grain=literal)


@pytest.mark.parametrize("condition", ["Mass >= 20", "Mass < 10", "Volume >= 10", "Mass"])
def test_local_threshold_must_survive(condition):
    source = "Mass (kg), precision 2 decimals, Mass >= 10. Volume (L) >= 20"
    assert bind(source, "kg", "UNIT", assertion=condition)
    assert not bind(source, "kg", "UNIT", assertion="Mass >= 10")
    assert bind(source, "Mass >= 10", "BOUNDARY", assertion=condition)


@pytest.mark.parametrize("qualifier", ["precision 2 decimals", ">= 10", "grain day"])
def test_standalone_qualifier_stays_with_its_subject(qualifier):
    assert bind(f"Mass (kg); {qualifier}", "kg", "UNIT", precision="3 decimals")


def test_peer_cannot_hide_a_local_qualifier():
    source = "Mass (kg), precision 2 decimals, Volume (L) has precision 3 decimals"
    assert not bind(source, "kg", "UNIT")
    assert bind(source, "kg", "UNIT", precision="3 decimals")


def test_same_digit_on_target_does_not_discharge_quantity():
    source = "Mass (kg), precision 2 decimals, quantity 2"
    assert bind(source, "kg", "UNIT")
    assert not bind(source, "kg", "UNIT", assertion="Mass quantity 2")
    assert bind(source, "kg", "UNIT", assertion="Mass quantity 2", precision="3 decimals")


def test_claim_defaults_and_subject_isolation():
    item = ObligationItem(
        id="o",
        kind="UNIT",
        source_span="Mass (kg), precision 2 decimals",
        polarity="REQUIRED",
        value_or_operator="kg",
        applies_to="Mass",
    )
    linked = SemanticClaimView("definition", "Mass", unit="kg")
    peer = SemanticClaimView.from_rule(rule(target="Volume", assertion="Volume"))
    assert validate_semantic_binding(item, [linked, peer], evidence(item.source_span))
    defaulted = SemanticClaimView.from_rule(rule(), defaulted_fields=["precision"])
    assert validate_semantic_binding(item, [defaulted], evidence(item.source_span))
    wrong_unit = SemanticClaimView.from_rule(rule(unit="g"))
    assert validate_semantic_binding(item, [wrong_unit, peer], evidence(item.source_span))
    source = "Mass (kg), precision 2 decimals; Volume (L) precision 3 decimals"
    inferred = item.model_copy(update={"applies_to": None, "source_span": source})
    assert validate_semantic_binding(inferred, [wrong_unit, peer], evidence(source))
    correct = SemanticClaimView.from_rule(rule())
    assert not validate_semantic_binding(inferred, [correct, peer], evidence(source))


@pytest.mark.parametrize(
    "source",
    [
        "Mass (kg); must be >= 10",
        "Mass (kg); must be (>= 10)",
        "Mass (kg); quantity 2",
        "Mass (kg), precision 2 decimals; version 2",
        "Mass (kg), grain 2 hours; quantity 2",
    ],
)
def test_prose_qualifiers_are_required(source):
    assert bind(source, "kg", "UNIT", grain="2 hours") == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize(
    "measurement,other",
    [
        ("precision 2 decimals", "quantity 2"),
        ("precision 2 decimals", "version 2"),
        ("grain 2 hours", "quantity 2"),
    ],
)
def test_inline_measurement_cannot_supply_another_occurrence(measurement, other):
    source = f"Mass (kg), {measurement}, {other}"
    assertion = f"Mass {measurement}"
    for kind, literal in [("UNIT", "kg"), ("FACT", other)]:
        assert bind(source, literal, kind, assertion=assertion, grain="2 hours")
        assert not bind(source, literal, kind, assertion=f"{assertion}, {other}", grain="2 hours")


def test_peer_measurement_is_neither_required_nor_available_to_target():
    source = "Mass (kg). Volume (L) has precision 2 decimals"
    assert bind(source, "2 decimals", applies_to="Mass") == ["FORMULA_OR_UNIT_DRIFT"]
    assert not bind(source, "Mass", "DEFINITION", applies_to="Mass", precision="3 decimals")


@pytest.mark.parametrize("peer", ["; Volume (L) precision 3 decimals", ". Volume (L) >= 10"])
def test_standalone_precision_belongs_to_preceding_subject(peer):
    source = f"Mass (kg); precision 2 decimals{peer}"
    assert not bind(source, "kg", "UNIT")
    assert bind(source, "kg", "UNIT", precision="3 decimals")


@pytest.mark.parametrize("brackets", ["(kg)，体积(L)", "（kg），体积（L）"])
def test_adjacent_cjk_unit_annotations_separate_subjects(brackets):
    source = f"重量{brackets}精度2位小数"
    assert not bind(source, "kg", "UNIT", target="重量", assertion="重量")
    assert bind(source, "2位小数", target="重量", assertion="重量", precision="2位小数")


def test_bounded_multiword_grain():
    source = "Mass (kg), grain per day"
    assert not bind(source, "kg", "UNIT", grain="per day")
    assert bind(source, "kg", "UNIT", grain="per")
    assert bind(source + ", quantity 2", "kg", "UNIT", grain="per day")


def test_measurement_assignment_is_not_a_comparison():
    source = "Mass (kg), precision=2 decimals"
    assert not bind(source, "kg", "UNIT")
    assert bind(source + ", quantity=2", "kg", "UNIT", assertion="Mass precision=2 decimals")
    assert not bind(source + ", quantity=2", "kg", "UNIT", assertion="Mass quantity=2")


def test_target_date_is_required_and_peer_date_is_independent():
    source = "Mass (kg), precision 2 decimals, effective from 2025-02-02"
    assert bind(source, "kg", "UNIT")
    assert not bind(source, "kg", "UNIT", effective_from="2025-02-02")
    assert not bind("Mass (kg); Volume (L) effective from 2025-02-02", "kg", "UNIT")


@pytest.mark.parametrize(
    "source",
    [
        "Mass (kg); minimum (inclusive): 10",
        "Mass (kg); limit (kg) >= 10",
        "Mass (kg); minimum (kg): 10",
        "Mass (kg); quantity (units): 2",
    ],
)
def test_parenthetical_target_qualifiers_are_never_misclassified_as_peers(source):
    assert bind(source, "kg", "UNIT", applies_to="Mass")


def test_measurement_digits_in_conditions_cannot_mask_unrelated_quantity():
    source = "Mass (kg), precision 2 decimals, quantity 2"
    assert bind(
        source,
        "kg",
        "UNIT",
        applies_to="Mass",
        assertion="Mass precision 2 decimals",
        precision="2 decimals",
        conditions=["precision 2 decimals"],
    )
    assert bind(
        source,
        "quantity 2",
        "FACT",
        applies_to="Mass",
        assertion="Mass precision 2 decimals",
        precision="2 decimals",
        conditions=["precision 2 decimals"],
    )


def test_peer_claims_sharing_frozen_stage2_target_are_isolated_by_object():
    source = "Mass (kg), precision 2 decimals. Volume (L) precision 3 decimals"
    mass_claim = SemanticClaimView.from_rule(
        rule(target="Mass", object="Mass", unit="kg", precision="3 decimals")
    )
    volume_claim = SemanticClaimView.from_rule(
        rule(target="Mass", object="Volume", unit="L", assertion="Volume", precision="2 decimals")
    )
    for kind, literal in [("FACT", "2 decimals"), ("UNIT", "kg")]:
        item = ObligationItem(
            id="o",
            kind=kind,
            polarity="REQUIRED",
            source_span=source,
            value_or_operator=literal,
            applies_to="Mass",
        )
        assert validate_semantic_binding(item, [mass_claim, volume_claim], evidence(source))


def test_compound_peer_subject_containing_target_word_is_isolated():
    source = "Mass (kg), precision 2 decimals. Dry Mass (kg) precision 3 decimals"
    assert not bind(source, "kg", "UNIT", applies_to="Mass", precision="2 decimals")
    assert bind(source, "kg", "UNIT", applies_to="Mass", precision="3 decimals")
