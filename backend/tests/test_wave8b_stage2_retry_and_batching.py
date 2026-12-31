import json
from dataclasses import replace
from functools import partial
from hashlib import sha256

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from stage2_wire_fixtures import source_text
from test_document_snapshots import kb as kb
from test_stage2_adaptive_execution import Adaptive, analyze, scenario
from test_synthesis_checkpoints import dispatch

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import (
    budget_ledger,
    semantic_batches,
    semantic_reduce,
    semantic_verify,
)
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run
from semantica_agent.request_budget import BudgetError, ModelBudget
from semantica_agent.semantic_audit import planning


def payload(packet):
    return json.loads(json.loads(packet)["messages"][1]["content"])


class InventoryGateway(Adaptive):
    def __init__(self, code, *, timeout=False):
        super().__init__(fail=None)
        self.code = code
        self.packets = {"inv_1": [], "inv_2": []}
        self.timeout = timeout

    def complete(self, *, request, model, **kwargs):
        envelope = json.loads(request)
        if "InventoryWireV3" in envelope["messages"][0]["content"]:
            stage = "inv_2" if model == "second" else "inv_1"
            packets = self.packets[stage]
            packets.append(request)
            if self.timeout and stage == "inv_1" and "correction" in payload(request):
                raise TimeoutError
            # The shared reply fixture accepts only the original blind inputs.
            data = payload(request)
            data.pop("correction", None)
            envelope["messages"][1]["content"] = json.dumps(data)
            request = json.dumps(envelope).encode()
        return super().complete(request=request, model=model, **kwargs)

    def result(self, stage, keys, answer):
        if not self.code or stage not in self.packets:
            return answer
        if self.timeout:
            reject = stage == "inv_1" and keys == self.requests[0][1][:3]
        else:
            reject = len(self.packets[stage]) == 1
        if reject:
            item = answer["inventories"][0]["obligations"][0]
            item["value_or_operator"] = "__absent__"
            if self.code == "duplicate_value_source":
                item["value_ref"] = "v1"
        return answer


@pytest.mark.parametrize("code", ["duplicate_value_source", "ungrounded_literal"])
def test_inventory_retry_is_accounted_once_per_role(kb, code):
    case = scenario(kb, 2)
    gateway = InventoryGateway(code)
    done = analyze(case, gateway)
    assert done.phase == "merged" and done.usage["batches"] == 1
    with Session(case[0]) as db:
        receipts = {r.attempt_id: r for r in db.scalars(select(budget_ledger._Reservation))}
        assert len(receipts) == done.usage["requests"]
        for stage, packets in gateway.packets.items():
            first, retry = packets
            original, corrected = payload(first), payload(retry)
            correction = corrected.pop("correction", None)
            assert correction and correction["failure_code"] == code
            assert "Preserve every obligation." in correction["instruction"]
            assert original == corrected
            row = db.scalars(select(records.BatchRecord).filter_by(stage=stage)).one()
            assert row.state == "verified" and row.attempts[0]["outcome"] == "retry_validation"
            for attempt, packet in zip(row.attempts, packets, strict=True):
                assert attempt["request_sha256"] == sha256(packet).hexdigest()
                receipt = receipts[attempt["request_id"]]
                assert receipt.settled_at and receipt.reserved["input_tokens"] == len(packet)
                assert not receipt.reserved["batches"]


@pytest.mark.parametrize(
    "reason", ["duplicate_value_source", "schema:value_error:inventories.obligations"]
)
def test_resume_rebuilds_retry_from_checkpoint(kb, monkeypatch, reason):
    from test_phase2_checkpoints import Crash

    case = scenario(kb, 2)
    gateway = InventoryGateway("duplicate_value_source")
    complete = records.Journal._complete

    def interrupt(self, key, *args, **kwargs):
        if key[1] == "inv_1" and not kwargs["valid"]:
            kwargs["error_reason"] = reason
            complete(self, key, *args, **kwargs)
            raise Crash
        return complete(self, key, *args, **kwargs)

    with monkeypatch.context() as stop:
        stop.setattr(records.Journal, "_complete", interrupt)
        with pytest.raises(Crash):
            analyze(case, gateway)
    assert analyze(case, gateway).phase == "merged"
    first, retry = gateway.packets["inv_1"]
    assert "correction" not in payload(first)
    assert payload(retry)["correction"]["failure_code"] == "duplicate_value_source"
    assert len(gateway.packets["inv_2"]) == 2


