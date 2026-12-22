import json

import pytest
from test_sql_variant_integration import TABLE, claim

from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint
from semantica_agent.modules.distillation.native_plan import NativePlan
from semantica_agent.modules.distillation.sql_variant_admission import (
    PhysicalOutcome,
    PinnedZoneBCatalog,
    prove_sql_variant,
)
from semantica_agent.modules.distillation.sql_variant_plan import extract_sql_variant_evidence
from semantica_agent.modules.semantics.native import validate_tree


def test_two_identical_unbound_variants_keep_both_sources():
    sales = [claim(text="SUM(Amount)", doc=doc) for doc in ("first", "second")]
    for c in sales:
        c.sources[0].rules = [
            dict(fingerprint=semantic_fingerprint(c.statement), physical_evidence=[physical_item()])
        ]
    catalog = PinnedZoneBCatalog.from_tables(
        [dict(table_fqn=TABLE, columns=["Amount", "Category", "EventID"], grain_candidates=[])],
        b_snapshot_ref="snapshot",
    )
    plan = NativePlan({}, sales, True, zone_b_catalog=catalog)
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
    evidence, _ = extract_sql_variant_evidence(sales, [], "任意排版")
    assert evidence.required_filters == ["Category = 'A'"]
    assert evidence.explanatory_notes == ["按业务范围汇总"]
    proof = prove_sql_variant(evidence, catalog)
    plan = NativePlan({}, [sales], True, zone_b_catalog=catalog)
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


def test_boundary_attaches_to_existing_target_concept_or_materializes_structured_rule():
    from semantica_agent.modules.distillation.evidence_identity import Rule
    from semantica_agent.modules.distillation.native_plan import Claim

    defn = Claim(
        Rule(
            target="订单结构",
            business_domain="交易域",
            object="主利润构成",
            applicable_scope="订单内部项目",
            effective_from=None,
            effective_to=None,
            statement_type="definition",
            assertion="订单结构说明主利润内部构成项目。",
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )
    )
    bnd = Claim(
        Rule(
            target="订单结构",
            business_domain="交易域",
            object="结构占比",
            applicable_scope="需要结构占比时读取外层订单结构",
            effective_from=None,
            effective_to=None,
            statement_type="boundary",
            assertion="需要结构占比时读取外层订单结构，不另行定义分母。",
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=["需要结构占比时"],
            exceptions=[],
        )
    )
    plan = NativePlan({}, [defn, bnd], True)
    assert plan.build() and not plan.review_blockers
    onto = next(doc for path, doc in plan.docs.items() if path.startswith("ontology/"))
    assert len(onto["ontology"]) == 1
    assert len(onto["annotations"]["semantica"]["rules"]) == 2
    assert not list(validate_tree(plan.docs, "warehouse"))

    standalone = Claim(
        Rule(
            target="渠道筛选规则",
            business_domain="渠道域",
            object="渠道筛选规则",
            applicable_scope="全渠道",
            effective_from=None,
            effective_to=None,
            statement_type="boundary",
            assertion="平台渠道数据不归属至直营渠道。",
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=["直营渠道除外"],
        )
    )
    plan2 = NativePlan({}, [standalone], True)
    assert plan2.build() and not plan2.review_blockers
    onto2 = next(doc for path, doc in plan2.docs.items() if path.startswith("ontology/"))
    assert len(onto2["ontology"]) == 1
    assert len(onto2["annotations"]["semantica"]["rules"]) == 1
    assert standalone.destination == "rule"
    assert not list(validate_tree(plan2.docs, "warehouse"))

    dup_def1 = Claim(defn.statement)
    dup_def2 = Claim(defn.statement.model_copy(update={"applicable_scope": "国际项目"}))
    ambig_bnd = Claim(bnd.statement)
    with pytest.raises(ValueError, match="不唯一"):
        NativePlan({}, [dup_def1, dup_def2, ambig_bnd], True).build()
