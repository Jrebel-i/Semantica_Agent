import json
from collections import Counter

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_native_plan import physical_item
from test_phase2_checkpoints import Crash, jobs_for
from test_semantic_pipeline import prepare, reply
from test_sql_variant_integration import TABLE, setup_release
from test_sql_variant_integration import sources as sources
from test_sql_variant_integration import warehouse as warehouse
from test_synthesis_checkpoints import dispatch

from semantica_agent.modules.distillation import semantic_pipeline
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_ledger import Evidence, Run
from semantica_agent.modules.jobs.usecases import claim_job
from semantica_agent.modules.operations.models import PlatformModelConfig


def setup(kb, count=1, dual=True, tails=None):
    engine, settings, run = prepare(kb, count, tails=tails)
    settings.stage2_verification_protocol = "semantic_v2"
    with Session(engine) as db, db.begin():
        config = db.get(PlatformModelConfig, "default")
        if dual:
            config.secondary_verify_model = "second"
            settings.platform_model_budgets["second"] = settings.platform_model_budgets[
                config.default_verify_model
            ]
    return engine, settings, run


class Gateway:
    def __init__(self, relation="EQUIVALENT", mutation=None, crash=False):
        self.calls = []
        self.relation = relation
        self.mutation = mutation
        self.crash = crash

    def complete(self, *, request, model, **kwargs):
        body = json.loads(request)
        system, user = body["messages"]
        payload = json.loads(user["content"])
        name = next(
            k
            for k in (
                "InventoryResponse",
                "SemanticAuditResponse",
                "ReduceRelationResponse",
                "BatchSemanticExtractV2",
            )
            if k in system["content"]
        )
        self.calls.append((model, name, payload))
        if name == "InventoryResponse":
            assert set(payload) == {"target", "sources"}
            assert all(set(s) == {"id", "text", "anchor"} for s in payload["sources"])
            return dict(
                inventories=[
                    dict(
                        source_id=s["id"],
                        obligations=[
                            dict(
                                id="o",
                                kind="EXCEPTION",
                                polarity="EXCLUDED",
                                source_span="非测试单",
                            )
                        ],
                    )
                    for s in payload["sources"]
                ]
            )
        if name == "SemanticAuditResponse":
            assert set(payload) == {"target", "sources", "primary_candidate", "own_inventory"}
            if self.crash and model == "second":
                self.crash = False
                raise Crash
            assert len(payload["own_inventory"]) == len(payload["sources"])
            return dict(
                verdicts=[
                    dict(
                        source_id=r["source_id"],
                        verdict="PASS",
                        dispositions=[]
                        if self.mutation in ("skip", "exception", "negation")
                        else [
                            dict(obligation_id="o", disposition="COVERED", claim_ids=r["rule_ids"])
                        ],
                    )
                    for r in payload["primary_candidate"]["source_coverage"]
                ]
            )
        if name == "ReduceRelationResponse":
            return dict(
                relations=[
                    dict(left_id=a, right_id=b, relation=self.relation) for a, b in payload["pairs"]
                ]
            )
        data = reply(payload)
        for i, c in enumerate(data["core_definitions"]):
            r = c["rule"]
            r["assertion"] = (
                "出票且非测试的订单有效" if not i else "有效订单指排除测试单后的出票订单"
            )
            if "不含税" in c["quote"]:
                r["assertion"] += "，不含税"
            if self.mutation == "skip":
                c["rule"] = dict(
                    target=r["target"],
                    statement_type="skip",
                    assertion="无业务信息",
                    business_domain=r["business_domain"],
                    applicable_scope=r["applicable_scope"],
                )
            if self.mutation in ("exception", "negation"):
                r.update(
                    assertion="已出票" if self.mutation == "exception" else "测试单有效",
                    exceptions=[],
                )
            if self.mutation == "comparison":
                r.update(statement_type="formula", assertion="金额 >= 100", formula="金额 >= 100")
                data["formulas_and_grains"].append(c)
                data["core_definitions"].remove(c)
            if self.mutation == "date":
                r.update(effective_from="2026-01-01")
        return data


