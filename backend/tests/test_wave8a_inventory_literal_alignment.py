from copy import deepcopy
from hashlib import sha256
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_stage1_obligation_repair import resume, stop_after_retry
from test_stage1_semantic_v2 import MODELS, run, second
from test_stage1_semantic_v2 import env as env
from test_stage1_wave_b import span

from semantica_agent.modules.distillation import semantic_verify
from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents.checkpoints import _repair_retry_reason
from semantica_agent.semantic_audit.diagnostics import (
    classify_validation_error,
    is_repair_correction_code,
)
from semantica_agent.semantic_audit.wire import (
    INVENTORY_LITERAL_GUIDANCE,
    InventoryWireV3,
    WireObligation,
)

FACT = dict(kind="FACT", polarity="REQUIRED", evidence=dict(lines=[1, 1]))


@pytest.mark.parametrize("ref,value", [("l1", None), (None, "1"), (None, None)])
def test_single_or_absent_literal(ref, value):
    item = WireObligation(**FACT, value_ref=ref, value_or_operator=value)
    assert (item.value_ref, item.value_or_operator) == (ref, value)


@pytest.mark.parametrize("nested", [False, True])
def test_duplicate_literal_is_rejected_with_specific_diagnostic(nested):
    item = dict(FACT, value_ref="l1", value_or_operator="1")
    with pytest.raises(ValidationError, match="DUPLICATE_VALUE_SOURCE") as error:
        if nested:
            InventoryWireV3(inventories=[dict(source_id="s1", obligations=[item])])
        else:
            WireObligation(**item)
    reason = classify_validation_error(error.value)
    assert reason == "duplicate_value_source"
    assert is_repair_correction_code(reason)


def test_inventory_guidance_for_required_nullable_fields():
    guidance = INVENTORY_LITERAL_GUIDANCE
    assert "value_ref and value_or_operator are mutually exclusive" in guidance
    assert "unused field to null" in guidance
    assert "both to null" in guidance
    assert "same literal" in guidance
    for prompts in (migration.PROMPTS, migration._KNOWLEDGE_PROMPTS):
        assert guidance in prompts["inventory"]


def test_relation_prompt_is_unchanged():
    assert sha256(semantic_verify.PROMPTS[4].encode()).hexdigest() == (
        "634243c2bf51aba03d7297b1d6b914a5dfbc41a19487428e88ad791723e46f91"
    )


@pytest.mark.parametrize("reason", ["duplicate_value_source", "ungrounded_literal"])
@pytest.mark.parametrize("stage", ["inventory", "inventory_w1"])
def test_inventory_retry_is_gated_by_protocol_and_error(stage, reason):
    data = {"diagnostic": {"reason": reason}}
    assert _repair_retry_reason(stage, "MODEL_RESPONSE_INVALID", data) == reason
    assert _repair_retry_reason(stage, "MODEL_RESPONSE_INVALID", data, legacy=True) is None
    assert _repair_retry_reason(stage, "MODEL_WINDOW_EXCEEDED", data) is None
    assert _repair_retry_reason("audit_w1", "MODEL_RESPONSE_INVALID", data) is None


def test_duplicate_retry_preserves_batch_across_resume(env, monkeypatch):
    client, settings, gateway = env
    settings.zone_a_partial_quarantine_enabled = True
    second(client)
    original = gateway.call_semantic_stage
    calls = []

    def respond(*, stage, model, payload, **kwargs):
        answer = original(stage=stage, model=model, payload=payload, **kwargs)
        if stage.startswith("inventory") and model == MODELS[1]:
            calls.append((deepcopy(payload), kwargs.get("execution")))
            assert len(answer["inventories"]) == 2
            item = answer["inventories"][0]["obligations"][0]
            item.update(value_ref="l1" if len(calls) == 1 else None, value_or_operator="1")
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, _ = run(env, "# A 1\n# B 2")
    assert len(calls) == 1
    task, audit = resume(env, task)
    assert audit is not None, task
    (first, execution), (second_payload, retry_execution) = calls
    correction = second_payload.pop("correction")
    assert correction["failure_code"] == "duplicate_value_source"
    instruction = correction["instruction"]
    assert "value_ref and value_or_operator are mutually exclusive" in instruction
    assert "both to null" in instruction and "Preserve every obligation" in instruction
    assert second_payload == first and "correction" not in first
    assert execution == retry_execution and execution is not None
    assert not audit["verification_diffs"]
    assert "quarantine_denial_reason" not in audit["semantic_audit"]
    assert resume(env, task)[1] is not None
    assert len(calls) == 2