def test_inventory_retry_respects_audit_limit(kb, monkeypatch):
    checked = []
    check = ModelBudget.check_audit

    def limit(self, packet):
        if "correction" in payload(packet):
            checked.append(packet)
            raise BudgetError
        return check(self, packet)

    monkeypatch.setattr(ModelBudget, "check_audit", limit)
    gateway = InventoryGateway("ungrounded_literal")
    assert analyze(scenario(kb, 2), gateway).phase == "merged"
    assert checked
    for first, retry in gateway.packets.values():
        assert first == retry


def test_strict_inventory_uses_null_for_unused_fields(kb):
    from test_wave_g_stage_wiring import configured

    engine, settings, _ = scenario(kb, 1)
    model = configured(semantic_batches.platform(engine, settings)[1], "json_schema")
    packet = semantic_verify._verifier_request(model, "T", [], None, [])
    system = json.loads(packet)["messages"][0]["content"]
    assert "omit value_or_operator" not in system
    assert "Omit optional fields when absent." not in system
    assert "set value_or_operator to null unless it is an exact verbatim substring" in system
    assert "For required nullable fields, set absent values to null." in system
    assert "omit both optional value fields" not in system
    assert "set both value_ref and value_or_operator to null" in system


def test_stage2_limits_and_relation_prompt():
    assert planning.STAGE2_INITIAL_CEILINGS == {"extract": 6, "inventory": 3, "audit": 3}
    assert sha256(semantic_verify.PROMPTS[4].encode()).hexdigest() == (
        "634243c2bf51aba03d7297b1d6b914a5dfbc41a19487428e88ad791723e46f91"
    )


def test_legacy_inventory_receipt_with_request_id_replays(kb, monkeypatch):
    from test_phase2_checkpoints import Crash

    case = scenario(kb, 2)
    engine, _, _ = case
    gateway = InventoryGateway("ungrounded_literal")
    complete = records.Journal._complete
    configure = records.configuration

    def legacy_configuration(*args, **kwargs):
        config = configure(*args, **kwargs)
        config.pop("inventory_corrections", None)
        return config

    def interrupt(self, key, *args, **kwargs):
        result = complete(self, key, *args, **kwargs)
        if key[1] == "inv_1":
            raise Crash
        return result

    with monkeypatch.context() as stop:
        stop.setattr(records, "configuration", legacy_configuration)
        stop.setattr(records.Journal, "_complete", interrupt)
        with pytest.raises(Crash):
            analyze(case, gateway)
    with Session(engine) as db, db.begin():
        row = db.scalars(select(records.BatchRecord).filter_by(stage="inv_1")).one()
        (attempt,) = row.attempts
        assert attempt["request_id"] and attempt["outcome"] == "retry_validation"
        row.attempts = [{k: v for k, v in attempt.items() if k != "request_sha256"}]
    assert analyze(case, gateway).phase == "merged"
    first, retry = gateway.packets["inv_1"]
    assert "correction" not in payload(first) and "correction" in payload(retry)


def test_resume_preserves_v2_reducer_when_v3_is_current(kb, monkeypatch):
    case = scenario(kb, 7)
    _, settings, run = case
    settings.synthesis_map_batches_per_job = 1
    gateway = Adaptive(fail=None)
    with monkeypatch.context() as old:
        old.setattr(
            records,
            "configuration",
            partial(records.configuration, reducer_revision="reduce-tile-v2"),
        )
        first = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    assert first.config["reducer_revision"] == "reduce-tile-v2"
    monkeypatch.setattr(semantic_reduce, "REDUCER_REVISION", "reduce-tile-v3")
    done = analyze(case, gateway, job=dispatch(kb[0], first, "resume"))
    assert done.phase == "merged" and done.config["reducer_revision"] == "reduce-tile-v2"


