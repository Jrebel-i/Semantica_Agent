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


def test_reduce_compatible_non_conflicting_split_preserves_both_rules(kb):
    engine, settings, run = setup(kb, 2)

    class CompatibleSplit(Gateway):
        def complete(self, **kwargs):
            data = super().complete(**kwargs)
            if "relations" in data and kwargs["model"] == "second":
                data["relations"][0]["relation"] = "COMPLEMENTARY"
            return data

    result = semantic_pipeline.analyze(engine, settings, run.run_id, client=CompatibleSplit())
    assert result.phase == "merged", result.blocker
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert len(rows) == 2 and all(r.status == "MERGED" for r in rows)
        assert len({r.rules[0]["fingerprint"] for r in rows}) == 2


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


def test_obligation_traceable_handles_paraphrased_ops_and_public_rewrites():
    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.semantic_verify import ClaimV2, _obligation_traceable
    from semantica_agent.semantic_audit.contracts import ObligationItem

    def make_claim(statement_type, assertion, **extra):
        data = dict(
            target="服务费",
            business_domain="交易",
            object="服务费",
            applicable_scope="全量",
            effective_from=None,
            effective_to=None,
            statement_type=statement_type,
            assertion=assertion,
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )
        data.update(extra)
        return ClaimV2(
            id="c1",
            source_id="s1",
            quote="原文",
            mention_ids=["m1"],
            rule=Rule.model_validate(data),
        )

    glossed = ObligationItem(
        id="o1",
        kind="NEGATION",
        polarity="EXCLUDED",
        source_span="不因名称相近而合并或重复计入",
        value_or_operator="禁止合并或重复计入",
    )
    ok_exc = make_claim("exception", "不因名称相近而合并或重复计入")
    dropped_exc = make_claim("exception", "仅限历史单据")
    assert _obligation_traceable(glossed, [ok_exc], {})
    assert not _obligation_traceable(glossed, [dropped_exc], {})

    literal_num = ObligationItem(
        id="o2",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="费率 0.5%",
        value_or_operator="0.5%",
    )
    assert _obligation_traceable(literal_num, [make_claim("filter", "费率 0.5%")], {})
    assert not _obligation_traceable(literal_num, [make_claim("filter", "费率 0.8%")], {})

    sql_filter = ObligationItem(
        id="o3",
        kind="FILTER",
        polarity="REQUIRED",
        source_span="product_type = 'SEAT'",
        value_or_operator="product_type = 'SEAT'",
    )
    public_filter = make_claim("filter", "仅统计座位类产品", conditions=["仅统计座位类产品"])
    bare_def = make_claim("definition", "座位类定义")
    assert _obligation_traceable(sql_filter, [public_filter], {})
    assert not _obligation_traceable(sql_filter, [bare_def], {})

    neg_sql = ObligationItem(
        id="o3b",
        kind="EXCEPTION",
        polarity="EXCLUDED",
        source_span="product_type != 'SEAT'",
        value_or_operator="product_type != 'SEAT'",
    )
    assert not _obligation_traceable(neg_sql, [public_filter], {})
    assert _obligation_traceable(
        neg_sql,
        [make_claim("exception", "排除座位类产品", exceptions=["排除座位类产品"])],
        {},
    )

    cmp_sql = ObligationItem(
        id="o3c",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="amount >= 100",
        value_or_operator=">= 100",
    )
    assert not _obligation_traceable(
        cmp_sql, [make_claim("filter", "金额小于100元", conditions=["金额小于100元"])], {}
    )
    assert not _obligation_traceable(
        cmp_sql, [make_claim("filter", "金额大于1000元", conditions=["金额大于1000元"])], {}
    )
    assert _obligation_traceable(
        cmp_sql, [make_claim("filter", "金额不低于100元", conditions=["金额不低于100元"])], {}
    )
    assert _obligation_traceable(
        cmp_sql, [make_claim("filter", "金额不小于100元", conditions=["金额不小于100元"])], {}
    )
    lte_sql = ObligationItem(
        id="o3c1",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="amount <= 100",
        value_or_operator="<= 100",
    )
    assert _obligation_traceable(
        lte_sql, [make_claim("filter", "金额不大于100元", conditions=["金额不大于100元"])], {}
    )
    assert not _obligation_traceable(
        lte_sql, [make_claim("filter", "金额不小于100元", conditions=["金额不小于100元"])], {}
    )

    cjk_cmp = ObligationItem(
        id="o3c2",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="金额 >= 100",
        value_or_operator=None,
    )
    assert not _obligation_traceable(
        cjk_cmp, [make_claim("filter", "金额小于1000元", conditions=["金额小于1000元"])], {}
    )
    assert _obligation_traceable(
        cjk_cmp, [make_claim("filter", "金额不低于100元", conditions=["金额不低于100元"])], {}
    )

    non_span_op = ObligationItem(
        id="o3d",
        kind="CONDITION",
        polarity="REQUIRED",
        source_span="金额达到门槛",
        value_or_operator=">= 100",
    )
    assert not _obligation_traceable(
        non_span_op, [make_claim("filter", "金额达到门槛且小于100", conditions=["金额小于100"])], {}
    )

    ref_formula = ObligationItem(
        id="o4",
        kind="FORMULA",
        polarity="REQUIRED",
        source_span="使用结构文档中的占比规则",
        value_or_operator="遵循占比规则",
    )
    assert _obligation_traceable(
        ref_formula, [make_claim("definition", "使用结构文档中的占比规则")], {}
    )

    real_formula = ObligationItem(
        id="o5",
        kind="FORMULA",
        polarity="REQUIRED",
        source_span="金额 * 0.5%",
        value_or_operator="0.5%",
    )
    assert not _obligation_traceable(real_formula, [make_claim("definition", "按0.5%计算")], {})
    assert _obligation_traceable(
        real_formula, [make_claim("formula", "金额 * 0.5%", formula="金额 * 0.5%")], {}
    )

    fn_formula = ObligationItem(
        id="o6",
        kind="FORMULA",
        polarity="REQUIRED",
        source_span="ABS(amount)",
        value_or_operator=None,
    )
    assert not _obligation_traceable(fn_formula, [make_claim("definition", "金额绝对值")], {})
    assert not _obligation_traceable(
        fn_formula, [make_claim("formula", "SUM(amount)", formula="SUM(amount)")], {}
    )
    assert not _obligation_traceable(
        fn_formula, [make_claim("formula", "MYABS(amount)", formula="MYABS(amount)")], {}
    )
    assert _obligation_traceable(
        fn_formula, [make_claim("formula", "ABS(amount)", formula="ABS(amount)")], {}
    )

    op_boundary = ObligationItem(
        id="o6b",
        kind="FORMULA",
        polarity="REQUIRED",
        source_span="ABS(amount)",
        value_or_operator="ABS",
    )
    assert not _obligation_traceable(
        op_boundary, [make_claim("formula", "MYABS(amount)", formula="MYABS(amount)")], {}
    )

    non_date_period = ObligationItem(
        id="o7",
        kind="PERIOD",
        polarity="REQUIRED",
        source_span="该业务已下线，保留用于历史利润回溯",
        value_or_operator=None,
    )
    assert _obligation_traceable(
        non_date_period, [make_claim("definition", "该业务已下线，保留用于历史利润回溯")], {}
    )
    assert not _obligation_traceable(
        non_date_period, [make_claim("definition", "当前在线业务正常计费")], {}
    )

    iso_period = ObligationItem(
        id="o7b",
        kind="PERIOD",
        polarity="REQUIRED",
        source_span="2026-01-01 至 2026-02-01",
        value_or_operator=None,
    )
    assert not _obligation_traceable(
        iso_period, [make_claim("definition", "2026-01-01 至 2026-02-01 生效")], {}
    )
    assert _obligation_traceable(
        iso_period,
        [
            make_claim(
                "definition",
                "区间内生效",
                effective_from="2026-01-01",
                effective_to="2026-02-01",
            )
        ],
        {},
    )

    excl_period = ObligationItem(
        id="o7c",
        kind="PERIOD",
        polarity="EXCLUDED",
        source_span="2024年之前不计入利润",
        value_or_operator=None,
    )
    assert not _obligation_traceable(
        excl_period, [make_claim("definition", "2024年之后计入利润")], {}
    )
    assert not _obligation_traceable(
        excl_period, [make_claim("definition", "2024年之前计入利润")], {}
    )
    assert _obligation_traceable(
        excl_period,
        [make_claim("exception", "2024年之前不计入利润", exceptions=["2024年之前不计入利润"])],
        {},
    )

    bare_col_period = ObligationItem(
        id="o8",
        kind="PERIOD",
        polarity="REQUIRED",
        source_span="`finished_time`",
        value_or_operator=None,
    )
    assert _obligation_traceable(
        bare_col_period, [make_claim("definition", "以订单完成时间作为业务时间口径")], {}
    )
    bare_col_filter = ObligationItem(
        id="o8b",
        kind="FILTER",
        polarity="REQUIRED",
        source_span="`buyer_group_code`",
        value_or_operator="`buyer_group_code`",
    )
    assert _obligation_traceable(
        bare_col_filter,
        [make_claim("filter", "按默认采购分组筛选", conditions=["按默认采购分组筛选"])],
        {},
    )
    assert not _obligation_traceable(
        bare_col_filter, [make_claim("definition", "仅描述采购分组名称")], {}
    )
    enum_filter = ObligationItem(
        id="o8c",
        kind="FILTER",
        polarity="REQUIRED",
        source_span="VIP_ONLY",
        value_or_operator="VIP_ONLY",
    )
    assert not _obligation_traceable(
        enum_filter,
        [make_claim("filter", "按普通渠道筛选", conditions=["按普通渠道筛选"])],
        {},
    )