@pytest.mark.parametrize("dual", [False, True])
def test_verified_paraphrases_merge_all_origins(kb, dual):
    engine, settings, run = setup(kb, 2, dual)
    gateway = Gateway()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "merged", (done.blocker, gateway.calls)
    assert done.config["rules"] == "semantic-v10" and done.config["protocol"] == "verify-v2"
    assert len(done.config["models"]) == 2 + dual
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert len(rows) == 2 and all(r.status == "MERGED" for r in rows)
        assert len({r.rules[0]["fingerprint"] for r in rows}) == 1
        stages = set(db.scalars(select(records.BatchRecord.stage)))
        assert {"reduce", "red_audit_1", "audit_1", "inv_1", "extract"} <= stages
        assert ("red_audit_2" in stages) == dual


@pytest.mark.parametrize(
    "relation,status",
    [
        ("CONTRADICTORY", "CONFLICTED"),
        ("INSUFFICIENT_EVIDENCE", "PENDING"),
        ("COMPLEMENTARY", "MERGED"),
    ],
)
def test_only_proven_conflict_is_conflicted(kb, relation, status):
    engine, settings, run = setup(kb, 2, tails=["含税", "不含税"])
    semantic_pipeline.analyze(engine, settings, run.run_id, client=Gateway(relation))
    with Session(engine) as db:
        assert [r.status for r in db.scalars(select(Evidence))] == [status, status]


@pytest.mark.parametrize("mutation", ["skip", "exception", "negation", "comparison", "date"])
def test_false_pass_only_gets_one_repair(kb, mutation):
    tail = {"comparison": "金额 > 100", "date": "2026-01-01 至 2026-02-01"}.get(mutation, "")
    engine, settings, run = setup(kb, tails=[tail])
    gateway = Gateway(mutation=mutation)
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "blocked"
    with Session(engine) as db:
        row = db.scalar(select(Evidence))
        assert row.status == "PENDING" and "核验未通过" in row.reason
        counts = Counter(db.scalars(select(records.BatchRecord.stage)))
        assert counts == dict(extract=1, inv_1=1, inv_2=1, audit_1=2, audit_2=2, repair=1)


def test_novel_layout_from_frozen_source_to_native_proposal(warehouse, sources):
    from semantica_agent.modules.distillation.evidence_identity import parse_statement
    from semantica_agent.modules.distillation.evidence_ledger import discover
    from semantica_agent.modules.distillation.native_plan import Claim
    from semantica_agent.modules.distillation.sql_variant_plan import extract_sql_variant_evidence
    from semantica_agent.modules.distillation.synthesis_draft import materialize

    client, _, factory, _ = warehouse
    engine = client.app.state.engine
    settings = client.app.state.settings
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kwargs):
        data = generate(**kwargs)
        lines = [r["text"] for r in kwargs["lines"] if 2 <= r["line_no"] <= 9]
        data["mentions"][0].update(end_line=9, summary_claim="\n".join(lines), unresolved_terms=[])
        return data

    fake.generate_structured_candidates = candidates
    doc = (
        f"每笔有效订单按业务范围汇总。来自 {TABLE}。\n"
        "|字段|主键|分类|\n|---|---|---|\n|名称|EventID|Category|\n"
        "固定 Category = 'A'，探索 Category = 'B'，示例 Category = 'C'。"
    )
    frozen, user, _ = setup_release(warehouse, document=doc, formula="SUM(Amount)")
    settings.stage2_verification_protocol = "semantic_v2"
    with factory.begin() as db:
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            config.default_verify_model
        ]
    run = discover(
        engine, settings, user_id=user, task_id="novel", frozen=frozen, target="有效订单"
    )

    class Novel(Gateway):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            if "inventories" in result:
                for inv in result["inventories"]:
                    inv["obligations"] = [
                        dict(
                            id="o",
                            kind="FILTER",
                            polarity="REQUIRED",
                            source_span="Category = 'A'",
                        )
                    ]
                return result
            if "core_definitions" in result:
                c = result["core_definitions"].pop()
                c["rule"].update(
                    statement_type="formula",
                    assertion="按有效订单金额汇总",
                    formula="SUM(Amount)",
                    exceptions=[],
                    unit="元",
                )
                result["formulas_and_grains"].append(c)
                result["physical_evidence"] = [physical_item()]
            return result

    gateway = Novel()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    assert done.phase == "merged", (done.blocker, gateway.calls)
    with factory.begin() as db:
        live = db.get(Run, done.run_id)
        row = db.scalar(select(Evidence).filter_by(run_id=live.run_id))
        statement = parse_statement(row.rules[0]["rule"])
        ev, _ = extract_sql_variant_evidence(Claim(statement, [row]), [])
        assert ev.required_filters == ["Category = 'A'"]
        materialize(db, live, settings=settings, user_id=user)
        assert live.proposal_id and live.phase == "merged", live.blocker
        assert row.rules[0]["destination"] == "metric"