def test_changed_correction_instructions_block_resume(kb, monkeypatch):
    case = scenario(kb, 7)
    _, settings, run = case
    settings.synthesis_map_batches_per_job = 1
    gateway = Adaptive(fail=None)
    first = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    monkeypatch.setitem(semantic_verify._INVENTORY_CORRECTIONS, "ungrounded_literal", "changed")
    resumed = analyze(case, gateway, job=dispatch(kb[0], first, "resume"))
    assert resumed.phase == "blocked" and resumed.blocker_code == "STALE_EXECUTION_CONFIG"
    assert gateway.sizes("extract") == [6]


def test_frozen_manifest_replays_original_groups(kb, monkeypatch):
    from test_wave_g_stage_wiring import configured

    resolve = semantic_batches.platform_policy

    def strict(*args, **kwargs):
        policy = resolve(*args, **kwargs)
        return replace(
            policy, verifiers=tuple(configured(m, "json_schema") for m in policy.verifiers)
        )

    monkeypatch.setattr(semantic_batches, "platform_policy", strict)
    case = scenario(kb, 8)
    engine, settings, run = case
    settings.synthesis_map_batches_per_job = 1
    gateway = Adaptive(fail=None)
    with monkeypatch.context() as old:
        old.setattr(
            semantic_verify, "DEFAULT_PARTITION_CAPS", dict(extract=7, inventory=5, audit=4)
        )
        old.setattr(semantic_verify, "inventory_prompt", lambda model: semantic_verify.PROMPTS[1])
        first = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    query = select(records.BatchRecord).filter_by(stage="map_plan")
    with Session(engine) as db:
        manifest = db.scalars(query).one().result
        assert [len(r["inputs"]) for r in manifest["roots"]] == [7, 1]
    monkeypatch.setattr(semantic_verify, "plan", lambda *a, **kw: pytest.fail("replanned"))
    done = analyze(case, gateway, job=dispatch(kb[0], first, "resume"))
    assert done.phase == "merged" and gateway.sizes("extract") == [7, 1]
    with Session(engine) as db:
        assert db.scalars(query).one().result == manifest


@pytest.mark.parametrize("repeat_invalid", [False, True])
def test_timeout_preserves_siblings_and_requires_reconciliation(kb, repeat_invalid):
    case = scenario(kb, 7)
    engine, settings, run = case
    settings.stage2_partial_quarantine_enabled = True
    gateway = InventoryGateway("ungrounded_literal", timeout=True)
    first = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    assert first.phase == "blocked" and first.blocker_code == "EXTRACTION_INCOMPLETE"
    with Session(engine) as db, db.begin():
        live = db.get(Run, run.run_id)
        assert records.uncertain_summary(db, live)[0] == 1
        with pytest.raises(AppError) as exc:
            records.reconcile(db, live, ack=False)
        assert exc.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
        sent = db.scalars(select(records.BatchRecord).filter_by(state="sent")).one()
        assert sent.stage == "inv_1"
        assert sent.attempts[-1]["validation_parent"] == sent.attempts[0]["request"]
        siblings = db.scalars(select(records.BatchRecord).filter_by(stage="inv_2")).all()
        assert len(siblings) == 3 and all(r.state == "verified" for r in siblings)
        evidence = db.scalars(select(Evidence).filter_by(run_id=run.run_id)).all()
        assert sum(e.status in ("VERIFIED", "MERGED") for e in evidence) == 1
        assert all(e.status != "QUARANTINED" for e in evidence)
        records.reconcile(db, live, ack=True)
    resumed = InventoryGateway("ungrounded_literal" if repeat_invalid else None)
    done = analyze(case, resumed, job=dispatch(kb[0], first, "resume"))
    assert resumed.packets["inv_1"][:1] == [
        p for p in gateway.packets["inv_1"] if "correction" in payload(p)
    ]
    assert done.phase == "merged"
    assert not resumed.sizes("extract") and not resumed.sizes("inv_2")
    sizes = resumed.sizes("inv_1")
    assert sizes[0] == 3 and sorted(sizes[1:]) == ([1, 2] if repeat_invalid else [])