def test_advisory_non_verbatim_quote_sanitized_while_substantive_rejected():
    from semantica_agent.modules.distillation.semantic_verify import _validate_response

    sources = [dict(id="s1", text="服务费不含退票重开")]
    candidate = dict(source_coverage=[dict(source_id="s1", rule_ids=["c1"])])
    advisory = dict(
        verdicts=[
            dict(
                source_id="s1",
                verdict="PASS",
                dispositions=[],
                defects=[
                    dict(
                        code="REDUNDANT_STATEMENT",
                        severity="ADVISORY",
                        quote='"exceptions": ["不含退票重开"]',
                        claim_id="c1",
                    )
                ],
                repair_hints=[],
            )
        ]
    )
    cleaned = _validate_response(sources, candidate, {}, advisory)
    assert cleaned["verdicts"][0]["defects"][0]["quote"] is None

    substantive = dict(
        verdicts=[
            dict(
                source_id="s1",
                verdict="FAIL_REPAIRABLE",
                dispositions=[],
                defects=[
                    dict(
                        code="EXCEPTION_OMISSION",
                        severity="SUBSTANTIVE",
                        quote='"exceptions": ["伪造引文"]',
                        claim_id="c1",
                    )
                ],
                repair_hints=[],
            )
        ]
    )
    with pytest.raises(ValueError, match="引文不属于冻结来源"):
        _validate_response(sources, candidate, {}, substantive)


