import json
from types import SimpleNamespace

import pytest
from test_document_snapshots import kb as kb
from test_semantic_wire_v3 import frozen_source
from test_stage2_semantic_v2 import setup

from semantica_agent.modules.distillation import semantic_batches
from semantica_agent.modules.distillation import semantic_verify as verify
from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.semantic_audit.contracts import (
    AuditDefect,
    ObligationItem,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.wire import AuditWireV3, materialize_audit_v3

FORMULA = "SUM(o_price_gap_cny * c2u_bank_rate)"


def classification_defect(kind, polarity="REQUIRED", *, attributed=True):
    source = frozen_source(FORMULA)
    key = source["id"]
    obligation = ObligationItem(id="item", kind=kind, polarity=polarity, source_span=FORMULA)
    inventory = SourceObligationInventory(source_id=key, obligations=[obligation])
    defect = AuditDefect(code="CLASSIFICATION_LOSS", severity="SUBSTANTIVE")
    decision = SimpleNamespace(defects_by_source={key: [defect]}, repair_hints_by_source={key: []})
    ref = ("verifier_2", key, obligation.id)
    payload = wire.repair_payload(
        wire.Stage2EvidenceIndex([source]),
        [source],
        {},
        decision,
        inventories={"verifier_1": [inventory], "verifier_2": [inventory]},
        obligation_map=dict(
            by_defect_index={key: [ref if attributed else None]},
            unmet_by_source={key: {"DISTORTED": [ref]}},
        ),
    )
    return payload["defects"][key][0]


def assert_formula_repair(defect):
    assert defect["code"] == "CLASSIFICATION_LOSS"
    assert defect["expected_field"] == "statement_type"
    assert defect["obligation_aliases"] == ["o1"]
    assert defect["required_obligation_kinds"] == ["FORMULA"]
    instruction = defect["repair_instruction"]
    assert "statement_type='formula'" in instruction
    assert "object" in instruction and "verbatim formula" in instruction


def test_formula_repair_uses_deduplicated_obligation():
    assert_formula_repair(classification_defect("FORMULA"))


@pytest.mark.parametrize(
    "kind, polarity, kinds, guidance",
    [
        ("FILTER", "REQUIRED", ["FILTER"], ["statement_type='filter'", "predicate"]),
        ("CONDITION", "REQUIRED", ["CONDITION"], ["conditions"]),
        ("EXCEPTION", "EXCLUDED", ["EXCEPTION"], ["exceptions"]),
        ("NEGATION", "EXCLUDED", ["NEGATION"], ["exceptions"]),
        ("FILTER", "EXCLUDED", ["EXCLUDED", "FILTER"], ["statement_type='filter'", "exceptions"]),
        ("BOUNDARY", "REQUIRED", ["BOUNDARY"], ["boundary"]),
        ("UNIT", "REQUIRED", ["UNIT"], ["unit", "precision", "grain"]),
        ("PERIOD", "REQUIRED", ["PERIOD"], ["effective_from", "effective_to"]),
    ],
)
def test_classification_repair_preserves_qualifications(kind, polarity, kinds, guidance):
    defect = classification_defect(kind, polarity)
    assert defect["required_obligation_kinds"] == kinds
    instruction = defect["repair_instruction"]
    assert all(term in instruction for term in guidance)
    for invalid in ("condition", "unit", "period", "negation"):
        assert f"statement_type='{invalid}'" not in instruction


def test_unattributed_loss_does_not_borrow_a_distorted_obligation():
    defect = classification_defect("FORMULA", attributed=False)
    assert "required_obligation_kinds" not in defect
    assert "obligation_aliases" not in defect
    assert defect["repair_instruction"] == (
        "Replace the narrative statement_type with an appropriate structured rule "
        "(definition, formula, enum, filter, boundary, or exception) preserving all "
        "supported qualifications and evidence references."
    )


def test_extract_repairs_narrative_formula_despite_two_pass_votes(kb):
    engine, settings, run = setup(kb)
    models = semantic_batches.platform(engine, settings)
    source = frozen_source(FORMULA)
    key = source["id"]
    stages = []
    audits = []

    def run_call(stage, packet, keys, *, validate, **kwargs):
        stages.append(stage)
        assert keys == [key]
        rule = dict(target=run.target, statement_type="scenario", assertion=FORMULA)
        if stage == "repair":
            payload = json.loads(json.loads(packet)["messages"][1]["content"])
            defects = payload["defects"][key]
            assert defects
            for defect in defects:
                assert_formula_repair(defect)
            rule.update(
                statement_type="formula",
                object=run.target,
                formula=FORMULA,
                business_domain="交易",
                applicable_scope="运营订单",
            )
        return validate(dict(claims=[dict(source_id=key, lines=[7, 7], rule=rule)]), set()), False

    def run_calls_parallel(specs):
        replies = []
        for spec in specs:
            if spec["stage"].startswith("inv_"):
                obligation = dict(kind="FORMULA", polarity="REQUIRED", evidence=dict(lines=[7, 7]))
                answer = dict(inventories=[dict(source_id=key, obligations=[obligation])])
            else:
                audits.append(spec["role"])
                covered = dict(obligation_id="o1", disposition="COVERED", claim_ids=["r1"])
                vote = dict(source_id=key, verdict="PASS", dispositions=[covered])
                answer = dict(verdicts=[vote])
            replies.append((spec["validate"](answer), False))
        return replies

    journal = SimpleNamespace(
        calls=SimpleNamespace(
            run=run, models=models, policy=semantic_batches.platform_policy(engine, settings)
        ),
        run_call=run_call,
        run_calls_parallel=run_calls_parallel,
    )
    (packed,) = verify.plan(run.target, [source], models)
    verified, issues = verify.extract(journal, packed, {})
    assert stages == ["extract", "repair"]
    assert audits == ["verifier_1", "verifier_2"] * 2
    assert not issues
    (rule,) = verified[key]
    assert (rule.statement_type, rule.object, rule.formula) == ("formula", run.target, FORMULA)


def test_claim_and_pending_are_mutually_exclusive():
    source = frozen_source(FORMULA)
    key = source["id"]
    rule = dict(statement_type="scenario", target="Metric", assertion=FORMULA)
    answer = wire.Stage2ExtractWireV3(
        claims=[dict(source_id=key, lines=[7, 7], rule=rule)],
        pending=[dict(source_id=key, reason="unresolved")],
    )
    with pytest.raises(ValueError, match="INVALID_PENDING"):
        wire.normalize_extract_with_validation(answer, wire.Stage2EvidenceIndex([source]))


def test_empty_claim_aliases_require_missing_and_reject_invented_claim():
    prompt = " ".join(verify._ASSESS.split())
    assert "allowed_claim_aliases is empty" in prompt
    assert "MISSING with claim_ids=[]" in prompt
    assert "dispositions=[]" in prompt
    source = frozen_source(FORMULA)
    key = source["id"]
    inventory = SourceObligationInventory(
        source_id=key,
        obligations=[dict(id="item", kind="FORMULA", polarity="REQUIRED", source_span=FORMULA)],
    )
    covered = dict(obligation_id="o1", disposition="COVERED", claim_ids=["r1"])
    vote = dict(source_id=key, verdict="PASS", dispositions=[covered])
    with pytest.raises(ValueError, match="UNKNOWN_ALIAS"):
        materialize_audit_v3(
            AuditWireV3(verdicts=[vote]),
            role="verifier_1",
            sources=wire.Stage2EvidenceIndex([source]),
            inventories={key: inventory},
            claim_aliases={key: {}},
        )
    missing_vote = dict(
        source_id=key,
        verdict="FAIL_REPAIRABLE",
        dispositions=[dict(obligation_id="o1", disposition="MISSING", claim_ids=[])],
        defects=[dict(code="MISSING_OBLIGATION", obligation_id="o1", evidence=dict(lines=[7, 7]))],
    )
    materialized = materialize_audit_v3(
        AuditWireV3(verdicts=[missing_vote]),
        role="verifier_1",
        sources=wire.Stage2EvidenceIndex([source]),
        inventories={key: inventory},
        claim_aliases={key: {}},
    )
    assert materialized.verdicts[0].dispositions[0].disposition == "MISSING"
    assert materialized.verdicts[0].dispositions[0].claim_ids == []
    empty_inv = SourceObligationInventory(source_id=key, obligations=[])
    empty_vote = dict(source_id=key, verdict="PASS", dispositions=[])
    empty_mat = materialize_audit_v3(
        AuditWireV3(verdicts=[empty_vote]),
        role="verifier_1",
        sources=wire.Stage2EvidenceIndex([source]),
        inventories={key: empty_inv},
        claim_aliases={key: {}},
    )
    assert empty_mat.verdicts[0].dispositions == []


def test_audit_to_repair_payload_disables_substring_guessing_for_classification_loss(kb):
    engine, settings, run = setup(kb)
    models = semantic_batches.platform(engine, settings)
    policy = semantic_batches.platform_policy(engine, settings)
    source = frozen_source("status = 1 in 2026")
    key = source["id"]
    batch = verify.materialize_stage2_extract_v3(
        run.target,
        [source],
        dict(
            claims=[
                dict(
                    source_id=key,
                    lines=[7, 7],
                    rule=dict(
                        statement_type="scenario",
                        target=run.target,
                        assertion="status = 1 in 2026",
                    ),
                )
            ]
        ),
    )
    idx = wire.Stage2EvidenceIndex([source])
    inv = SourceObligationInventory(
        source_id=key,
        obligations=[
            ObligationItem(
                id="f1",
                kind="FILTER",
                polarity="REQUIRED",
                source_span="status = 1 in 2026",
                value_or_operator="1",
            ),
            ObligationItem(
                id="p1",
                kind="PERIOD",
                polarity="REQUIRED",
                source_span="status = 1 in 2026",
                value_or_operator="2026",
            ),
        ],
    )
    for role in ("verifier_1", "verifier_2"):
        for obl in inv.obligations:
            idx.obligation_evidence[role, key, obl.id] = idx.resolve(
                key, verify.EvidencePointer(lines=[7, 7])
            )
    inventories = {"verifier_1": [inv], "verifier_2": [inv]}

    def run_calls_parallel(specs):
        replies = []
        for spec in specs:
            answer = dict(
                verdicts=[
                    dict(
                        source_id=key,
                        verdict="FAIL_REPAIRABLE",
                        dispositions=[
                            dict(obligation_id="o1", disposition="DISTORTED", claim_ids=["r1"]),
                            dict(obligation_id="o2", disposition="DISTORTED", claim_ids=["r1"]),
                        ],
                        defects=[
                            dict(
                                code="CLASSIFICATION_LOSS",
                                evidence=dict(lines=[7, 7]),
                                detail="r1 lost its period",
                            )
                        ],
                    )
                ]
            )
            replies.append((spec["validate"](answer), False))
        return replies

    journal = SimpleNamespace(
        calls=SimpleNamespace(run=run, models=models, policy=policy),
        run_calls_parallel=run_calls_parallel,
    )
    obligation_map = {}
    decision = verify._audit(
        journal, [source], batch, inventories, 0, idx, obligation_map=obligation_map
    )
    payload = wire.repair_payload(
        idx,
        [source],
        batch.model_dump(),
        decision,
        inventories=inventories,
        obligation_map=obligation_map,
    )
    loss_defects = [d for d in payload["defects"][key] if d["code"] == "CLASSIFICATION_LOSS"]
    assert loss_defects
    for defect in loss_defects:
        assert "required_obligation_kinds" not in defect
        assert "obligation_aliases" not in defect
        assert defect["repair_instruction"] == wire._GENERIC_RULE_REPAIR


def test_shared_signature_and_cross_source_aliases_fall_back_to_generic():
    src_a = frozen_source(FORMULA, first=7)
    src_b = frozen_source("AVG(x)", first=12)
    key_a, key_b = src_a["id"], src_b["id"]
    idx = wire.Stage2EvidenceIndex([src_a, src_b])
    inv_a = SourceObligationInventory(
        source_id=key_a,
        obligations=[
            ObligationItem(id="oa", kind="FORMULA", polarity="REQUIRED", source_span=FORMULA)
        ],
    )
    inv_b = SourceObligationInventory(
        source_id=key_b,
        obligations=[
            ObligationItem(id="ob", kind="FILTER", polarity="REQUIRED", source_span="AVG(x)")
        ],
    )
    d1 = AuditDefect(
        code="CLASSIFICATION_LOSS", severity="SUBSTANTIVE", claim_id="c1", quote=FORMULA
    )
    d2 = AuditDefect(
        code="CLASSIFICATION_LOSS", severity="SUBSTANTIVE", claim_id="c2", quote=FORMULA
    )
    d_cross = AuditDefect(code="CLASSIFICATION_LOSS", severity="SUBSTANTIVE", quote="AVG(x)")
    decision = SimpleNamespace(
        defects_by_source={key_a: [d1, d2], key_b: [d_cross]},
        repair_hints_by_source={key_a: [], key_b: []},
    )
    payload = wire.repair_payload(
        idx,
        [src_a, src_b],
        {},
        decision,
        inventories={"verifier_1": [inv_a, inv_b]},
        obligation_map=dict(
            by_defect_sig={
                (key_a, "CLASSIFICATION_LOSS", FORMULA, None): [("verifier_1", key_a, "oa")],
                (key_b, "CLASSIFICATION_LOSS", "AVG(x)", None): [("verifier_1", key_a, "oa")],
            }
        ),
    )
    for defect in payload["defects"][key_a]:
        assert "required_obligation_kinds" not in defect
        assert "obligation_aliases" not in defect
        assert defect["repair_instruction"] == wire._GENERIC_RULE_REPAIR
    cross_defect = payload["defects"][key_b][0]
    assert "required_obligation_kinds" not in cross_defect
    assert "obligation_aliases" not in cross_defect
    assert cross_defect["repair_instruction"] == wire._GENERIC_RULE_REPAIR