@pytest.mark.parametrize("enabled", [False, True])
def test_questions_block_partial_quarantine(env, monkeypatch, enabled):
    client, settings, gateway = env
    settings.zone_a_partial_quarantine_enabled = enabled
    second(client)
    original = gateway.call_semantic_stage

    def respond(*, stage, model, **kwargs):
        answer = original(stage=stage, model=model, **kwargs)
        if stage == "extract":
            answer["questions"] = [
                dict(
                    category="formula",
                    question="A or B?",
                    impact="A differs from B",
                    left_line=1,
                    right_line=2,
                )
            ]
        if model == MODELS[2]:
            for vote in answer.get("verdicts", []):
                if vote["source_id"] == "p1_s2":
                    vote.update(
                        verdict="FAIL_BLOCKING",
                        dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                    )
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", respond)
    task, audit = run(env, "# A\n# B")
    assert task["stage"] == "verify_warning" and not task["partial_quarantine"]
    assert audit["verification_diffs"] and not task["candidate_manifest_sha256"]
    receipt = audit["semantic_audit"]
    if enabled:
        assert receipt["quarantine_denial_reason"] == "business_questions_present"
    else:
        assert "quarantine_denial_reason" not in receipt


@pytest.mark.parametrize(
    "reason",
    [
        None,
        "non_quarantinable_defect",
        "diff_source_mismatch",
        "quorum_mismatch",
        "source_span_mismatch",
        "incomplete_verdict",
        "warning_outside_quarantined_batches",
        "unanchored_mention",
        "blocked_physical_mapping",
        "no_remaining_mentions",
    ],
)
def test_quarantine_only_changes_receipt_on_denial(reason):
    a, b = span("a", "A"), span("b", "B", 2)
    decision = SimpleNamespace(accepted_source_ids={"a"})
    outcome = SimpleNamespace(spans=[a, b], decision=decision)
    votes = {"a": {"verdict": "PASS"}, "b": {"verdict": "FAIL_BLOCKING"}}
    receipt = dict(verifier_verdicts={"v": votes}, quorum_required=1)
    diff = dict(source_id="b", code="MISSING_OBLIGATION", message="detail")
    audited = dict(
        semantic_audit=receipt,
        verification_diffs=[diff],
        pending_verification_items=[],
        final_status="verify_warning",
    )
    row = dict(section_id="section", start_line=1, end_line=1)
    generated = dict(mentions=[row], candidates=[])
    owners = [(1, a, "mentions", row)]
    verified = [(1, a, row)]
    warnings = {1}
    if reason == "non_quarantinable_defect":
        diff["code"] = "UNKNOWN"
    elif reason == "diff_source_mismatch":
        audited["pending_verification_items"].append(dict(diff, source_id="a"))
    elif reason == "quorum_mismatch":
        receipt["quorum_required"] = 2
    elif reason == "source_span_mismatch":
        outcome.spans.remove(b)
    elif reason == "incomplete_verdict":
        votes["b"]["verdict"] = "INCOMPLETE"
    elif reason == "warning_outside_quarantined_batches":
        warnings.add(2)
    elif reason == "unanchored_mention":
        row["section_id"] = "other"
    elif reason == "blocked_physical_mapping":
        row["physical_mapping_blocked"] = True
    elif reason == "no_remaining_mentions":
        verified.clear()
    before = deepcopy((audited, generated))
    migration._apply_quarantine(
        audited, generated, [(1, None, outcome)], owners, verified, warnings
    )
    if reason is None:
        assert audited["partial_quarantine"] and diff["quarantined"]
        assert audited["verified_mentions"] == [row]
        assert "quarantine_denial_reason" not in receipt
    else:
        assert receipt.pop("quarantine_denial_reason") == reason
        assert (audited, generated) == before
