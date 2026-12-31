import json
from types import SimpleNamespace

from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.sql_variant_plan import aggregate_shorthand
from semantica_agent.modules.distillation.synthesis_records import digest
from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.wire import (
    EvidencePointer,
    InventoryWireV3,
    materialize_inventory_v3,
)

MEASUREMENTS = ["unit", "precision", "grain"]


def extract(source, **fields):
    rule = dict(
        target="Total",
        object="Total",
        statement_type="definition",
        assertion=source["text"],
        business_domain="Operations",
        applicable_scope="Orders",
    )
    rule.update(fields)
    claim = dict(
        source_id=source["id"],
        lines=[source["anchor"]["start_line"], source["anchor"]["end_line"]],
        rule=rule,
    )
    return verify.materialize_stage2_extract_v3("Total", [source], dict(claims=[claim]))


def projected_rows(source, batch, *, role="verifier_1"):
    key = source["id"]
    lines = [source["anchor"]["start_line"], source["anchor"]["end_line"]]
    index = wire.Stage2EvidenceIndex([source])
    inventory = materialize_inventory_v3(
        InventoryWireV3(
            inventories=[
                dict(
                    source_id=key,
                    obligations=[
                        dict(kind="DEFINITION", polarity="REQUIRED", evidence=dict(lines=lines))
                    ],
                )
            ]
        ),
        role=role,
        sources=index,
        expected_source_ids=(key,),
    )
    candidate = batch.subset({key})
    audit, aliases, _ = wire.candidate_payload(
        index, [source], candidate, inventory.inventories, role
    )
    assert audit[0]["own_inventory"][0]["id"] == "o1"
    assert audit[0]["allowed_claim_aliases"] == list(aliases[key]) == ["r1"]
    decision = SimpleNamespace(defects_by_source={key: []}, repair_hints_by_source={key: []})
    repair = wire.repair_payload(index, [source], candidate, decision)
    assert "defaulted_fields" not in json.dumps([audit, repair])
    return audit[0], repair["sources"][0]


def projections(source, batch, *, role="verifier_1"):
    audit_row, repair_row = projected_rows(source, batch, role=role)
    return [row["claims"][0]["rule"] for row in (audit_row, repair_row)]


def test_grounded_physical_expression_and_example_survive_extraction_and_repair():
    assert "Keep physical names out of public descriptions." not in verify._DERIVE
    for prompt in (verify._EXTRACT, verify._REPAIR):
        text = " ".join(prompt.split())
        assert "table names, column names, predicates, parenthetical qualifiers" in text
        assert "SQL expressions verbatim in assertion, formula and conditions" in text
        assert "secrets, credentials and internal Zone A paths and links" in text
    formula = "SUM(orders.amount * orders.rate)"
    condition = "orders.state = 'open' (example only)"
    source = frozen_source(f"{formula}\n{condition}")
    batch = extract(source, statement_type="formula", formula=formula, conditions=[condition])
    for role in ("verifier_1", "verifier_2"):
        for rule in projections(source, batch, role=role):
            assert rule["assertion"] == source["text"]
            assert rule["formula"] == formula
            assert rule["conditions"] == [condition]


def test_defaulted_measurements_are_internal_and_do_not_change_identity():
    source = frozen_source("Total includes all orders")
    batch = extract(source, precision="  ", grain="")
    claim = batch.core_definitions[0]
    assert claim.defaulted_fields == MEASUREMENTS
    assert all(getattr(claim.rule, name) == "不适用" for name in MEASUREMENTS)
    assert "defaulted_fields" not in claim.rule.model_dump()
    assert "defaulted_fields" not in json.dumps(wire.Stage2ExtractWireV3.model_json_schema())
    explicit = extract(source, **dict.fromkeys(MEASUREMENTS, "不适用")).core_definitions[0]
    assert explicit.defaulted_fields == []
    assert "defaulted_fields" not in explicit.model_dump()
    assert explicit.id == claim.id
    assert semantic_fingerprint(explicit.rule) == semantic_fingerprint(claim.rule)
    for role in ("verifier_1", "verifier_2"):
        for rule in projections(source, batch, role=role):
            assert set(MEASUREMENTS).isdisjoint(rule)
    assert "omitted unstated measurements" in verify._ASSESS


