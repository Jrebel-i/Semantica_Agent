from hashlib import sha256
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.modules.distillation.sql_variant_plan import (
    _matches_aggregate_shorthand,
    aggregate_shorthand,
)
from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import AuditDefect, ObligationItem
from semantica_agent.semantic_audit.wire import (
    EvidencePointer,
    InventoryWireV3,
    WireObligation,
    materialize_inventory_v3,
)


def materialize(source, *, target="美元价差", **rule_fields):
    rule = dict(
        target=target,
        object=target,
        statement_type="definition",
        assertion=source["text"],
        business_domain="美元价差",
        applicable_scope="口径变体：美元价差",
    )
    rule.update(rule_fields)
    batch = verify.materialize_stage2_extract_v3(
        target,
        [source],
        dict(
            claims=[
                dict(
                    source_id=source["id"],
                    lines=[source["anchor"]["start_line"], source["anchor"]["end_line"]],
                    mention_ids=["u1"],
                    rule=rule,
                )
            ]
        ),
    )
    return batch, next(
        claim
        for group in (batch.core_definitions, batch.formulas_and_grains)
        for claim in group
    )


def project_across_verifiers(source, batch, *, obligation_kind="DEFINITION"):
    key = source["id"]
    lines = [source["anchor"]["start_line"], source["anchor"]["end_line"]]
    index = wire.Stage2EvidenceIndex([source])
    candidate = batch.subset({key})
    audit_rows = []
    for role in ("verifier_1", "verifier_2"):
        inv = materialize_inventory_v3(
            InventoryWireV3(
                inventories=[
                    dict(
                        source_id=key,
                        obligations=[
                            dict(
                                kind=obligation_kind,
                                polarity="REQUIRED",
                                evidence=dict(lines=lines),
                            )
                        ],
                    )
                ]
            ),
            role=role,
            sources=index,
            expected_source_ids=(key,),
        )
        rows, aliases, _ = wire.candidate_payload(
            index, [source], candidate, inv.inventories, role
        )
        assert rows[0]["own_inventory"][0]["kind"] == obligation_kind
        assert rows[0]["allowed_claim_aliases"] == list(aliases[key]) == ["r1"]
        audit_rows.append(rows[0])
    decision = SimpleNamespace(defects_by_source={key: []}, repair_hints_by_source={key: []})
    repair = wire.repair_payload(index, [source], candidate, decision)
    return audit_rows, repair["sources"][0]


def test_inventory_schema_and_list_prompt_use_obligation_kind_reference():
    inv_prompt = " ".join(verify._INVENTORY.split())
    assert "statement_type='reference'" not in verify._INVENTORY
    assert (
        "Reserve kind='REFERENCE' only for an explicit cross-reference to a separate "
        "knowledge topic whose existing content supplies the referenced business meaning."
        in inv_prompt
    )
    assert (
        "Classify current-target identity, descriptive facts, source-table or source-column "
        "declarations, and aggregation descriptors as DEFINITION or FACT when they convey "
        "verified meaning." in inv_prompt
    )
    assert (
        "Do not treat a physical source declaration, descriptive label, or document "
        "navigation alone as a topic reference." in inv_prompt
    )
    assert (
        "is not a condition unless the source states a qualification that constrains "
        "applicability, inclusion, calculation, or use." in inv_prompt
    )
    valid = WireObligation(kind="REFERENCE", polarity="REQUIRED", evidence=dict(lines=[1, 1]))
    assert valid.kind == "REFERENCE"
    with pytest.raises(ValidationError):
        WireObligation.model_validate(
            dict(statement_type="reference", polarity="REQUIRED", evidence=dict(lines=[1, 1]))
        )