def test_v2_plan_and_verifier_partition_caps_and_cross_batch_isolation(kb):
    from semantica_agent.modules.distillation import semantic_batches, semantic_verify
    from semantica_agent.modules.distillation.evidence_identity import Rule

    engine, settings, run = setup(kb, 8)
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={
            "window": 131072,
            "target_input": 64000,
            "output": 16000,
            "synthesis_output": 16000,
            "synthesis_response_bytes": 65536,
        }
    )
    models = semantic_batches.platform(engine, settings)
    with Session(engine) as db:
        user_id = records.authorize(db, db.get(Run, run.run_id), settings, None)
    sources = list(semantic_pipeline._inputs(engine, settings, run, user_id))
    batches = list(semantic_verify.plan(run.target, sources, models))
    assert [len(b.sources) for b in batches] == [6, 2]
    ver_groups = list(
        semantic_verify._partition(
            sources[:5],
            lambda grp: (
                len(grp),
                semantic_verify._verifier_request(models[1], run.target, grp, None, []),
            ),
        )
    )
    assert [size for size, _ in ver_groups] == [3, 2]
    audit_groups = list(
        semantic_verify._partition(
            sources[:5],
            lambda grp: (
                len(grp),
                semantic_verify._verifier_request(models[1], run.target, grp, {}, []),
            ),
        )
    )
    assert [size for size, _ in audit_groups] == [2, 2, 1]

    leaked_rule = Rule.model_validate(
        dict(
            target="有效订单",
            business_domain="交易",
            object="订单",
            applicable_scope="全量",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion="按 Amount 统计订单",
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )
    )
    leaks = semantic_verify.check_run_public_isolation(
        {"s1": [leaked_rule]},
        {"s2": {"fp2": {"mention_ids": ["m2"], "physical_evidence": [physical_item()]}}},
    )
    assert leaks == {"s1": "核验未通过 · PHYSICAL_LEAK"}