def test_explicit_measurements_are_visible_independently_of_source_substrings():
    for text in ("Total in kg", "Total in kg (旧规则不适用)"):
        source = frozen_source(text)
        batch = extract(source, unit="kg", precision="不适用")
        assert batch.core_definitions[0].defaulted_fields == ["grain"]
        for role in ("verifier_1", "verifier_2"):
            for rule in projections(source, batch, role=role):
                assert rule["unit"] == "kg" and rule["precision"] == "不适用"
                assert "grain" not in rule


def test_heading_context_is_available_but_unsupported_mentions_stay_pending():
    derive = " ".join(verify._DERIVE.split())
    assess = " ".join(verify._ASSESS.split())
    assert "For a WireRule" in derive
    assert (
        "inherit grounded business_domain and applicable_scope from readonly_context.heading_path"
        in derive
    )
    assert "Never invent context" in derive
    assert (
        "If a WireRule still lacks grounded business_domain or applicable_scope, "
        "return a pending entry" in derive
    )
    assert (
        "business_domain and applicable_scope grounded in the source or "
        "readonly_context.heading_path" in assess
    )
    assert "Reject invented context" in assess

    heading_path = [[1, "# Operations"], [2, "## Orders"]]
    source = frozen_source("Total includes all records")
    source["readonly_context"] = dict(heading_path=heading_path)
    index = wire.Stage2EvidenceIndex([source])
    assert index.source_payload(source)["readonly_context"] == {"heading_path": heading_path}
    assert index.source_payload(source, blind=True)["readonly_context"] == {
        "heading_path": heading_path
    }
    batch = extract(source, business_domain="Operations", applicable_scope="Orders")
    for role in ("verifier_1", "verifier_2"):
        audit_row, repair_row = projected_rows(source, batch, role=role)
        for row in (audit_row, repair_row):
            assert row["readonly_context"] == {"heading_path": heading_path}
            rule = row["claims"][0]["rule"]
            assert [rule["business_domain"], rule["applicable_scope"]] == ["Operations", "Orders"]

    del source["readonly_context"]
    for metadata, scope_value in (
        ({}, "未说明"),
        (dict(business_domain="Invented", applicable_scope="Orders"), "Orders"),
    ):
        source["mentions"][0].update(metadata)
        pending = extract(source, business_domain="未说明", applicable_scope=scope_value)
        assert not pending.core_definitions
        assert pending.source_coverage[0].pending_reason == wire.UNRESOLVED_CONTEXT_REASON

    narrative = verify.materialize_stage2_extract_v3(
        "Total",
        [source],
        dict(
            claims=[
                dict(
                    source_id=source["id"],
                    lines=[7, 7],
                    rule=dict(
                        target="Total",
                        statement_type="scenario",
                        assertion=source["text"],
                    ),
                )
            ]
        ),
    )
    assert len(narrative.grouped()[source["id"]]) == 1
    assert narrative.source_coverage[0].pending_reason is None


def defects(kind, text, claim):
    source = frozen_source(text)
    index = wire.Stage2EvidenceIndex([source])
    evidence = index.resolve(source["id"], EvidencePointer(lines=[7, 7]))
    obligation = ObligationItem(
        id="o1",
        kind=kind,
        source_span=text,
        polarity="EXCLUDED" if kind == "EXCEPTION" else "REQUIRED",
    )
    return [d.code for d in validate_semantic_binding(obligation, [claim], evidence)]


def test_operandless_shorthand_and_complete_calculation_have_distinct_obligations():
    derive = " ".join(verify._DERIVE.split())
    assert "DEFINITION or CLASSIFICATION" in " ".join(verify._LIST.split())
    assert "Reserve FORMULA for complete calculations" in verify._LIST
    assert "statement_type='definition' with object set to target and formula omitted" in derive
    assert "including any backticks, without dropping genuine qualifications" in derive
    assert "Never require statement_type='formula'" in verify._ASSESS

    text = "- 聚合: `SUM(...)`"
    rule = extract(frozen_source(text)).core_definitions[0].rule
    assert rule.assertion == text and rule.formula is None
    assert aggregate_shorthand(rule) == "SUM"
    for kind in ("DEFINITION", "CLASSIFICATION"):
        assert not defects(kind, text, SemanticClaimView.from_rule(rule))
    other_object = extract(frozen_source(text), object="Subtotal").core_definitions[0].rule
    assert aggregate_shorthand(other_object) is None

    for formula in ("SUM(amount)", "SUM(a * b)"):
        batch = extract(frozen_source(formula), statement_type="formula", formula=formula)
        complete = batch.formulas_and_grains[0].rule
        assert complete.statement_type == "formula" and aggregate_shorthand(complete) is None
        assert not defects("FORMULA", formula, SemanticClaimView.from_rule(complete))


