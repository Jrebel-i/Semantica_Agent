"""Versioned comparison requests and bounded extraction jobs."""

from functools import partial

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_phase2_checkpoints import jobs_for
from test_stage2_adaptive_execution import Adaptive, LeftFails, analyze, scenario
from test_synthesis_checkpoints import dispatch
from test_synthesis_router import ROOT
from test_wave8c_reducer_excerpts import RecordingJournal, _replay, _rules

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import semantic_reduce as reducer
from semantica_agent.modules.distillation import semantic_verify, synthesis
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.jobs.usecases import claim_job


@pytest.mark.parametrize("revision", [None, "reduce-tile-v1", "reduce-tile-v2", "reduce-tile-v3"])
def test_frozen_payloads(revision):
    journal = RecordingJournal()
    journal.calls.run.config["reducer_revision"] = revision
    rules = _rules(2)
    texts = {"0": "Alpha", "1": "Beta"}
    assert not reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)[1]
    assert _replay(journal, rules, texts)
    if revision == "reduce-tile-v3":
        assert not _replay(journal, rules, {"0": "changed", "1": "Beta"})
    # Captured from the original reducer on 7372708.
    expected = (
        "339217ee2f3c4ddb1f9c6c7e99df8ce57260f67ef4fc2c844fcb60f6de1ed6ea"
        if revision == "reduce-tile-v3"
        else "4fcdacc85c71b20a06479d4752f6cfb629a3add4d4e12f4d923dcb7fc8a566e9"
    )
    for _, _, payload in journal.requests:
        assert records.digest(payload) == expected


def test_v4_context_is_bound_to_receipt_without_suppressed_text():
    journal = RecordingJournal()
    assert journal.calls.run.config["reducer_revision"] == "reduce-tile-v4"
    rules = _rules(2)
    texts = {"0": "hidden_column", "1": "A" * 250 + " private_field"}
    assert not reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)[1]
    assert len(journal.requests) == 3
    payload = journal.requests[0][2]
    assert "source_excerpts" not in payload
    assert b"hidden_column" not in records.encoded(payload)
    assert b"private_field" not in records.encoded(payload)
    context = payload["comparison_context"]
    assert context == {"roles": "DD"}
    assert _replay(journal, rules, texts)
    (group, _, keys, edges), votes = journal.receipts.popitem()
    context["roles"] = "RD"
    journal.receipts[group, records.digest(payload), keys, edges] = votes
    assert not _replay(journal, rules, texts)
    journal.receipts.clear()
    journal.receipts[group, records.digest(payload), keys, ((keys[0], "unknown"),)] = votes
    assert not _replay(journal, rules, texts)


@pytest.mark.parametrize(
    "left,right,distinct,operator",
    [
        ("- name: `A`", "- identifier: `B`", True, True),
        ("name: A", "identifier: B", True, True),
        (
            "| col_a <= STR_TO_TIME('<t>', '%Y') | note |",
            "| col_b <= STR_TO_TIME('<t>', '%Y') | note |",
            True,
            True,
        ),
        ("x = A", "y = B", True, True),
        ("x > 0", "y < 1", True, False),
        ("x > 0", "x < 5", False, False),
    ],
)
def test_facet_flags_do_not_decide_relations(left, right, distinct, operator):
    rules = _rules(2)
    for key, text in zip(rules, (left, right), strict=True):
        changes = {"assertion": text}
        if ">" in left or "<=" in left:
            changes.update(statement_type="filter", conditions=[text])
        rules[key] = [rules[key][0].model_copy(update=changes)]
    journal = RecordingJournal()
    assert not reducer.reduce_rules_v2(rules, journal=journal)[1]
    assert len(journal.requests) == 3
    for _, _, payload in journal.requests:
        ctx = payload["comparison_context"]
        assert ([0, 1] in ctx.get("distinct_facet_pairs", [])) is distinct
        assert ([0, 1] in ctx.get("same_op_pairs", [])) is operator
    assert _replay(journal, rules)


def test_v4_compact_context_preserves_29_rule_default_window_capacity():
    journal = RecordingJournal()
    # Full 64-hex source fingerprints + distinct 300-byte excerpts under default 12k limit.
    base = _rules(29)
    rules = {f"{int(k):064x}": v for k, v in base.items()}
    excerpt_body = (
        "统计有效订单时，按支付日期确定归属月份，退款和撤销订单不计入当月成交金额。"
        "订单完成后，按实际支付金额合计，优惠金额单独统计。若发生部分退款，仅扣减已退款金额。"
    )
    texts = {k: f"Facet {int(k, 16):02d} " + excerpt_body for k in rules}
    reps, blocked = reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    assert not blocked and len(reps) == 29
    assert _replay(journal, rules, texts)


def test_shorthand_and_complete_aggregation_remain_subject_to_three_votes():
    rules = _rules(2)
    rules["0"] = [rules["0"][0].model_copy(update={"assertion": "Sum"})]
    rules["1"] = [rules["1"][0].model_copy(update={"assertion": "Sum of x", "formula": "SUM(x)"})]
    journal = RecordingJournal()
    journal.verdict = lambda *args: "EQUIVALENT"
    reps, blocked = reducer.reduce_rules_v2(rules, journal=journal)
    assert not blocked and len({r.assertion for r in reps.values()}) == 1
    assert len(journal.requests) == 3
    payload = journal.requests[0][2]
    assert set(payload["comparison_context"]["roles"]) == {"D", "C"}
    assert "shorthand" in payload["relation_definitions"]["EQUIVALENT"]
    assert _replay(journal, rules)