def test_cross_batch_isolation_demotes_leaked_source_even_on_batch_limit(kb):
    tail = f"来自 {TABLE}，SUM(Amount)"
    engine, settings, run = setup(kb, 3, False, tails=[tail, tail, tail])
    settings.synthesis_map_batches_per_job = 2
    with Session(engine) as db:
        primary = db.get(PlatformModelConfig, "default").default_distill_model
    settings.platform_model_budgets[primary] = settings.platform_model_budgets[primary].model_copy(
        update={"output": 1800}
    )

    class CrossBatchLeak(Gateway):
        extract_calls = 0

        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            if "core_definitions" in result:
                self.extract_calls += 1
                c = result["core_definitions"][0]
                if self.extract_calls == 2:
                    c["rule"].update(
                        statement_type="formula",
                        assertion="按有效订单金额汇总",
                        formula="SUM(Amount)",
                        exceptions=["非测试单"],
                    )
                    result["formulas_and_grains"].append(result["core_definitions"].pop(0))
                    result["physical_evidence"] = [
                        dict(
                            candidate_id=c["id"],
                            formula="SUM(Amount)",
                            formula_span="SUM(Amount)",
                            source_tables=[TABLE],
                            grain_columns=[],
                            dimensions=[],
                            filters=[],
                        )
                    ]
                else:
                    c["rule"]["assertion"] = "有效订单按 Amount 统计且非测试"
            return result

    job = dispatch(kb[0], run, "start")
    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=CrossBatchLeak(), job=job)
    assert done.phase == "blocked" and "批额度" in (done.blocker or "")
    with Session(engine) as db:
        rows = list(db.scalars(select(Evidence).filter_by(run_id=run.run_id)))
        assert any(r.status == "VERIFIED" for r in rows)
        assert any(r.status == "PENDING" and "PHYSICAL_LEAK" in (r.reason or "") for r in rows)


def test_empty_source_tables_physical_evidence_and_reference_neutral_classification(kb):
    from semantica_agent.modules.distillation.semantic_verify import validate_primary_v2

    engine, settings, run = setup(kb, 1, False, tails=["公式 SUM(Amount)，过滤 Category = 'A'"])
    with Session(engine) as db:
        user_id = records.authorize(db, db.get(Run, run.run_id), settings, None)
    sources = list(semantic_pipeline._inputs(engine, settings, run, user_id))
    payload = dict(target=run.target, sources=sources)
    answer = reply(payload)
    claim = answer["core_definitions"].pop()
    claim["rule"].update(
        statement_type="formula",
        assertion="按有效订单金额汇总",
        formula="SUM(Amount)",
        conditions=["仅统计A类订单"],
        exceptions=[],
    )
    answer["formulas_and_grains"].append(claim)
    answer["physical_evidence"] = [
        dict(
            candidate_id=claim["id"],
            formula="SUM(Amount)",
            formula_span="SUM(Amount)",
            source_tables=[],
            grain_columns=[],
            dimensions=[],
            filters=[
                dict(
                    kind="REQUIRED",
                    expression="Category = 'A'",
                    source_span="Category = 'A'",
                )
            ],
        )
    ]
    validated = validate_primary_v2(run.target, sources, answer)
    assert validated.physical_evidence[0].source_tables == []

    class RefNeutral(Gateway):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            if "inventories" in result:
                for inv in result["inventories"]:
                    inv["obligations"] = [
                        dict(
                            id="o_cls",
                            kind="CLASSIFICATION",
                            polarity="NEUTRAL",
                            source_span="非测试单",
                        )
                    ]
                return result
            if "verdicts" in result:
                for v in result["verdicts"]:
                    v["dispositions"] = [
                        dict(
                            obligation_id="o_cls",
                            disposition="COVERED",
                            claim_ids=v["dispositions"][0]["claim_ids"],
                        )
                    ]
                return result
            if "core_definitions" in result:
                c = result["core_definitions"][0]
                r = c["rule"]
                c["rule"] = dict(
                    target=r["target"],
                    statement_type="reference",
                    assertion="有效订单为订单主类下的细项，参见结构文档。",
                    business_domain=r["business_domain"],
                    applicable_scope=r["applicable_scope"],
                )
            return result

    done = semantic_pipeline.analyze(engine, settings, run.run_id, client=RefNeutral())
    assert done.phase == "merged", done.blocker

    engine2, settings2, run2 = setup(kb, 1, False)

    class RefHidesRequired(RefNeutral):
        def complete(self, **kwargs):
            result = super().complete(**kwargs)
            if "inventories" in result:
                result["inventories"][0]["obligations"][0]["polarity"] = "REQUIRED"
            return result

    blocked = semantic_pipeline.analyze(engine2, settings2, run2.run_id, client=RefHidesRequired())
    assert blocked.phase == "blocked"
    with Session(engine2) as db:
        row = db.scalar(select(Evidence).filter_by(run_id=run2.run_id))
        assert row.status == "PENDING" and "MISSING_OBLIGATION" in (row.reason or "")