def test_assembled_stage_prompts_align_reference_object_and_condition_invariants():
    extract_prompt = " ".join(verify._EXTRACT.split())
    audit_prompt = " ".join(verify._AUDIT.split())
    repair_prompt = " ".join(verify._REPAIR.split())
    correct_only = " ".join(verify._CORRECT.split())

    assert (
        "Use statement_type='reference' only when the source explicitly directs the reader to "
        "a separate knowledge topic whose existing content supplies the referenced business "
        "meaning." in extract_prompt
    )
    assert (
        "Never infer a knowledge-topic reference from a physical source declaration, "
        "descriptive label, or document navigation alone." in extract_prompt
    )
    assert (
        "When a complete calculation or aggregation expression calculates the target itself, "
        "set object to target so downstream shorthand matching compares matching objects."
        in extract_prompt
    )
    assert (
        "Populate conditions only with source-supported qualifications that constrain "
        "applicability, inclusion, calculation, or use. A descriptive value, field dependency, "
        "aggregation method, identifier, usage count, or observation date does not establish a "
        "condition by itself." in extract_prompt
    )

    assert (
        "Accept structured definitions for the current target, source table, source column, "
        "aggregation method, and other descriptive properties when they convey verified meaning."
        in audit_prompt
    )
    assert (
        "Reserve statement_type='reference' for an explicit cross-reference to a separate "
        "knowledge topic whose existing content supplies the referenced business meaning."
        in audit_prompt
    )
    assert (
        "with empty conditions and exceptions unless the source independently states a "
        "qualification or exclusion. Do not manufacture conditions from descriptive values, "
        "field dependencies, aggregation methods, identifiers, usage counts, or observation dates."
        in audit_prompt
    )
    assert (
        "Verify object equals target for a formula calculating the target itself and for "
        "operandless aggregation shorthand describing the target itself; reject a mismatched "
        "object when the source describes or computes the target itself." in audit_prompt
    )

    assert (
        "Never leave statement_type='reference' on a substantive property or definition of "
        "the target." in repair_prompt
    )
    assert (
        "When repairing a definition or CLASSIFICATION_LOSS on a substantive property or "
        "definition, preserve its supported value in assertion and leave conditions and "
        "exceptions empty unless the source independently states a qualification or exclusion."
        in repair_prompt
    )
    assert "usage count" not in correct_only
    assert repair_prompt.count("usage count") == 1


def test_real_frozen_source_declarations_and_metadata_survive_audit_and_repair():
    excerpts = [
        (27, "| c2u_bank_rate | dm.dm_air_order_item_metrics_d | — |", "c2u_bank_rate"),
        (28, "| o_price_gap_cny | dm.dm_air_order_item_metrics_d | — |", "o_price_gap_cny"),
        (31, "- `dm.dm_air_order_item_metrics_d`", "来源表"),
        (34, "- 类型: `sum`", "聚合类型"),
        (38, "- 依赖字段: `finished_time`", "时间语义"),
        (
            46,
            "## 来源（查询次数累计，消歧③频率排序数据源）\n"
            "| 看板 | 查询次数 | 最近使用 |\n"
            "|---|---|\n"
            "| 机票业绩月报 | 1 | 2026-08-19 |",
            "来源",
        ),
    ]
    for line, text, obj in excerpts:
        source = frozen_source(text, first=line)
        batch, claim = materialize(source, object=obj)
        assert claim.rule.statement_type == "definition"
        assert claim.rule.assertion == text
        assert claim.mention_ids == ["persistent"]
        assert claim.rule.conditions == [] and claim.rule.exceptions == []
        audit_rows, repair_row = project_across_verifiers(source, batch)
        for row in (*audit_rows, repair_row):
            projected = row["claims"][0]["rule"]
            assert projected["statement_type"] == "definition"
            assert projected["assertion"] == text
            assert "conditions" not in projected and "exceptions" not in projected
            assert row["claims"][0]["mention_ids"] == ["u1"]


def test_sum_shorthand_requires_matching_formula_object_and_empty_conditions():
    shorthand_src = frozen_source("- 聚合: `SUM(...)`", first=35)
    _, shorthand_claim = materialize(shorthand_src)
    shorthand = shorthand_claim.rule
    assert shorthand.assertion == "- 聚合: `SUM(...)`"
    assert shorthand.formula is None and shorthand.object == shorthand.target == "美元价差"
    assert aggregate_shorthand(shorthand) == "SUM"

    polluted = shorthand.model_copy(update={"conditions": ["聚合: `SUM(...)`"]})
    assert aggregate_shorthand(polluted) is None

    formula_text = "SUM(o_price_gap_cny * c2u_bank_rate)"
    formula_src = frozen_source(formula_text, first=12)
    _, matched_formula = materialize(
        formula_src, statement_type="formula", object="美元价差", formula=formula_text
    )
    _, mismatched_formula = materialize(
        formula_src, statement_type="formula", object="乘积项", formula=formula_text
    )
    assert _matches_aggregate_shorthand(shorthand, matched_formula.rule) is True
    assert _matches_aggregate_shorthand(shorthand, mismatched_formula.rule) is False