def test_sycophantic_pass_cannot_drop_mandatory_exception(warehouse, sources):
    from semantica_agent.modules.distillation.evidence_ledger import discover

    client, _, factory, _ = warehouse
    engine = client.app.state.engine
    settings = client.app.state.settings
    fake = client.app.state.zone_a_migration_client
    generate = fake.generate_structured_candidates

    def candidates(**kwargs):
        data = generate(**kwargs)
        lines = [r["text"] for r in kwargs["lines"] if 2 <= r["line_no"] <= 9]
        data["mentions"][0].update(end_line=9, summary_claim="\n".join(lines), unresolved_terms=[])
        return data

    fake.generate_structured_candidates = candidates
    doc = (
        f"每笔有效订单按业务范围汇总，测试单除外。来自 {TABLE}。\n"
        "|字段|主键|分类|\n|---|---|---|\n|名称|EventID|Category|\n"
        "固定 Category = 'A'，探索 Category = 'B'，示例 Category = 'C'。"
    )
    frozen, user, _ = setup_release(warehouse, document=doc, formula="SUM(Amount)")
    settings.stage2_verification_protocol = "semantic_v2"
    with factory.begin() as db:
        config = db.get(PlatformModelConfig, "default")
        config.secondary_verify_model = "second"
        settings.platform_model_budgets["second"] = settings.platform_model_budgets[
            config.default_verify_model
        ]
    run = discover(
        engine, settings, user_id=user, task_id="sycophant", frozen=frozen, target="有效订单"
    )

    class Sycophant(Gateway):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            if "inventories" in result:
                for inv in result["inventories"]:
                    inv["obligations"] = [
                        dict(
                            id="o",
                            kind="EXCEPTION",
                            polarity="EXCLUDED",
                            source_span="测试单除外",
                        )
                    ]
                return result
            if "core_definitions" in result:
                c = result["core_definitions"].pop()
                c["rule"].update(
                    statement_type="formula",
                    assertion="按有效订单金额汇总",
                    formula="SUM(Amount)",
                    exceptions=["历史单除外"],
                    unit="元",
                )
                result["formulas_and_grains"].append(c)
                result["physical_evidence"] = [physical_item()]
            return result

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=Sycophant())
    assert done.phase == "blocked"
    with factory.begin() as db:
        row = db.scalar(select(Evidence).filter_by(run_id=done.run_id))
        assert row.status == "PENDING" and "EXCEPTION_OMISSION" in row.reason


def test_proven_conflict_sends_conditional_branches_and_qualified_formulas_to_quorum():
    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.semantic_reduce import _proven_conflict

    base = dict(
        target="有效订单",
        business_domain="交易",
        object="订单",
        applicable_scope="全渠道",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        assertion="金额 > 100",
        formula=None,
        unit="元",
        precision="2位小数",
        grain="订单",
        conditions=["VIP渠道"],
        exceptions=[],
    )
    branch_a = Rule.model_validate(base)
    branch_b = Rule.model_validate({**base, "assertion": "金额 <= 50", "conditions": ["普通渠道"]})
    assert not _proven_conflict(branch_a, branch_b)

    f_base = {
        **base,
        "statement_type": "formula",
        "conditions": [],
        "assertion": "SUM(t.amount)",
        "formula": "SUM(t.amount)",
    }
    qualified = Rule.model_validate(f_base)
    unqualified = Rule.model_validate(
        {**f_base, "assertion": "SUM(amount)", "formula": "SUM(amount)"}
    )
    different = Rule.model_validate(
        {**f_base, "assertion": "AVG(amount)", "formula": "AVG(amount)"}
    )
    assert not _proven_conflict(qualified, unqualified)
    assert _proven_conflict(qualified, different)