@pytest.mark.parametrize("dissent", ["INSUFFICIENT_EVIDENCE", "CONTRADICTORY"])
def test_third_vote_blocks_automatic_resolution(dissent):
    journal = RecordingJournal()
    journal.verdict = lambda a, b, role: dissent if role == "verifier_2" else "COMPLEMENTARY"
    rules = _rules(2)
    _, blocked = reducer.reduce_rules_v2(rules, journal=journal)
    assert blocked == dict.fromkeys(rules, reducer._REVIEW)
    assert not _replay(journal, rules)
    journal.calls.models.pop()
    with pytest.raises(reducer.ReducerProtocolError):
        reducer.reduce_rules_v2(rules, journal=journal)
    assert len(journal.requests) == 3


def test_conflicting_predicates_keep_precedence_over_indeterminate_pairs():
    rules = _rules(3)
    for key, text in zip(rules, ("x > 1", "x <= 1", "y > 1"), strict=True):
        changes = {"statement_type": "filter", "assertion": text}
        rules[key] = [rules[key][0].model_copy(update=changes)]
    journal = RecordingJournal()
    journal.verdict = lambda *args: "INSUFFICIENT_EVIDENCE"
    assert reducer.reduce_rules_v2(rules, journal=journal)[1] == {
        "0": reducer._CONFLICT,
        "1": reducer._CONFLICT,
        "2": reducer._REVIEW,
    }
    assert not _replay(journal, rules)


@pytest.mark.parametrize("historical", [True, False])
def test_extract_instruction_identity_on_resume(kb, monkeypatch, historical):
    case = scenario(kb, 7)
    _, settings, run = case
    settings.synthesis_map_batches_per_job = 1
    gateway = Adaptive(fail=None)
    corrections = {"incomplete": "A"}
    with monkeypatch.context() as initial:
        initial.setattr(
            semantic_verify,
            "_EXTRACT_CORRECTIONS",
            None if historical else corrections,
            raising=False,
        )
        if historical:
            initial.setattr(
                records,
                "configuration",
                partial(records.configuration, reducer_revision="reduce-tile-v3"),
            )
        first = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    monkeypatch.setattr(semantic_verify, "_EXTRACT_CORRECTIONS", {"incomplete": "B"}, raising=False)
    done = analyze(case, gateway, job=dispatch(kb[0], first, "resume"))
    if historical:
        assert done.phase == "merged" and done.config["reducer_revision"] == "reduce-tile-v3"
        assert "extract_corrections" not in done.config
    else:
        assert first.config["extract_corrections"] == records.digest(corrections)
        assert done.phase == "blocked" and done.blocker_code == "STALE_EXECUTION_CONFIG"
        assert gateway.sizes("extract") == [6]


class SplitFirstRoot(Adaptive):
    def result(self, stage, keys, answer):
        if stage == "extract" and keys[0] == self.requests[0][1][0] and len(keys) > 1:
            raise synthesis.OutputCapacityError("wire_bytes")
        return answer


@pytest.mark.parametrize("terminal", [False, True])
def test_twenty_sources_split_budget_and_paginated_evidence(kb, terminal):
    case = scenario(kb, 20)
    engine, settings, run = case
    settings.synthesis_map_batches_per_job = 6
    settings.synthesis_auto_continue = True
    settings.synthesis_max_continuations = 1
    gateway = LeftFails() if terminal else SplitFirstRoot()
    job = dispatch(kb[0], run, "start")
    first = analyze(case, gateway, job=job)
    assert gateway.sizes("extract") == [6, 3, 1, 2, 3, 6]
    assert first.usage["batches"] == 6
    with Session(engine) as db:
        plan = db.scalars(select(records.BatchRecord).filter_by(stage="map_plan")).one()
        roots = [root["inputs"] for root in plan.result["roots"]]
        assert list(map(len, roots)) == [6, 6, 6, 2]
        queued = [j.job_id for j in jobs_for(db, run) if j.job_id != job.job_id]
    if terminal:
        assert first.phase == "blocked" and first.continuation_count == 0 and not queued
        done = first
    else:
        assert first.phase == "queued" and first.continuation_count == 1
        (next_id,) = queued
        done = analyze(case, gateway, job=claim_job(engine, next_id))
        assert done.phase == "merged" and done.usage["batches"] == 8
        assert gateway.sizes("extract") == [6, 3, 1, 2, 3, 6, 6, 2]
    items = []
    for page in range(1, 5):
        response = kb[0].get(
            ROOT + run.run_id + "/evidence",
            params=dict(page=page, page_size=6, expected_version=done.version),
        )
        assert response.status_code == 200
        items.extend(response.json()["data"]["items"])
    assert len(items) == 20
    assert {item["fingerprint"] for item in items} == set().union(*roots)
    assert sum(item["status"] == "PENDING" for item in items) == (9 if terminal else 0)


def test_unconfirmed_dispatch_prevents_continuation(kb):
    class Unknown(Adaptive):
        def result(self, stage, keys, answer):
            if stage == "extract":
                raise TimeoutError
            return answer

    case = scenario(kb, 2)
    engine, settings, run = case
    settings.synthesis_auto_continue = True
    settings.synthesis_map_batches_per_job = 1
    gateway = Unknown()
    done = analyze(case, gateway, job=dispatch(kb[0], run, "start"))
    assert done.phase == "blocked" and done.continuation_count == 0
    assert gateway.sizes("extract") == [2]
    with Session(engine) as db:
        assert records.uncertain_summary(db, done)[0] == 1
        with pytest.raises(AppError) as error:
            records.reconcile(db, done, ack=False)
        assert error.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
