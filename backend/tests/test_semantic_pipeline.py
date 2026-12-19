"""Run the S16 pipeline through a real S04 publication, with local model responses."""

import json

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import confirm, stage
from test_document_snapshots import kb as kb
from test_evidence_sources import scope

from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation.semantic_pipeline import analyze


def prepare(kb, count=1, unresolved=False, tails=None):
    client, settings = kb
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kw):
        data = generate(**kw)
        mention = data["mentions"][0]
        if not unresolved:
            mention["unresolved_terms"] = []
        mention["end_line"] = 2
        mention["summary_claim"] = next(
            line["text"] for line in kw["lines"] if line["line_no"] == 2
        )
        return data

    fake.generate_structured_candidates = candidates
    for i in range(count):
        confirm(client, settings, stage(client, tails[i] if tails else "", filename=f"rules{i}.md"))
    params = scope(client)
    run = ledger.discover(**params, target="有效订单", task_id="task")
    return params["engine"], settings, run


def reply(payload):
    defs = []
    coverage = []
    for i, source in enumerate(payload["sources"]):
        text = source["text"]
        rule = dict(
            target="有效订单",
            business_domain="机票",
            applicable_scope="运营订单",
            object="订单",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion=text,
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=["非测试单"] + (["不含税"] if "不含税" in text else []),
        )
        defs.append(dict(id=f"r{i}", source_id=source["id"], quote=text, rule=rule))
        coverage.append(dict(source_id=source["id"], rule_ids=[f"r{i}"]))
    return dict(
        core_definitions=defs,
        formulas_and_grains=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
        source_coverage=coverage,
    )


class Local:
    def __init__(self):
        self.requests = []

    def complete(self, **kwargs):
        body = json.loads(kwargs["request"])
        payload = json.loads(body["messages"][1]["content"])
        assert kwargs["api_key"] and kwargs["api_key"].encode() not in kwargs["request"]
        self.requests.append((body["model"], payload))
        return reply(payload)


def test_same_source_links_only_the_matching_statement_type(kb):
    client, settings = kb
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kwargs):
        data = generate(**kwargs)
        item = data["mentions"][0]
        item.update(
            end_line=2,
            statement_type="definition",
            summary_claim="有效订单需已出票且非测试单",
            unresolved_terms=[],
        )
        data["mentions"].append(
            dict(item, statement_type="filter", summary_claim="有效订单非测试单")
        )
        return data

    class TwoRules(Local):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            claim = result["core_definitions"][0]
            result["filters_and_exclusions"].append(
                dict(claim, id="filter", rule=dict(claim["rule"], statement_type="filter"))
            )
            result["source_coverage"][0]["rule_ids"].append("filter")
            return result

    fake.generate_structured_candidates = candidates
    confirm(client, settings, stage(client))
    params = scope(client)
    run = ledger.discover(**params, target="有效订单", task_id="task")
    result = analyze(params["engine"], settings, run.run_id, client=TwoRules())
    assert result.phase == "merged"
    with Session(params["engine"]) as db:
        evidence = db.scalar(select(ledger.Evidence).filter_by(run_id=run.run_id))
        assert len(evidence.rules) == len(evidence.mentions) == 2
        assert {r["rule"]["statement_type"]: r["mention_ids"] for r in evidence.rules} == {
            m["statement_type"]: [m["mention_id"]] for m in evidence.mentions
        }


def test_two_independent_extractions_merge_exact_rules(kb):
    engine, settings, run = prepare(kb, 2)
    client = Local()
    result = analyze(engine, settings, run.run_id, client=client)
    assert [m for m, _ in client.requests] == ["qwen-plus", "qwen-max"]
    assert client.requests[0][1] == client.requests[1][1]
    assert result.phase == "merged" and not result.blocker
    with Session(engine) as db:
        counts = ledger.coverage(db, run.run_id)
        assert counts["unique_rules"] == 1 and counts["merged"] == 2
        assert db.get(ledger.Run, run.run_id).proposal_id is None