def test_correction_after_protocol_downgrade(kb, monkeypatch):
    from test_wave_g_stage_wiring import all_stages, reject

    monkeypatch.setattr(
        semantic_batches, "platform_policy", all_stages(semantic_batches.platform_policy)
    )

    class Strict(InventoryGateway):
        def complete(self, *, request, **kwargs):
            body = json.loads(request)
            if "InventoryWireV3" in body["messages"][0]["content"] and "thinking" in body:
                raise reject("thinking")
            return super().complete(request=request, **kwargs)

    gateway = Strict("duplicate_value_source")
    case = scenario(kb, 2)
    assert analyze(case, gateway).phase == "merged"
    for first, retry in gateway.packets.values():
        assert "thinking" not in json.loads(retry)
        assert "correction" not in payload(first)
        assert payload(retry)["correction"]["failure_code"] == "duplicate_value_source"


@pytest.mark.parametrize("timeout", [False, True])
def test_corrected_inventory_survives_protocol_rejection(kb, monkeypatch, timeout):
    from test_wave_g_stage_wiring import all_stages, reject

    monkeypatch.setattr(
        semantic_batches, "platform_policy", all_stages(semantic_batches.platform_policy)
    )
    attempts = []

    class RejectCorrection(InventoryGateway):
        def complete(self, *, request, model, **kwargs):
            body = json.loads(request)
            if model != "second" and "InventoryWireV3" in body["messages"][0]["content"]:
                attempts.append(request)
                if len(attempts) == 2:
                    raise reject("thinking")
                if timeout and len(attempts) == 3:
                    raise TimeoutError
            return super().complete(request=request, model=model, **kwargs)

        def result(self, stage, keys, answer):
            if stage == "inv_1" and len(keys) == 2:
                answer["inventories"][0]["obligations"][0]["value_or_operator"] = "__absent__"
            return answer

    case = scenario(kb, 2)
    engine, _, run = case
    gateway = RejectCorrection(None)
    done = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    if timeout:
        assert done.phase == "blocked"
        with Session(engine) as db, db.begin():
            records.reconcile(db, db.get(Run, run.run_id), ack=True)
        done = analyze(case, gateway, job=dispatch(kb[0], done, "resume"))
        assert attempts[3] == attempts[1]
    assert done.phase == "merged"
    assert "thinking" in json.loads(attempts[1]) and "thinking" not in json.loads(attempts[2])
    assert payload(attempts[1])["correction"]["failure_code"] == "ungrounded_literal"
    assert payload(attempts[2]) == payload(attempts[1])
    assert gateway.sizes("inv_1") == [2, 2, 1, 1]
    with Session(engine) as db:
        query = select(records.BatchRecord).filter_by(stage="inv_1", state="rejected")
        row = db.scalars(query).one()
        original, rejected, *retries = row.attempts
        assert rejected["outcome"] == "protocol_rejected"
        assert retries[0]["request_sha256"] == rejected["fallback_sha256"]
        assert all(a["validation_parent"] == original["request"] for a in retries)
        assert retries[-1]["outcome"] == "split"
        if timeout:
            assert retries[0]["reconciled"] and retries[-1]["version"] > rejected["version"]


def test_reducer_receives_frozen_texts(kb, monkeypatch):
    gateway = Adaptive(fail=None)
    observed = []
    reduce = semantic_reduce.reduce_rules_v2

    def capture(*args, journal, **kwargs):
        observed.append(getattr(journal, "source_texts", None))
        return reduce(*args, journal=journal, **kwargs)

    monkeypatch.setattr(semantic_reduce, "reduce_rules_v2", capture)
    assert analyze(scenario(kb, 2), gateway).phase == "merged"
    sources = gateway.calls[0][2]["sources"]
    assert observed == [{s["id"]: source_text(s) for s in sources}]
