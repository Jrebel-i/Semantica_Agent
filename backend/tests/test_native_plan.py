import json
from itertools import product

import pytest
from test_sql_variant_integration import TABLE, claim, freeze_claim

from semantica_agent.modules.distillation.evidence_identity import (
    Narrative,
    Rule,
    semantic_fingerprint,
)
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import (
    PhysicalOutcome,
    PinnedZoneBCatalog,
    prove_sql_variant,
)
from semantica_agent.modules.distillation.sql_variant_plan import extract_sql_variant_evidence
from semantica_agent.modules.semantics.native import validate_tree


def physical_document(grain="EventID"):
    return (f"SUM(Amount)\n来源表 {TABLE}\n物理粒度为 {grain}\nGROUP BY Category\n"
            "Category = 'A'\nCategory = 'B'\nCategory = 'C'\n按业务范围汇总\n")


def test_two_identical_unbound_variants_keep_both_sources():
    sales = [claim(text="SUM(Amount)", doc=doc) for doc in ("first", "second")]
    for c in sales:
        c.sources[0].rules = [
            dict(fingerprint=semantic_fingerprint(c.statement), physical_evidence=[physical_item()])
        ]
        freeze_claim(c, physical_document())
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=["Amount", "Category", "EventID"], grain_candidates=[])],
        b_snapshot_ref="snapshot",
    )
    field_doc = "## 涉及字段\n| 字段 | 业务名称 |\n|---|---|\n| Category | 业务分类 |\n"
    plan = NativePlan(
        {},
        sales,
        True,
        zone_b_catalog=catalog,
        document_texts={
            (doc, "v1"): physical_document() + field_doc for doc in ("first", "second")
        },
    )
    assert plan.build() and not plan.review_blockers
    assert len(plan.unbound_variant_refs) == 1 and all(
        c.destination == "pending_metrics" for c in sales
    )
    assert all(
        {s.doc_id for s in binding.source_evidence_refs} == {"first", "second"}
        for binding in plan.bindings
    )


def physical_item():
    return dict(
        candidate_id="r0",
        formula="SUM(Amount)",
        formula_span="SUM(Amount)",
        source_tables=[TABLE],
        grain_columns=["EventID"],
        dimensions=["Category"],
        filters=[
            dict(kind=kind, expression=text, source_span=text)
            for kind, text in [
                ("REQUIRED", "Category = 'A'"),
                ("EXPLORATORY", "Category = 'B'"),
                ("EXAMPLE", "Category = 'C'"),
                ("EXPLANATORY", "按业务范围汇总"),
            ]
        ],
    )


@pytest.mark.parametrize(
    "grain,code",
    [
        ([], "B_GRAIN_MISSING"),
        (["Category"], "GRAIN_MISMATCH"),
        (["EventID"], None),
        (["EventID"], "COLUMN_NOT_FOUND"),
    ],
)
def test_structured_grain_controls_native_eligibility(grain, code):
    sales = claim(text="SUM(Amount)")
    item = physical_item()
    if code == "COLUMN_NOT_FOUND":
        item["grain_columns"] = ["missing_key"]
    sales.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(sales.statement), physical_evidence=[item])
    ]
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=["Amount", "Category", "EventID"], grain_candidates=grain)],
        b_snapshot_ref="snapshot",
    )
    text = physical_document(item["grain_columns"][0])
    freeze_claim(sales, text)
    evidence, _ = extract_sql_variant_evidence(sales, [], text)
    assert evidence.required_filters == ["Category = 'A'"]
    assert evidence.explanatory_notes == ["按业务范围汇总"]
    proof = prove_sql_variant(evidence, catalog)
    field_doc = "## 涉及字段\n| 字段 | 业务名称 |\n|---|---|\n| Category | 业务分类 |\n"
    plan = NativePlan(
        {}, [sales], True, zone_b_catalog=catalog, document_texts={("a", "v1"): text + field_doc}
    )
    changes = plan.build()
    if code:
        assert [(b.code, b.location) for b in proof.blockers] == [(code, "grain")]
    if code == "GRAIN_MISMATCH":
        assert proof.outcome == PhysicalOutcome.UNSAFE_OR_AMBIGUOUS
        assert not changes and plan.review_blockers[0]["code"] == code
    elif code:
        assert proof.outcome == PhysicalOutcome.MISSING_METADATA
        assert changes and not plan.review_blockers
        assert sales.destination == "pending_metrics" and not plan.assets[sales.ref].sql_eligible
        public = json.dumps(plan.docs, ensure_ascii=False)
        assert "尚未取得完整的物理粒度证明" in public
        assert not any(v in public for v in (TABLE, "Amount", "EventID", "Category", "missing_key"))
    else:
        assert proof.outcome == PhysicalOutcome.PROVEN and sales.destination == "metric"
    assert not list(validate_tree(plan.docs, "warehouse"))