@pytest.mark.parametrize("invalid_repair", [False, True])
def test_partitioned_audits_preserve_primary_batch_and_targeted_repair(kb, invalid_repair):
    engine, settings, run = setup(kb, 2)
    settings.platform_model_budgets["second"] = settings.platform_model_budgets[
        "second"
    ].model_copy(update={"audit_output": 450})

    class RepairOnce(Gateway):
        rejected = None

        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            if invalid_repair and "repair_hints" in self.calls[-1][2]:
                return {}
            if kwargs["model"] == "second" and "verdicts" in result:
                assert json.loads(kwargs["request"])["max_tokens"] == 450
                (vote,) = result["verdicts"]
                if self.rejected is None:
                    self.rejected = vote["source_id"]
                    vote.update(
                        verdict="FAIL_REPAIRABLE",
                        defects=[dict(code="EXCEPTION_OMISSION", severity="SUBSTANTIVE")],
                        repair_hints=["保留例外"],
                    )
            return result

    gateway = RepairOnce()
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    if invalid_repair:
        assert done.phase == "blocked"
        with Session(engine) as db:
            rows = list(db.scalars(select(Evidence)))
            assert {r.status for r in rows} == {"PENDING", "MERGED"}
            assert all("UNSUPPORTED_CLAIM" in r.reason for r in rows if r.status == "PENDING")
        return
    assert done.phase == "merged", done.blocker
    initial, repair = [data for _, name, data in gateway.calls if name == "BatchSemanticExtractV2"]
    assert len(initial["sources"]) == 2
    assert [s["id"] for s in repair["sources"]] == [gateway.rejected]
    assert repair["repair_hints"] == {gateway.rejected: ["保留例外"]}
    with Session(engine) as db:
        rows = list(db.scalars(select(records.BatchRecord)))
        assert Counter(r.stage for r in rows if r.repair_round == 1) == dict(
            audit_1=1, audit_2=1, repair=1
        )
        assert all(r.inputs == [gateway.rejected] for r in rows if r.repair_round == 1)
        assert Counter(r.stage for r in rows if not r.repair_round)["audit_2"] == 2
        assert all(r.state == "verified" and records.digest(r.result) == r.checksum for r in rows)


def test_reduce_disagreement_requires_review(kb):
    engine, settings, run = setup(kb, 2)

    class Disagree(Gateway):
        def complete(self, **kwargs):
            data = super().complete(**kwargs)
            if "relations" in data and kwargs["model"] == "second":
                data["relations"][0]["relation"] = "CONTRADICTORY"
            return data

    result = semantic_pipeline.analyze(engine, settings, run.run_id, client=Disagree())
    assert result.phase == "blocked"
    with Session(engine) as db:
        assert list(db.scalars(select(Evidence.status))) == ["PENDING", "PENDING"]


def test_second_verifier_crash_only_replays_its_audit(kb):
    engine, settings, run = setup(kb)
    gateway = Gateway(crash=True)
    with pytest.raises(Crash):
        semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway)
    with Session(engine) as db, db.begin():
        records.reconcile(db, db.get(Run, run.run_id), ack=True)
    assert len(gateway.calls) == 5
    gateway.calls.clear()
    assert semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway).phase == "merged"
    assert [(m, n) for m, n, _ in gateway.calls] == [("second", "SemanticAuditResponse")]


def test_auto_continue_counts_extractions_only(kb):
    engine, settings, run = setup(kb, 3, False)
    settings.synthesis_auto_continue = True
    settings.synthesis_map_batches_per_job = 2
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 1400}
    )
    gateway = Gateway()
    job = dispatch(kb[0], run, "start")
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=gateway, job=job)
    assert done.phase == "queued" and done.continuation_count == 1
    with Session(engine) as db:
        (next_id,) = [j.job_id for j in jobs_for(db, run) if j.job_id != job.job_id]
    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=gateway, job=claim_job(engine, next_id)
    )
    assert done.phase == "merged" and done.usage["batches"] == 3