@pytest.mark.parametrize("mode", ["missing", "disagree", "large", "unresolved"])
def test_incomplete_input_never_publishes_a_candidate(kb, mode):
    engine, settings, run = prepare(kb, unresolved=mode == "unresolved")

    class Bad(Local):
        def complete(self, **kw):
            answer = super().complete(**kw)
            if mode == "missing":
                answer["source_coverage"] = []
            elif mode == "disagree" and kw["model"] == "qwen-max":
                answer["core_definitions"][0]["rule"]["object"] = "有效订单"
            elif mode == "large":
                answer["extra"] = "a" * 9000
            return answer

    result = analyze(engine, settings, run.run_id, client=Bad())
    assert result.phase == "blocked" and result.blocker
    with Session(engine) as db:
        assert not ledger.coverage(db, run.run_id)["merged"]
        assert not db.get(ledger.Run, run.run_id).proposal_id
        assert db.scalar(select(ledger.Evidence)).reason


@pytest.mark.parametrize("mode", ["split", "tax", "tiny", "invalidated"])
def test_verifier_limits_and_cross_batch_review(kb, mode):
    tails = ["含税。", "不含税。"] if mode == "tax" else None
    engine, settings, run = prepare(kb, 2, tails=tails)
    limits = settings.platform_model_budgets
    current = limits["qwen-max"]
    limits["qwen-max"] = current.model_copy(update=dict(output=100 if mode == "tiny" else 1350))

    class Probe(Local):
        def complete(self, **kw):
            answer = super().complete(**kw)
            if mode == "invalidated":
                limits["qwen-max"] = current
            return answer

    client = Probe()
    result = analyze(engine, settings, run.run_id, client=client)
    assert len(client.requests) == {"tiny": 0, "invalidated": 1}.get(mode, 4)
    assert all(len(payload["sources"]) == 1 for _, payload in client.requests)
    assert result.phase == ("merged" if mode == "split" else "blocked")
    with Session(engine) as db:
        items = list(db.scalars(select(ledger.Evidence)))
        assert len(items) == 2
        if mode == "tax":
            assert {i.status for i in items} == {"CONFLICTED"}
        if mode == "split":
            assert ledger.coverage(db, run.run_id)["merged"] == 2


def test_conflict_in_one_window_keeps_both_sides(kb):
    engine, settings, run = prepare(kb, 2, tails=["含税。", "不含税。"])
    client = Local()
    result = analyze(engine, settings, run.run_id, client=client)
    assert len(client.requests) == 2
    assert result.phase == "blocked"
    with Session(engine) as db:
        items = list(db.scalars(select(ledger.Evidence)))
        assert len(items) == 2
        assert all(i.status == "CONFLICTED" and i.rules for i in items)


def test_disable_thinking_propagates_to_synthesis_requests_and_config(kb):
    from semantica_agent.modules.distillation import semantic_batches, synthesis_records

    engine, settings, run = prepare(kb, 1)
    default_models = semantic_batches.platform(engine, settings)
    assert all(
        "disable_thinking" not in m
        for m in synthesis_records.configuration(default_models)["models"]
    )

    settings.zone_a_disable_thinking_models = {"qwen-max"}
    disabled_models = semantic_batches.platform(engine, settings)
    assert [m.disable_thinking for m in disabled_models] == [False, True]
    cfg = synthesis_records.configuration(disabled_models)
    assert cfg["models"][0].get("disable_thinking") is None
    assert cfg["models"][1]["disable_thinking"] is True

    envelopes = []

    class Capture(Local):
        def complete(self, **kw):
            envelopes.append(json.loads(kw["request"]))
            return super().complete(**kw)

    result = analyze(engine, settings, run.run_id, client=Capture())
    assert result.phase == "merged"
    assert len(envelopes) == 2
    assert "thinking" not in envelopes[0]
    assert envelopes[1]["thinking"] == {"type": "disabled"}