def test_equivalent_structured_types_still_require_conditions_and_exceptions():
    assess = " ".join(verify._ASSESS.split())
    assert (
        "Report CLASSIFICATION_LOSS only when a substantive obligation is downgraded to a narrative"
        in assess
    )
    assert (
        "use FORMULA_OR_UNIT_DRIFT for omitted formulas or units, "
        "CONDITION_OMISSION for omitted conditions or filters, "
        "and EXCEPTION_OMISSION for omitted exceptions" in assess
    )
    assert "definition and boundary when all conditions and exceptions remain structured" in assess
    condition, exception = "active records", "test records"
    for kind in ("definition", "boundary"):
        claim = SemanticClaimView(kind, "Eligible", (condition,), (exception,))
        for obligation_kind in ("DEFINITION", "BOUNDARY"):
            assert not defects(obligation_kind, "Eligible", claim)
        assert not defects("CONDITION", condition, claim)
        assert not defects("EXCEPTION", exception, claim)
    narrative = SemanticClaimView("scenario", condition)
    assert defects("CONDITION", condition, narrative) == ["CLASSIFICATION_LOSS"]
    prose = SemanticClaimView("definition", f"{condition} excluding {exception}")
    assert defects("CONDITION", condition, prose) == ["CONDITION_OMISSION"]
    assert defects("EXCEPTION", exception, prose) == ["EXCEPTION_OMISSION"]
    assert defects("FORMULA", "SUM(amount)", prose) == ["FORMULA_OR_UNIT_DRIFT"]


def test_measurement_provenance_survives_subset_merge_and_checkpoint():
    first, second = frozen_source("Total in kg"), frozen_source("Total per record", first=12)
    merged = verify._merge_extract_batches(
        [extract(first, unit="kg"), extract(second, grain="record")]
    )
    restored = verify.BatchSemanticExtractV2.model_validate_json(merged.model_dump_json())
    assert [c.defaulted_fields for c in restored.core_definitions] == [
        ["precision", "grain"],
        ["unit", "precision"],
    ]
    for source, present, omitted in (
        (first, ("unit",), ("precision", "grain")),
        (second, ("grain",), ("unit", "precision")),
    ):
        for rule in projections(source, restored, role="verifier_1"):
            for name in present:
                assert name in rule
            for name in omitted:
                assert name not in rule

    legacy_first = restored.subset({first["id"]})
    legacy_second = restored.subset({second["id"]})
    for part in (legacy_first, legacy_second):
        part["core_definitions"][0].pop("defaulted_fields")
    legacy_merged = dict(
        legacy_first,
        core_definitions=legacy_first["core_definitions"] + legacy_second["core_definitions"],
        source_coverage=legacy_first["source_coverage"] + legacy_second["source_coverage"],
    )
    expected_single_digest = digest(legacy_first)
    expected_merged_digest = digest(legacy_merged)

    replayed_first = verify.BatchSemanticExtractV2.model_validate(legacy_first)
    replayed_second = verify.BatchSemanticExtractV2.model_validate(legacy_second)
    replayed_json = verify.BatchSemanticExtractV2.model_validate_json(
        replayed_first.model_dump_json()
    )
    replayed_merged = verify._merge_extract_batches([replayed_first, replayed_second])

    assert replayed_first.core_definitions[0].defaulted_fields == []
    assert "defaulted_fields" not in replayed_first.core_definitions[0].model_dump()
    assert "defaulted_fields" not in replayed_json.subset({first["id"]})["core_definitions"][0]
    assert digest(replayed_first.subset({first["id"]})) == expected_single_digest
    assert digest(replayed_json.subset({first["id"]})) == expected_single_digest
    assert digest(replayed_merged.subset({first["id"], second["id"]})) == expected_merged_digest
    for rule in projections(first, replayed_first, role="verifier_1"):
        assert rule["precision"] == rule["grain"] == "不适用"