def business(kind, target, domain, obj, scope, assertion, *, conditions=(), exceptions=()):
    return Claim(
        Rule(
            target=target,
            business_domain=domain,
            object=obj,
            applicable_scope=scope,
            effective_from=None,
            effective_to=None,
            statement_type=kind,
            assertion=assertion,
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=list(conditions),
            exceptions=list(exceptions),
        )
    )


def test_boundary_attaches_to_existing_target_concept_or_materializes_structured_rule():
    defn = business(
        "definition",
        "订单结构",
        "交易域",
        "主利润构成",
        "订单内部项目",
        "订单结构说明主利润内部构成项目。",
    )
    other = defn.statement.model_copy(update={"applicable_scope": "国际项目"})
    projects = ("warehouse", "knowledge_only")
    for kind in ("boundary", "exception"):
        bnd = business(
            kind,
            "订单结构",
            "交易域",
            "结构占比",
            "需要结构占比时读取外层订单结构",
            "需要结构占比时读取外层订单结构，不另行定义分母。",
            conditions=["需要结构占比时"],
        )
        standalone = business(
            kind,
            "渠道筛选规则",
            "渠道域",
            "渠道筛选规则",
            "全渠道",
            "平台渠道数据不归属至直营渠道。",
            exceptions=["直营渠道除外"],
        )
        for count, project, reverse in product(range(3), projects, (False, True)):
            if not count and reverse:
                continue
            rule = Claim((bnd if count else standalone).statement)
            definitions = [Claim(item) for item in (defn.statement, other)[:count]]
            claims = [*definitions, rule]
            if reverse:
                claims.reverse()
            plan = NativePlan({}, claims, project == "warehouse")
            if count == 2:
                with pytest.raises(ValueError, match="不唯一"):
                    plan.build()
                continue

            assert plan.build() and not plan.review_blockers
            onto = next(doc for path, doc in plan.docs.items() if path.startswith("ontology/"))
            assert len(onto["ontology"]) == 1
            owner = onto["ontology"][0]["annotations"]["semantica"]["ref"]
            rules = onto["annotations"]["semantica"]["rules"]
            assert len(rules) == count + 1
            assert all(r["concept_refs"] == [owner] for r in rules)
            assert rule.destination == "rule"
            assert not list(validate_tree(plan.docs, project))