def test_genuine_restrictions_require_structured_fields_and_topic_references_remain_supported():
    cond_text, exc_text = "仅统计已完成订单", "排除测试单"
    cond_src, exc_src = frozen_source(cond_text, first=39), frozen_source(exc_text, first=40)
    cond_ev = wire.Stage2EvidenceIndex([cond_src]).resolve(
        cond_src["id"], EvidencePointer(lines=[39, 39])
    )
    exc_ev = wire.Stage2EvidenceIndex([exc_src]).resolve(
        exc_src["id"], EvidencePointer(lines=[40, 40])
    )

    structured = SemanticClaimView("definition", "订单统计口径", (cond_text,), (exc_text,))
    flattened_cond = SemanticClaimView("definition", cond_text)
    flattened_exc = SemanticClaimView("definition", exc_text)
    cond_obl = ObligationItem(
        id="o1", kind="CONDITION", source_span=cond_text, polarity="REQUIRED"
    )
    exc_obl = ObligationItem(id="o2", kind="EXCEPTION", source_span=exc_text, polarity="EXCLUDED")
    assert validate_semantic_binding(cond_obl, [structured], cond_ev) == []
    assert validate_semantic_binding(exc_obl, [structured], exc_ev) == []
    assert [d.code for d in validate_semantic_binding(cond_obl, [flattened_cond], cond_ev)] == [
        "CONDITION_OMISSION"
    ]
    assert [d.code for d in validate_semantic_binding(exc_obl, [flattened_exc], exc_ev)] == [
        "EXCEPTION_OMISSION"
    ]

    ref_src = frozen_source("组合关系与各来源口径详见《整体利润组合关系》专题。", first=12)
    ref_batch = verify.materialize_stage2_extract_v3(
        "整体利润",
        [ref_src],
        dict(
            claims=[
                dict(
                    source_id=ref_src["id"],
                    lines=[12, 12],
                    mention_ids=["u1"],
                    rule=dict(
                        target="整体利润",
                        statement_type="reference",
                        assertion=ref_src["text"],
                        business_domain="利润",
                        applicable_scope="整体利润",
                    ),
                )
            ]
        ),
    )
    audit_rows, repair_row = project_across_verifiers(
        ref_src, ref_batch, obligation_kind="REFERENCE"
    )
    for row in (*audit_rows, repair_row):
        assert row["claims"][0]["rule"]["statement_type"] == "reference"

    # Misclassified property as reference triggers actionable CLASSIFICATION_LOSS repair payload.
    prop_src = frozen_source("- 类型: `sum`", first=34)
    prop_batch = verify.materialize_stage2_extract_v3(
        "美元价差",
        [prop_src],
        dict(
            claims=[
                dict(
                    source_id=prop_src["id"],
                    lines=[34, 34],
                    mention_ids=["u1"],
                    rule=dict(
                        target="美元价差",
                        statement_type="reference",
                        assertion=prop_src["text"],
                        business_domain="美元价差",
                        applicable_scope="口径变体：美元价差",
                    ),
                )
            ]
        ),
    )
    prop_index = wire.Stage2EvidenceIndex([prop_src])
    inv = materialize_inventory_v3(
        InventoryWireV3(
            inventories=[
                dict(
                    source_id=prop_src["id"],
                    obligations=[
                        dict(kind="DEFINITION", polarity="REQUIRED", evidence=dict(lines=[34, 34]))
                    ],
                )
            ]
        ),
        role="verifier_1",
        sources=prop_index,
        expected_source_ids=(prop_src["id"],),
    )
    claim_id = prop_batch.core_definitions[0].id
    defect = AuditDefect(
        code="CLASSIFICATION_LOSS",
        severity="SUBSTANTIVE",
        quote=prop_src["text"],
        claim_id=claim_id,
        detail="aggregation type classified as reference",
    )
    decision = SimpleNamespace(
        defects_by_source={prop_src["id"]: [defect]},
        repair_hints_by_source={prop_src["id"]: []},
    )
    repair = wire.repair_payload(
        prop_index,
        [prop_src],
        prop_batch.subset({prop_src["id"]}),
        decision,
        inventories={"verifier_1": inv.inventories},
        obligation_map={
            "by_defect_index": {
                prop_src["id"]: [
                    ("verifier_1", prop_src["id"], inv.inventories[0].obligations[0].id)
                ]
            }
        },
    )
    (repaired_defect,) = repair["defects"][prop_src["id"]]
    assert repaired_defect["expected_field"] == "statement_type"
    assert repaired_defect["required_obligation_kinds"] == ["DEFINITION"]
    assert "repair_instruction" in repaired_defect


def test_prompt_digests_keep_compare_prompt_frozen():
    digests = [sha256(prompt.encode()).hexdigest() for prompt in verify.PROMPTS]
    assert verify.STAGE2_BEHAVIOR_REVISION == "stage2-ossie-v1"
    assert verify.PROTOCOL_V3 == "verify-v3"
    assert verify.RULES_V3 == "semantic-v15"
    assert digests[4] == "634243c2bf51aba03d7297b1d6b914a5dfbc41a19487428e88ad791723e46f91"