@pytest.mark.parametrize("linked", (True, False))
def test_relabelled_boundary_uses_only_frozen_rules_that_cite_the_concept(linked):
    # 2da9efb. A shared scope or another domain's label cannot prove the target's identity.
    for reverse, dated in product((False, True), repeat=2):
        definitions = []
        for target, domain in (("客户", "运营"), ("门店", "运营"), ("客户", "销售")):
            item = claim("definition", f"{target}归属本地业务。", target=target)
            item.statement = item.statement.model_copy(
                update=dict(
                    display_label="原" + target,
                    business_domain=domain,
                    applicable_scope="本地 · 全量",
                    effective_to="2025-12-31" if dated else None,
                )
            )
            definitions.append(item)
        frozen = NativePlan({}, definitions, False)
        assert frozen.build()
        owner = frozen.owner("运营")[1]
        rules = owner["annotations"]["semantica"]["rules"]
        by_ref = {r["ref"]: r for r in rules}
        customer, store = (by_ref[item.ref] for item in definitions[:2])
        expected = customer["concept_refs"]
        if not linked:
            customer["concept_refs"] = store["concept_refs"]
        if reverse:
            owner["ontology"].reverse()
            rules.reverse()
        assert not list(validate_tree(frozen.docs, "knowledge_only"))
        current = claim("boundary", "排除取消订单。", target="客户")
        current.statement = current.statement.model_copy(
            update=dict(display_label="新标签", business_domain="运营", effective_from="2026-01-01")
        )
        plan = NativePlan(frozen.docs, [current], False)
        assert plan.build() and current.destination == "rule"
        owner = plan.owner("运营")[1]
        added = owner["annotations"]["semantica"]["rules"][-1]
        assert added["ref"] == current.ref
        assert (added["concept_refs"] == expected) is linked
        assert len(owner["ontology"]) == (2 if linked else 3)


def test_imported_rule_refs_are_consulted_only_for_a_matching_target():
    definition = claim("definition", "客户归属本地业务。", target="客户")
    definition.statement = definition.statement.model_copy(update={"display_label": "原客户"})
    frozen = NativePlan({}, [definition], False)
    assert frozen.build()
    (stored,) = frozen.owner("统计")[1]["annotations"]["semantica"]["rules"]
    (ref,) = stored["concept_refs"]
    for refs in (None, ref, [None, {}, ref], [[], {}]):
        stored["concept_refs"] = refs
        assert not NativePlan(frozen.docs, [], False).build()
        current = claim("boundary", "排除取消订单。", target="客户")
        current.statement = current.statement.model_copy(update={"applicable_scope": "本地"})
        plan = NativePlan(frozen.docs, [current], False)
        if refs is None:
            with pytest.raises(TypeError):
                plan.build()
            continue
        assert plan.build() and current.destination == "rule"
        added = plan.owner("统计")[1]["annotations"]["semantica"]["rules"][-1]
        assert (added["concept_refs"] == [ref]) == (ref in refs)


def test_scenario_metric_identity_survives_other_labels_and_frozen_order():
    # 2da9efb. The second metric's new display label is the first metric's actual target.
    scenario = Narrative(
        statement_type="scenario",
        target="核对场景",
        assertion="核对合计口径。",
        business_domain="统计",
        metric_names=["合计"],
    )
    for reverse, scoped, start, end in product((False, True), repeat=4):
        owner = claim("definition", "订单按事件记录。", target="订单主体")
        total = claim("formula", "合计 = 订单金额 + 运费", target="合计")
        other = claim("formula", "差额 = 订单金额 - 退款", target="差额")
        fields = dict(
            applicable_scope="运营 · 国内" if scoped else "全部",
            effective_from="2025-01-01" if start else None,
            effective_to="2025-12-31" if end else None,
        )
        for item in (total, other):
            item.statement = item.statement.model_copy(update=fields)
        frozen = NativePlan({}, [owner, total, other], True)
        assert frozen.build()
        rows = frozen.owner("统计")[1]["annotations"]["semantica"]["pending_metrics"]
        for row in rows:
            row["display_name"] = "订单合计" if row["ref"] == total.ref else "合计"
        if reverse:
            rows.reverse()
        assert not list(validate_tree(frozen.docs, "warehouse"))
        current = NativePlan(frozen.docs, [Claim(scenario)], True)
        assert current.build()
        (stored,) = current.owner("统计")[1]["annotations"]["semantica"]["scenarios"]
        assert stored["metric_groups"][0]["metrics"] == [total.ref]
