import pytest
from native_adp_helpers import build_release, prepare
from test_native_knowledge_topics import commit, propose, topic
from test_native_knowledge_topics import sources as sources
from test_native_scenarios_pending import files
from test_query_business_target import queries as queries
from test_query_business_target import warehouse as warehouse
from test_sql_variant_integration import (
    FIELD_LABELS,
    SINGLE_TABLE,
    TABLE,
    _filter_plan,
    _new_run,
    add_document,
    claim,
    pinned,
    setup_release,
)

from semantica_agent.modules.distillation.evidence_identity import Narrative, semantic_fingerprint
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
from semantica_agent.modules.distillation.semantic_reduce import _unresolved
from semantica_agent.modules.distillation.sql_variant_admission import (
    is_sql_metric_expression,
    prove_sql_variant,
)
from semantica_agent.modules.distillation.sql_variant_plan import document_variants
from semantica_agent.modules.distillation.synthesis_draft import _record_routes
from semantica_agent.modules.semantics.native import validate_tree
from semantica_agent.modules.semantics.promotions import equivalence_checks, promotion_verified


def planned(expression="SUM(Amount)", *, document=SINGLE_TABLE, docs=None, snapshot=True, **fields):
    item = claim(text=expression)
    item.statement = item.statement.model_copy(update=fields)
    plan = NativePlan(
        docs or {},
        [item],
        True,
        zone_b_catalog=pinned() if snapshot else None,
        document_texts={("a", "v1"): document},
    )
    plan.build()
    return plan, item


@pytest.mark.parametrize("stage", ["validate_tree", "_changes"])
def test_unexpected_failure_clears_all_outputs(monkeypatch, stage):
    from semantica_agent.modules.distillation import native_plan

    def fail(*args):
        raise ValueError("late failure")

    item = claim()
    document = (
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Amount > 10 | 必须执行 |"
    )
    plan = NativePlan(
        {}, [item], True, zone_b_catalog=pinned(), document_texts={("a", "v1"): document}
    )
    monkeypatch.setattr(native_plan if stage == "validate_tree" else NativePlan, stage, fail)
    with pytest.raises(ValueError, match="late failure"):
        plan.build()
    assert plan.docs == plan.before == {} and not plan.assets and not plan.sql_variant_refs
    assert item.ref == "" and item.delivered_facts == [] and item.mapping_refs == []


@pytest.mark.parametrize(
    "row",
    [
        "| Amount > 10 | 可选筛选 |\n| Category > 10 | 可选筛选 |",
        "| DayKey = '<time>' | 值仅示例 |",
    ],
)
def test_pending_requires_public_field_names(row):
    catalog = pinned()
    table = catalog.tables[0].model_copy(update={"grain_candidates": ()})
    plan, item = _filter_plan(row, catalog=catalog.model_copy(update={"tables": (table,)}))
    assert item.blocker_code == "FILTER_FIELD_UNPROVEN" and not plan.docs
    assert "缺少可公开的业务字段名称" in item.reason and "DayKey" not in item.reason


@pytest.mark.parametrize("different", [True, False])
@pytest.mark.parametrize("row", ["| — | 仅统计已支付订单 |", "| Amount > 10 | 可选筛选 |"])
def test_pending_filter_context_compares_business_facts(different, row):
    from semantica_agent.modules.distillation.topic_evidence import SourceSpan

    claims = [claim(doc=d) for d in "ab"]
    text = (
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n" + row + "\n" + FIELD_LABELS
    )
    texts = {
        ("a", "v1"): text,
        ("b", "v1"): text.replace("已支付", "已完成").replace("> 10", "> 20")
        if different
        else text,
    }
    lines = {
        (d, "v1"): {8: SourceSpan(doc_id=d, version_id="v1", start_line=8, end_line=8)}
        for d in "ab"
    }
    plan = NativePlan({}, claims, True, document_texts=texts, document_lines=lines)
    plan.build()
    if different:
        assert any(b["code"] == "METRIC_CONFLICT" for b in plan.review_blockers)
    else:
        assert not plan.review_blockers and claims[0].ref == claims[1].ref
        assert {s.doc_id for s in plan.bindings[0].source_evidence_refs} == {"a", "b"}


def test_distinct_pending_fields_keep_their_own_lines():
    plan, item = _filter_plan(
        "| Amount > 10 | 可选筛选 |\n| Category > 10 | 可选筛选 |",
        catalog=pinned("hive.demo.other"),
        extra=FIELD_LABELS,
    )
    assert_pending(plan, item)
    topic = plan.assets[item.delivered_facts[0].knowledge_ref].payload
    assert "订单金额严格大于 10" in topic["markdown"] and "事件类别严格大于 10" in topic["markdown"]
    assert [[s.start_line for s in b.source_evidence_refs] for b in plan.bindings] == [[8], [9]]


def assert_pending(plan, item):
    assert not plan.review_blockers and item.destination == "pending_metrics"
    asset = plan.assets[item.ref]
    assert asset.kind == "pending_metric" and not asset.sql_eligible
    assert not plan.physical and not any(p.startswith("semantic_models/") for p in plan.docs)
    assert "关联专题" not in asset.payload["business_formula"]
    topics = [doc for path, doc in plan.docs.items() if path.startswith("knowledge/")]
    if topics:
        (knowledge,) = topics
        assert asset.payload["knowledge_refs"] == [
            dict(ref=knowledge["ref"], purpose="explanation")
        ]
        assert len(knowledge["sections"]) == len(plan.bindings) > 0
        assert all(binding.source_evidence_refs for binding in plan.bindings)
        for text in ("固定快照", "绑定", "核验", "取数", "关联专题", "SUM(", "Amount", "EventID"):
            assert text not in knowledge["markdown"]
    else:
        assert not asset.payload.get("knowledge_refs") and not plan.bindings
        assert not item.paragraph and not item.paragraph_sha256
    assert not list(validate_tree(plan.docs, "warehouse"))


@pytest.mark.parametrize("source", ["", "demo.absent", "逻辑来源", "Logical Events"])
def test_missing_sources(source):
    plan, item = planned(document=SINGLE_TABLE.replace(TABLE, source) if source else "")
    assert_pending(plan, item)
    assert not plan.bindings
    assert "求和" in plan.assets[item.ref].payload["business_formula"]
    assert item.unbound_evidence["definition"]["formula"] == "SUM(Amount)"


@pytest.mark.parametrize(
    "fields",
    [
        dict(conditions=["仅统计有效记录"]),
        dict(exceptions=["排除无效记录"]),
        dict(effective_from="2026-01-01"),
        dict(effective_to="2026-01-31"),
        dict(precision="保留两位"),
        dict(document=SINGLE_TABLE + "## WHERE 过滤条件\n- Category = 'A'\n"),
        dict(snapshot=False),
    ],
)
def test_uncompiled_obligations(fields):
    plan, item = planned(**fields)
    assert_pending(plan, item)
    assert len(plan.bindings) == int(bool({"conditions", "exceptions"} & fields.keys()))
    for key in ("effective_from", "effective_to", "precision"):
        if key in fields:
            assert fields[key] in plan.assets[item.ref].payload["scope"]


@pytest.mark.parametrize(
    "expression",
    [
        "SUM(Amount) - SUM(EventID)",
        "SUM(Amount * EventID)",
        "SUM(Amount) / NULLIF(SUM(EventID), 0)",
        "ROUND(SUM(Amount), 2)",
    ],
)
def test_compiled_metric(expression):
    plan, item = planned(expression)
    assert item.destination == "metric" and plan.physical == {item.ref}
    assert plan.assets[item.ref].kind == "metric"
    assert not list(validate_tree(plan.docs, "warehouse"))


@pytest.mark.parametrize(
    "expression",
    [
        "STDDEV_POP(Amount)",
        "APPROX_DISTINCT(Amount)",
        "CORR(Amount, EventID)",
        "VARIANCE(Amount)",
        "PERCENTILE_CONT(0.5) WITHIN GROUP (ORDER BY Amount)",
        "COUNT(DISTINCT Amount)",
        "SUM(DISTINCT Amount)",
        "SUM(Amount) OVER (PARTITION BY Category)",
        "ROW_NUMBER() OVER (ORDER BY EventID)",
        "SUM(Amount) / SUM(EventID)",
        "SUM(demo.events.Amount) - SUM(demo.other.Amount)",
        "(SELECT SUM(Amount) FROM demo.events)",
    ],
)
def test_opaque_sql_reaches_planner(expression):
    plan, item = planned(expression)
    assert not _unresolved(item.statement, {})
    assert_pending(plan, item)
    assert _unresolved(
        item.statement.model_copy(update={"formula": expression + " + ${missing}"}), {}
    )


def test_pending_business_assertion_and_private_operands_stay_separate():
    assertion = "合计为有效订单的含税金额之和"
    plan, item = planned(
        document="", assertion=assertion, conditions=["仅统计 Amount 大于零的订单"]
    )
    assert_pending(plan, item)
    assert plan.assets[item.ref].payload["business_formula"] == assertion
    assert not plan.bindings and "Amount" not in str(plan.docs)
    assert item.unbound_evidence["definition"]["formula"] == "SUM(Amount)"


def test_structured_empty_sources_cannot_inherit_markdown_binding():
    item = claim(text="SUM(Amount)")
    item.sources[0].rules = [
        dict(
            fingerprint=semantic_fingerprint(item.statement),
            physical_evidence=[
                dict(
                    candidate_id="c1",
                    formula="SUM(Amount)",
                    formula_span="SUM(Amount)",
                    source_tables=[],
                    grain_columns=["EventID"],
                )
            ],
        )
    ]
    plan = NativePlan(
        {}, [item], True, zone_b_catalog=pinned(), document_texts={("a", "v1"): SINGLE_TABLE}
    )
    assert plan.build()
    assert_pending(plan, item)


@pytest.mark.parametrize("expression", ["SUM(", "SUM(Amount); SELECT 1", "SUM(Amount,)"])
def test_missing_snapshot_still_rejects_malformed_sql(expression):
    plan, item = planned(expression, snapshot=False)
    assert not plan.docs and item.destination == "review_blocker"
    assert "FORMULA_REJECTED" in {b["code"] for b in plan.review_blockers}


def test_mixed_late_collision_rolls_back_both_definitions_only():
    first = claim(text="SUM(Amount)")
    second = claim(text="COUNT(Amount)", doc="b")
    clean = claim("definition", "事件按记录分类", target="分类", doc="c")
    plan = NativePlan(
        {},
        [clean, first, second],
        True,
        zone_b_catalog=pinned(),
        document_texts={(d, "v1"): SINGLE_TABLE for d in "ab"},
    )
    assert plan.build() and not plan.physical
    assert first.destination == second.destination == "review_blocker"
    assert clean.destination in {"concept", "rule"}
    assert not any(p.startswith("semantic_models/") for p in plan.docs)
    assert not list(validate_tree(plan.docs, "warehouse"))


def test_isolate_dependencies():
    bad = claim(target="Bad", text="SUM(Amount)")
    good = claim(target="Good", text="SUM(Amount)", doc="b")
    derived = claim(target="Derived", text="Derived=Bad*2", doc="c")
    scenario = Claim(
        Narrative(
            target="看板",
            business_domain="统计",
            applicable_scope="全部",
            statement_type="scenario",
            assertion="包含 Derived",
            metric_names=["Derived"],
        )
    )
    plan = NativePlan(
        {},
        [scenario, good, derived, bad],
        True,
        zone_b_catalog=pinned(),
        document_texts={
            ("a", "v1"): SINGLE_TABLE.replace("EventID", "Category"),
            ("b", "v1"): SINGLE_TABLE,
        },
    )
    assert plan.build() and plan.physical == {good.ref}
    assert plan.blocked_targets == {"Bad", "Derived", "看板"}
    assert all(c.destination == "review_blocker" for c in (bad, derived, scenario))
    assert not list(validate_tree(plan.docs, "warehouse"))


@pytest.mark.parametrize(
    "fields",
    [
        dict(exceptions=["排除无效记录"]),
        dict(conditions=["仅统计有效记录"]),
        dict(expression="COUNT(Amount)"),
    ],
)
def test_published_impact(fields):
    published, _ = planned()
    plan, item = planned(docs=published.docs, **fields)
    assert item.destination in ("conflict", "review_blocker") and plan.docs == published.docs
    assert not plan.unbound_variant_refs


@pytest.mark.parametrize(
    "fields",
    [
        dict(exceptions=["排除"]),
        dict(conditions=["有效"]),
        dict(effective_from="2026-01-01"),
        dict(effective_to="2026-01-31"),
        dict(precision="整数"),
        dict(pending_reason="存在未编译的强制条件"),
    ],
)
def test_no_legacy_promotion_bypass(warehouse, fields):
    with warehouse[2]() as db:
        assert not promotion_verified(
            db,
            "demo",
            "metric:demo__total",
            dict(business_formula="业务总量", **fields),
            {},
            None,
            None,
        )


def test_equivalence_cannot_default_uncompiled_fields_to_not_applicable():
    na = dict(status="not_applicable", reason="无")
    source = dict(
        business_formula="业务总量",
        conditions=["有效"],
        required_filters=[],
        pending_reason="尚未编译业务例外、生效日期、截止日期和计算精度",
        effective_from=na,
        effective_to=na,
        time_window=na,
        null_handling=na,
        precision=na,
        rounding=na,
        exceptions=[],
    )
    checks = equivalence_checks(source, dict(source))
    for name in (
        "exceptions_equivalence",
        "required_filters_equivalence",
        "time_window_and_validity",
        "null_and_rounding_semantics",
    ):
        assert not checks[name]["passed"]


@pytest.mark.parametrize("kind", ["exception", "filter", "boundary"])
@pytest.mark.parametrize("target", ["合计", "总额"])
def test_separate_new_restriction(kind, target):
    formula = claim(text="SUM(Amount)")
    formula.statement = formula.statement.model_copy(update=dict(display_label="总额"))
    restriction = claim(kind, "测试单除外", doc="b", target=target)
    plan = NativePlan(
        {},
        [restriction, formula],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): SINGLE_TABLE},
    )
    plan.build()
    assert_pending(plan, formula)
    assert restriction.ref == formula.ref
    assert any("测试单除外" in doc.get("markdown", "") for doc in plan.docs.values())
    assert not any(a.kind == "metric" for a in plan.assets.values())
    assert any(s.doc_id == "b" for binding in plan.bindings for s in binding.source_evidence_refs)


def test_replay_compiled_filter():
    def build(docs):
        formula = claim(text="SUM(Amount)")
        predicate = claim("filter", "Category = 'A'", line=5)
        plan = NativePlan(
            docs,
            [formula, predicate],
            True,
            zone_b_catalog=pinned(),
            document_texts={("a", "v1"): SINGLE_TABLE},
        )
        plan.build()
        assert not plan.review_blockers and predicate.ref == formula.ref
        assert plan.assets[formula.ref].payload["required_filters"]
        return plan, formula, predicate

    first, _, _ = build({})
    repeat, formula, predicate = build(first.docs)
    assert formula.destination == predicate.destination == "reuse"
    assert repeat.docs == first.docs


@pytest.mark.parametrize("kind", ["exception", "filter", "boundary"])
@pytest.mark.parametrize("with_formula", [False, True])
def test_separate_published_restriction(kind, with_formula):
    published, _ = planned(display_label="总额")
    rule = claim(kind, "测试单除外", doc="b")
    formula = claim(text="SUM(Amount)")
    plan = NativePlan(
        published.docs,
        [formula, rule] if with_formula else [rule],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): SINGLE_TABLE},
    )
    assert not plan.build() and plan.docs == published.docs
    assert rule.destination == "review_blocker"
    if with_formula:
        assert formula.destination == "review_blocker"
    assert plan.review_blockers[0]["code"] == "METRIC_CONFLICT"


@pytest.mark.parametrize("sql", ["SUM(Amount)", "COUNT(DISTINCT Amount)"])
def test_explicit_empty_ledger(sql):
    item = claim(text=sql)
    item.sources[0].rules = [
        dict(fingerprint=semantic_fingerprint(item.statement), physical_evidence=[])
    ]
    plan = NativePlan(
        {}, [item], True, zone_b_catalog=pinned(), document_texts={("a", "v1"): SINGLE_TABLE}
    )
    assert plan.build()
    assert_pending(plan, item)
    assert item.unbound_evidence["definition"]["sources"] == []
    (variant,), _ = document_variants([item], SINGLE_TABLE, {}, {})
    proof = prove_sql_variant(variant.evidence, pinned())
    assert "SOURCE_UNSPECIFIED" in {b.code for b in proof.blockers}


@pytest.mark.parametrize(
    "text",
    [
        "营业收入 - 成本",
        "${A} / ${B}",
        "SUM(${A})",
        "SUM(营业收入)",
        "SELECT SUM(x)",
        "SET x = SUM(a)",
        "SUM(" + "a" * 18000 + ")",
        "SUM(x); SELECT 1",
        "ABS(" * 150 + "x" + ")" * 150,
    ],
)
def test_non_sql_or_unsafe_expression(text):
    assert not is_sql_metric_expression(text)


def test_anonymous_sql_function_is_routed_for_proof():
    assert is_sql_metric_expression("CUSTOM_AGG(Amount)")
    assert not is_sql_metric_expression("CUSTOM_AGG(营业收入)")


@pytest.mark.parametrize("start", ["2026-01-31", "2026-02-01"])
def test_validity_windows(start):
    items = [claim(text="SUM(Amount)", doc=d) for d in "ab"]
    for item, lo, hi in zip(
        items, ["2026-01-01", start], ["2026-01-31", "2026-02-28"], strict=True
    ):
        item.statement = item.statement.model_copy(update=dict(effective_from=lo, effective_to=hi))
    plan = NativePlan(
        {},
        items,
        True,
        zone_b_catalog=pinned(),
        document_texts={(d, "v1"): SINGLE_TABLE for d in "ab"},
    )
    plan.build()
    if start == "2026-01-31":
        assert not plan.docs and plan.review_blockers[0]["code"] == "METRIC_CONFLICT"
    else:
        assert len(plan.unbound_variant_refs) == 2 and not plan.review_blockers
        assert not list(validate_tree(plan.docs, "warehouse"))


@pytest.mark.parametrize("scope,label", [("全部", None), ("线上 · 会员", None), ("全部", "总额")])
def test_validity_window_against_prior_pending_definitions(scope, label):
    def register(**fields):
        return planned(applicable_scope=scope, **fields)

    january, original = register(
        display_label=label, effective_from="2026-01-01", effective_to="2026-01-31"
    )
    february, later = register(
        display_label="新总额" if label else None,
        docs=january.docs,
        effective_from="2026-02-01",
        effective_to="2026-02-28",
    )
    assert later.destination == "pending_metrics" and later.ref != original.ref
    repeat, same = register(
        display_label="新总额" if label else None,
        docs=february.docs,
        effective_from="2026-02-01",
        effective_to="2026-02-28",
    )
    assert same.destination == "reuse" and same.ref == later.ref and repeat.docs == february.docs
    overlap, _ = register(
        docs=february.docs, effective_from="2026-02-28", effective_to="2026-03-31"
    )
    assert overlap.review_blockers[0]["code"] == "METRIC_CONFLICT"


@pytest.mark.parametrize("scope,label", [("全部", "总额"), ("线上 · 会员", None)])
def test_overlap_after_joint_period_registration(scope, label):
    items = [claim(text="SUM(Amount)", doc=d) for d in "ab"]
    for item, start, end in zip(
        items, [None, "2026-02-01"], ["2026-01-31", "2026-02-28"], strict=True
    ):
        item.statement = item.statement.model_copy(
            update=dict(
                applicable_scope=scope, display_label=label, effective_from=start, effective_to=end
            )
        )
    plan = NativePlan(
        {},
        items,
        True,
        zone_b_catalog=pinned(),
        document_texts={(d, "v1"): SINGLE_TABLE for d in "ab"},
    )
    assert plan.build() and len(plan.unbound_variant_refs) == 2 and not plan.review_blockers
    overlap, item = planned(docs=plan.docs, applicable_scope=scope, effective_from="2026-02-28")
    assert overlap.docs == plan.docs and item.destination == "review_blocker"
    assert overlap.review_blockers[0]["code"] == "METRIC_CONFLICT"


def test_window_column_is_not_business_dependency():
    bad = claim(text="SUM(", target="EventID")
    window = claim(text="ROW_NUMBER() OVER (ORDER BY EventID)", doc="b")
    plan = NativePlan(
        {}, [bad, window], True, zone_b_catalog=pinned(), document_texts={("b", "v1"): SINGLE_TABLE}
    )
    assert plan.build() and window.destination == "pending_metrics"
    assert plan.blocked_targets == {"EventID"}


def test_all_blocked_rebuild():
    plan, item = planned()
    plan.claims = [claim(text="SUM(")]
    assert not plan.build()
    assert not plan.docs and item.ref not in plan.assets and not plan.bindings
    assert not plan.sql_variant_refs and not plan.unbound_variant_refs and not plan.variant_domains
    assert not plan.unassigned and not plan.physical and not plan.field_pairs


def test_pending_peer_conditions():
    item = claim(text="SUM(Amount)")
    peer = claim("filter", "| Category = 'A' | 固定 |")
    peer.statement = peer.statement.model_copy(
        update=dict(conditions=[*peer.statement.conditions, "仅统计会员"])
    )
    plan = NativePlan(
        {},
        [item, peer],
        True,
        zone_b_catalog=pinned(),
        document_texts={("a", "v1"): SINGLE_TABLE + FIELD_LABELS},
    )
    assert plan.build()
    assert_pending(plan, item)
    markdown = next(d["markdown"] for p, d in plan.docs.items() if p.endswith(".md"))
    assert "仅统计会员" in markdown and "Category" not in markdown


@pytest.mark.parametrize(
    "reason,check",
    [
        ("不包括测试订单", "exceptions_equivalence"),
        ("扣除退款", "exceptions_equivalence"),
        ("不统计退款", "exceptions_equivalence"),
        ("仅保留已付款订单", "required_filters_equivalence"),
        ("精确到分", "null_and_rounding_semantics"),
        ("以最终交割凭证为准", "formula_equivalence"),
        ("物理字段未核实，另按合同约定", "formula_equivalence"),
        ("测试单除外", "exceptions_equivalence"),
        ("仅统计已付款订单", "required_filters_equivalence"),
        ("需四舍五入到两位小数", "null_and_rounding_semantics"),
        ("其他规则尚未解决", "formula_equivalence"),
        ("有效期未核实", "time_window_and_validity"),
    ],
)
def test_pending_obligations(warehouse, reason, check):
    na = dict(status="not_applicable", reason="无")
    original = dict(business_formula="业务总量", pending_reason=reason)
    with warehouse[2]() as db:
        assert not promotion_verified(db, "demo", "metric:demo__total", original, {}, None, None)
    original.update(
        business_formula="合计",
        expression="SUM(amount)",
        bindings={"amount": "paid"},
        effective_from=na,
        effective_to=na,
        time_window=na,
        exceptions=[],
        required_filters=[],
        precision=na,
        rounding=na,
        null_handling=na,
    )
    baseline = dict(original, pending_reason="物理字段未绑定")
    assert equivalence_checks(baseline, baseline)[check]["passed"]
    assert not equivalence_checks(original, dict(original))[check]["passed"]


@pytest.mark.parametrize(
    "reason",
    [
        "缺少可核验的物理绑定或执行条件",
        "固定快照缺少物理绑定，保留业务证据待后续绑定",
        "物理字段未绑定",
        "物理字段未核实",
        "尚缺结算来源",
        "缺少物理表/列/粒度",
        "SOURCE_UNSPECIFIED",
        "TABLE_NOT_FOUND",
    ],
)
def test_binding_only_promotion(warehouse, reason):
    original = dict(business_formula="业务总量", pending_reason=reason)
    with warehouse[2]() as db:
        assert promotion_verified(db, "demo", "metric:demo__total", original, {}, None, None)
    original.update(business_formula="金额合计", required_filters=[])
    assert equivalence_checks(original, dict(original))["required_filters_equivalence"]["passed"]


@pytest.mark.parametrize("source", ["published_label", "claim_label", "definition"])
def test_conflict_blocks_scenario_by_alias(source):
    published, _ = planned(display_label="总额" if source == "published_label" else None)
    formula = claim(text="合计=收入+运费")
    scenario = Claim(
        Narrative(
            target="看板",
            business_domain="统计",
            applicable_scope="全部",
            statement_type="scenario",
            assertion="看板查看总额",
            metric_names=["总额"],
        )
    )
    claims = [scenario, formula]
    if source == "claim_label":
        formula.statement = formula.statement.model_copy(update=dict(display_label="总额"))
    if source == "definition":
        claims.append(claim("definition", "合计又称总额。", doc="b"))
    plan = NativePlan(published.docs, claims, True)
    plan.build()
    assert formula.destination == "conflict"
    assert scenario.destination == "review_blocker" and "看板" in plan.blocked_targets
    assert plan.docs == published.docs


def test_conflict_routes_block_dependent_runs(warehouse, sources):
    formulas = {"合计": "合计=收入+运费", "应收": "应收=合计+服务费", "独立": "独立=本金+利息"}
    frozen, user, version = setup_release(warehouse, document="\n".join(formulas.values()))
    published, _ = planned()
    claims = [claim(text=f, target=t) for t, f in formulas.items()]
    plan = NativePlan(published.docs, claims, True)
    plan.build()
    assert plan.blocked_targets == {"合计", "应收"} and claims[0].destination == "conflict"
    with warehouse[2]() as db:
        runs = []
        for target, formula in formulas.items():
            run = _new_run(db, user, "conflict", frozen, target=target)
            run.phase = "merged"
            add_document(db, run, version, formula, formula_only=True)
            runs.append(run)
        _record_routes(db, runs, {semantic_fingerprint(c.statement): c for c in claims}, user, plan)
        assert {r.target for r in runs if r.blocker} == plan.blocked_targets


@pytest.mark.parametrize("target", ["GMV", "成交额"])
def test_materialization_retry_keeps_conflict_dependents_blocked(warehouse, sources, target):
    from native_adp_helpers import commit_adp, native_files
    from test_cross_doc_migration import migrate, upload

    client = warehouse[0]
    prepare(warehouse)
    upload(
        client,
        "指标变更",
        [
            (target, "formula", f"{target}=订单成交金额。"),
            ("大盘", "scenario", "大盘查看 GMV。"),
            ("结算订单", "definition", "结算订单指已支付订单。"),
        ],
    )
    commit_adp(client, native_files())
    build_release(client)
    runs = {r["target"]: r for r in migrate(client, "conflict-retry")}
    assert runs["结算订单"]["proposal_id"], runs
    for name in (target, "大盘"):
        assert runs[name]["phase"] == "blocked" and not runs[name]["proposal_id"], runs[name]
    assert "业务分歧" in runs[target]["blocker"]
    assert "依赖指标" in runs["大盘"]["blocker"]


def test_pending_topic_cannot_submit(warehouse, queries, sources):
    plan, item = planned(snapshot=False, exceptions=["测试单除外"])
    assert_pending(plan, item)
    client = warehouse[0]
    prepare(warehouse)
    changes = files({path: doc for path, doc in plan.docs.items() if not path.endswith(".md")})
    changes.extend(
        topic(doc["markdown"], path=path) for path, doc in plan.docs.items() if path.endswith(".md")
    )
    span = sources("合计")
    bindings = [dict(b.model_dump(), source_evidence_refs=[span]) for b in plan.bindings]
    commit(client, propose(client, changes, *bindings))
    build_release(client)
    ask, calls, _ = queries
    _, frames = ask("查询合计")
    assert "待绑定" in str(frames) and "ready_to_execute" not in str(frames) and not calls


def test_compound_scope_published_impact_and_compiled_filter_reuse():
    doc_text = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 固定条件 |\n"
    )

    def make_pair():
        f_item = claim(text="SUM(Amount)", target="合计", doc="a")
        f_item.statement = f_item.statement.model_copy(
            update=dict(display_label="总额", applicable_scope="线上 · 会员")
        )
        flt = claim(
            kind="filter",
            text="| Category = 'A' | 固定条件 |",
            target="合计",
            doc="a",
            line=10,
        )
        flt.statement = flt.statement.model_copy(
            update=dict(display_label="总额", applicable_scope="线上 · 会员")
        )
        return [f_item, flt]

    catalog = pinned()
    published = NativePlan(
        {}, make_pair(), True, zone_b_catalog=catalog, document_texts={("a", "v1"): doc_text}
    )
    published.build()
    assert len(published.sql_variant_refs) == 1

    # Replaying identical formula + compiled filter under compound scope reuses cleanly
    replay = NativePlan(
        published.docs,
        make_pair(),
        True,
        zone_b_catalog=catalog,
        document_texts={("a", "v1"): doc_text},
    )
    assert replay.build() == []
    assert not replay.review_blockers and len(replay.sql_variant_refs) == 1
    model_path = next(p for p in replay.docs if p.startswith("semantic_models/"))
    assert len(replay.docs[model_path]["datasets"][0]["metrics"]) == 1

    # Publishing narrower/prefix scope after compound scope creates a second distinct metric
    simple_scope = claim(text="SUM(Amount)", target="合计", doc="c")
    simple_scope.statement = simple_scope.statement.model_copy(
        update=dict(display_label="总额", applicable_scope="线上")
    )
    simple_flt = claim(
        kind="filter", text="| Category = 'A' | 固定条件 |", target="合计", doc="c", line=10
    )
    simple_flt.statement = simple_flt.statement.model_copy(
        update=dict(display_label="总额", applicable_scope="线上")
    )
    second = NativePlan(
        published.docs,
        [simple_scope, simple_flt],
        True,
        zone_b_catalog=catalog,
        document_texts={("c", "v1"): doc_text},
    )
    second.build()
    assert not second.review_blockers
    assert len(second.docs[model_path]["datasets"][0]["metrics"]) == 2

    # Reverse publication order: narrow scope first, then compound scope -> 2 distinct metrics
    rev_first = NativePlan(
        {},
        [
            claim(text="SUM(Amount)", target="合计", doc="r1"),
            claim(
                kind="filter",
                text="| Category = 'A' | 固定条件 |",
                target="合计",
                doc="r1",
                line=10,
            ),
        ],
        True,
        zone_b_catalog=catalog,
        document_texts={("r1", "v1"): doc_text},
    )
    for c in rev_first.claims:
        c.statement = c.statement.model_copy(
            update=dict(display_label="总额", applicable_scope="线上")
        )
    rev_first.build()
    rev_second = NativePlan(
        rev_first.docs,
        make_pair(),
        True,
        zone_b_catalog=catalog,
        document_texts={("a", "v1"): doc_text},
    )
    rev_second.build()
    assert not rev_second.review_blockers
    assert len(rev_second.docs[model_path]["datasets"][0]["metrics"]) == 2

    # Legacy single-line HEAD description replays cleanly, allows distinct narrow scope & blocks exc
    from copy import deepcopy

    legacy_docs = deepcopy(published.docs)
    legacy_metric = legacy_docs[model_path]["datasets"][0]["metrics"][0]
    orig_ref = legacy_metric["nonportable_extensions"][0]["data"]["ref"]
    legacy_metric["description"] = legacy_metric["description"].replace("\n", " · ")
    legacy_pair = make_pair()
    legacy_replay = NativePlan(
        legacy_docs,
        legacy_pair,
        True,
        zone_b_catalog=catalog,
        document_texts={("a", "v1"): doc_text},
    )
    assert legacy_replay.build() == []
    assert not legacy_replay.review_blockers
    assert all(c.destination == "reuse" and c.ref == orig_ref for c in legacy_pair)
    assert len(legacy_replay.docs[model_path]["datasets"][0]["metrics"]) == 1

    # Publishing narrow scope after legacy single-line compound asset creates 2 distinct metrics
    leg_narrow = claim(text="SUM(Amount)", target="合计", doc="ln")
    leg_narrow.statement = leg_narrow.statement.model_copy(
        update=dict(display_label="总额", applicable_scope="线上")
    )
    leg_narrow_flt = claim(
        kind="filter", text="| Category = 'A' | 固定条件 |", target="合计", doc="ln", line=10
    )
    leg_narrow_flt.statement = leg_narrow_flt.statement.model_copy(
        update=dict(display_label="总额", applicable_scope="线上")
    )
    leg_second = NativePlan(
        legacy_docs,
        [leg_narrow, leg_narrow_flt],
        True,
        zone_b_catalog=catalog,
        document_texts={("ln", "v1"): doc_text},
    )
    leg_second.build()
    assert not leg_second.review_blockers
    assert leg_narrow.destination == "metric"
    assert len(leg_second.docs[model_path]["datasets"][0]["metrics"]) == 2

    legacy_exc = claim(kind="exception", text="测试单除外", target="合计", doc="leg")
    legacy_exc.statement = legacy_exc.statement.model_copy(
        update=dict(applicable_scope="线上 · 会员", exceptions=["测试单除外"])
    )
    legacy_impact = NativePlan(legacy_docs, [legacy_exc], True, zone_b_catalog=catalog)
    legacy_impact.build()
    assert legacy_exc.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in legacy_impact.review_blockers)

    # Multi-filter variants (Category A & B) for same target replay cleanly with distinct refs
    ab_doc_a = (
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | A类 |\n"
    )
    ab_doc_b = (
        SINGLE_TABLE + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'B' | B类 |\n"
    )

    def make_ab():
        fa = claim(text="SUM(Amount)", target="合计", doc="ab1")
        flta = claim(
            kind="filter", text="| Category = 'A' | A类 |", target="合计", doc="ab1", line=10
        )
        fb = claim(text="SUM(Amount)", target="合计", doc="ab2")
        fltb = claim(
            kind="filter", text="| Category = 'B' | B类 |", target="合计", doc="ab2", line=10
        )
        return [fa, flta, fb, fltb]

    ab_texts = {("ab1", "v1"): ab_doc_a, ("ab2", "v1"): ab_doc_b}
    ab_init = make_ab()
    ab_pub = NativePlan({}, ab_init, True, zone_b_catalog=catalog, document_texts=ab_texts)
    ab_pub.build()
    assert len(ab_pub.sql_variant_refs) == 2
    assert ab_init[0].ref == ab_init[1].ref and ab_init[2].ref == ab_init[3].ref
    assert ab_init[0].ref != ab_init[2].ref
    ab_claims = make_ab()
    ab_rep = NativePlan(
        ab_pub.docs, ab_claims, True, zone_b_catalog=catalog, document_texts=ab_texts
    )
    assert ab_rep.build() == []
    assert not ab_rep.review_blockers
    assert all(c.destination == "reuse" for c in ab_claims)
    assert [c.ref for c in ab_claims] == [c.ref for c in ab_init]


def test_published_and_same_batch_synonym_display_name_conflicts():
    catalog = pinned()
    # 1. Published GMV (label=成交额) + GMV又称应收 + 应收=COUNT(Amount) (label=成交额)
    gmv_pub = claim(text="SUM(Amount)", target="GMV", doc="g1")
    gmv_pub.statement = gmv_pub.statement.model_copy(update=dict(display_label="成交额"))
    gmv_plan = NativePlan(
        {}, [gmv_pub], True, zone_b_catalog=catalog, document_texts={("g1", "v1"): SINGLE_TABLE}
    )
    gmv_plan.build()
    assert len(gmv_plan.sql_variant_refs) == 1

    syn_same_label = claim(kind="definition", text="GMV又称应收。", target="GMV", doc="g2")
    dup_same_label = claim(text="COUNT(Amount)", target="应收", doc="g3")
    dup_same_label.statement = dup_same_label.statement.model_copy(
        update=dict(display_label="成交额")
    )
    check_same_label = NativePlan(
        gmv_plan.docs,
        [syn_same_label, dup_same_label],
        True,
        zone_b_catalog=catalog,
        document_texts={("g3", "v1"): SINGLE_TABLE},
    )
    check_same_label.build()
    assert dup_same_label.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in check_same_label.review_blockers)

    # 2. Published lowercase gmv (display_label=成交额) + uppercase GMV又称应收 + 应收=SUM(Amount)
    low_pub = claim(text="SUM(Amount)", target="gmv", doc="lg1")
    low_pub.statement = low_pub.statement.model_copy(update=dict(display_label="成交额"))
    low_plan = NativePlan(
        {}, [low_pub], True, zone_b_catalog=catalog, document_texts={("lg1", "v1"): SINGLE_TABLE}
    )
    low_plan.build()
    low_syn = claim(kind="definition", text="GMV又称应收。", target="GMV", doc="lg2")
    low_dup = claim(text="SUM(Amount)", target="应收", doc="lg3")
    low_check = NativePlan(
        low_plan.docs,
        [low_syn, low_dup],
        True,
        zone_b_catalog=catalog,
        document_texts={("lg3", "v1"): SINGLE_TABLE},
    )
    low_check.build()
    assert low_dup.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in low_check.review_blockers)

    # 3. Same-batch GMV=SUM(Amount) + GMV又称应收 + 应收=COUNT(Amount) -> both isolated
    b_gmv = claim(text="SUM(Amount)", target="GMV", doc="sb1")
    b_syn = claim(kind="definition", text="GMV又称应收。", target="GMV", doc="sb2")
    b_ys = claim(text="COUNT(Amount)", target="应收", doc="sb3")
    b_ok = claim(text="SUM(Amount)", target="独立总额", doc="sb4")
    batch_plan = NativePlan(
        {},
        [b_gmv, b_syn, b_ys, b_ok],
        True,
        zone_b_catalog=catalog,
        document_texts={
            ("sb1", "v1"): SINGLE_TABLE,
            ("sb3", "v1"): SINGLE_TABLE,
            ("sb4", "v1"): SINGLE_TABLE,
        },
    )
    batch_plan.build()
    assert b_gmv.destination == "review_blocker" and b_ys.destination == "review_blocker"
    assert b_ok.destination == "metric"
    assert any(b["code"] == "METRIC_CONFLICT" for b in batch_plan.review_blockers)


def test_legacy_ungrounded_scope_whitespace_and_scoped_restriction_isolation():
    from copy import deepcopy

    catalog = pinned()
    # 4a. Legacy single-line `事件 · 全部 · 固定条件` without grounded topic refs
    ungrounded_doc = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 固定条件 |\n"
    )
    base_claim = claim(text="SUM(Amount)", target="合计", doc="u1")
    pub = NativePlan(
        {},
        [base_claim],
        True,
        zone_b_catalog=catalog,
        document_texts={("u1", "v1"): ungrounded_doc},
    )
    pub.build()
    model_path = next(p for p in pub.docs if p.startswith("semantic_models/"))
    legacy_docs = deepcopy(pub.docs)
    metric = legacy_docs[model_path]["datasets"][0]["metrics"][0]
    orig_ref = metric["nonportable_extensions"][0]["data"]["ref"]
    metric["nonportable_extensions"][0]["data"].pop("knowledge_refs", None)
    metric["description"] = "事件 · 全部 · 固定条件"
    # Remove any topic doc to guarantee ungrounded state
    legacy_docs = {k: v for k, v in legacy_docs.items() if not k.startswith("knowledge/")}

    replay_claim = claim(text="SUM(Amount)", target="合计", doc="u1")
    rep = NativePlan(
        legacy_docs,
        [replay_claim],
        True,
        zone_b_catalog=catalog,
        document_texts={("u1", "v1"): ungrounded_doc},
    )
    assert rep.build() == []
    assert not rep.review_blockers
    assert replay_claim.destination == "reuse" and replay_claim.ref == orig_ref
    assert len(rep.docs[model_path]["datasets"][0]["metrics"]) == 1

    same_exc = claim(kind="exception", text="测试单除外", target="合计", doc="u2")
    same_exc.statement = same_exc.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    exc_plan = NativePlan(legacy_docs, [same_exc], True, zone_b_catalog=catalog)
    exc_plan.build()
    assert same_exc.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in exc_plan.review_blockers)

    # 4b. Repeated internal scope whitespace with grounded topic replays cleanly and blocks exc
    def make_ws():
        f_item = claim(text="SUM(Amount)", target="合计", doc="ws1")
        f_item.statement = f_item.statement.model_copy(update=dict(applicable_scope="线上  会员"))
        flt = claim(
            kind="filter", text="| Category = 'A' | 固定条件 |", target="合计", doc="ws1", line=10
        )
        flt.statement = flt.statement.model_copy(update=dict(applicable_scope="线上  会员"))
        return [f_item, flt]

    ws_pub = NativePlan(
        {}, make_ws(), True, zone_b_catalog=catalog, document_texts={("ws1", "v1"): ungrounded_doc}
    )
    ws_pub.build()
    ws_legacy = deepcopy(ws_pub.docs)
    ws_mpath = next(p for p in ws_legacy if p.startswith("semantic_models/"))
    ws_metric = ws_legacy[ws_mpath]["datasets"][0]["metrics"][0]
    ws_orig_ref = ws_metric["nonportable_extensions"][0]["data"]["ref"]
    ws_metric["description"] = ws_metric["description"].replace("\n", " · ")
    ws_claims = make_ws()
    ws_rep = NativePlan(
        ws_legacy,
        ws_claims,
        True,
        zone_b_catalog=catalog,
        document_texts={("ws1", "v1"): ungrounded_doc},
    )
    assert ws_rep.build() == []
    assert not ws_rep.review_blockers
    assert all(c.destination == "reuse" and c.ref == ws_orig_ref for c in ws_claims)

    ws_exc = claim(kind="exception", text="测试单除外", target="合计", doc="ws2")
    ws_exc.statement = ws_exc.statement.model_copy(
        update=dict(applicable_scope="线上  会员", exceptions=["测试单除外"])
    )
    ws_impact = NativePlan(ws_legacy, [ws_exc], True, zone_b_catalog=catalog)
    ws_impact.build()
    assert ws_exc.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in ws_impact.review_blockers)

    # 5. Published online metric + incoming offline formula + online exception -> blocks online exc
    on_pub = claim(text="SUM(Amount)", target="合计", doc="on1")
    on_pub.statement = on_pub.statement.model_copy(update=dict(applicable_scope="线上"))
    on_plan = NativePlan(
        {}, [on_pub], True, zone_b_catalog=catalog, document_texts={("on1", "v1"): SINGLE_TABLE}
    )
    on_plan.build()
    off_formula = claim(text="SUM(Amount)", target="合计", doc="off1")
    off_formula.statement = off_formula.statement.model_copy(update=dict(applicable_scope="线下"))
    on_exc = claim(kind="exception", text="测试单除外", target="合计", doc="on2")
    on_exc.statement = on_exc.statement.model_copy(
        update=dict(applicable_scope="线上", exceptions=["测试单除外"])
    )
    scoped_plan = NativePlan(
        on_plan.docs,
        [off_formula, on_exc],
        True,
        zone_b_catalog=catalog,
        document_texts={("off1", "v1"): SINGLE_TABLE},
    )
    scoped_plan.build()
    assert on_exc.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in scoped_plan.review_blockers)
    assert not scoped_plan.unbound_variant_refs

    # 7. Substring non-dependency: blocked Bad=SUM( must not block Badge or Revenue=Badge*2
    bad = claim(text="SUM(", target="Bad", doc="d1")
    badge = claim(text="SUM(Amount)", target="Badge", doc="d2")
    rev = claim(text="Revenue = Badge * 2", target="Revenue", doc="d3")
    sub_plan = NativePlan(
        {},
        [bad, badge, rev],
        True,
        zone_b_catalog=catalog,
        document_texts={("d1", "v1"): SINGLE_TABLE, ("d2", "v1"): SINGLE_TABLE},
    )
    sub_plan.build()
    assert bad.destination == "review_blocker"
    assert badge.destination == "metric"
    assert rev.destination == "unassigned"


def test_promotion_filter_obligations_for_zhilimit_and_zhibao():
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from semantica_agent.modules.semantics.promotions import (
        equivalence_checks,
        promotion_verified,
        reviewed_expectations,
    )

    original = {
        "business_formula": "合计金额",
        "scope": "只保留会员订单",
        "pending_reason": "物理字段未核实",
        "unit": "元",
        "entity": "订单",
        "bindings": {"orders.amount": "field:orders.amount"},
        "depends_on_metrics": [],
        "metric_variants": [],
        "required_filters": [],
        "exceptions": [],
        "null_handling": "忽略空值",
        "time_window": {"status": "not_applicable", "reason": "未限定"},
        "effective_from": {"status": "not_applicable", "reason": "未限定"},
        "effective_to": {"status": "not_applicable", "reason": "未限定"},
        "rounding": {"status": "not_applicable", "reason": "未限定"},
        "precision": {"status": "not_applicable", "reason": "未限定"},
    }
    candidate = dict(original, expression={"sql": "SUM(orders.amount)"})
    checks = equivalence_checks(original, candidate)
    assert checks["required_filters_equivalence"]["passed"] is False

    exp_clean = reviewed_expectations(
        {
            "business_formula": "合计金额",
            "scope": "只保留会员订单",
            "pending_reason": "物理字段未核实",
        },
        "订单",
        {"orders.amount": "field:orders.amount"},
    )
    assert "required_filters" not in exp_clean

    engine = create_engine("sqlite:///:memory:")
    with Session(engine) as db:
        assert (
            promotion_verified(
                db,
                "proj",
                "metric:sales__m1",
                {"business_formula": "订单金额只限会员订单"},
                {"expression": {"sql": "SUM(amount)"}},
                None,
                None,
            )
            is False
        )


def test_compound_scope_separate_exception_and_synonym_block_published_metric():
    catalog = pinned()
    doc_text = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 固定条件 |\n"
    )
    f_item = claim(text="SUM(Amount)", target="合计", doc="a")
    f_item.statement = f_item.statement.model_copy(
        update=dict(display_label="总额", applicable_scope="线上 · 会员")
    )
    flt = claim(
        kind="filter", text="| Category = 'A' | 固定条件 |", target="合计", doc="a", line=10
    )
    flt.statement = flt.statement.model_copy(
        update=dict(display_label="总额", applicable_scope="线上 · 会员")
    )
    published = NativePlan(
        {}, [f_item, flt], True, zone_b_catalog=catalog, document_texts={("a", "v1"): doc_text}
    )
    published.build()

    # Separate exception under compound scope triggers METRIC_CONFLICT
    exc_claim = claim(kind="exception", text="测试单除外", target="合计", doc="b")
    exc_claim.statement = exc_claim.statement.model_copy(
        update=dict(applicable_scope="线上 · 会员", exceptions=["测试单除外"])
    )
    impact = NativePlan(published.docs, [exc_claim], True, zone_b_catalog=catalog)
    impact.build()
    assert exc_claim.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in impact.review_blockers)

    # Newly declared synonym targeting published metric + exception/formula -> METRIC_CONFLICT
    syn_new = claim(kind="definition", text="合计又称应收。", target="合计", doc="d")
    syn_new.statement = syn_new.statement.model_copy(update=dict(applicable_scope="线上 · 会员"))
    syn_exc = claim(kind="exception", text="测试单除外", target="应收", doc="e")
    syn_exc.statement = syn_exc.statement.model_copy(
        update=dict(applicable_scope="线上 · 会员", exceptions=["测试单除外"])
    )
    syn_impact = NativePlan(published.docs, [syn_new, syn_exc], True, zone_b_catalog=catalog)
    syn_impact.build()
    assert syn_exc.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in syn_impact.review_blockers)

    syn_exec_def = claim(kind="definition", text="合计又称应收。", target="合计", doc="f1")
    syn_exec_def.statement = syn_exec_def.statement.model_copy(
        update=dict(applicable_scope="线上 · 会员")
    )
    syn_exec_formula = claim(text="SUM(Amount)", target="应收", doc="f2")
    syn_exec_formula.statement = syn_exec_formula.statement.model_copy(
        update=dict(applicable_scope="线上 · 会员")
    )
    syn_exec_plan = NativePlan(
        published.docs,
        [syn_exec_def, syn_exec_formula],
        True,
        zone_b_catalog=catalog,
        document_texts={("f2", "v1"): SINGLE_TABLE},
    )
    syn_exec_plan.build()
    assert syn_exec_formula.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in syn_exec_plan.review_blockers)


def test_cross_doc_synonym_exception_blocks_new_executable_metric():
    catalog = pinned()
    formula_claim = claim(text="SUM(Amount)", target="合计", doc="a")
    exc_claim = claim(kind="exception", text="测试单除外", target="总额", doc="b")
    exc_claim.statement = exc_claim.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    syn_claim = claim(kind="definition", text="合计又称总额。", target="合计", doc="c")
    plan = NativePlan(
        {},
        [formula_claim, exc_claim, syn_claim],
        True,
        zone_b_catalog=catalog,
        document_texts={("a", "v1"): SINGLE_TABLE},
    )
    plan.build()
    assert formula_claim.destination == "pending_metrics"
    assert not plan.physical and not plan.sql_variant_refs


def test_reverse_alias_conflict_blocks_dependent_scenario():
    catalog = pinned()
    pub_claim = claim(text="SUM(Amount)", target="合计", doc="a")
    pub_claim.statement = pub_claim.statement.model_copy(update=dict(display_label="总额"))
    published = NativePlan(
        {}, [pub_claim], True, zone_b_catalog=catalog, document_texts={("a", "v1"): SINGLE_TABLE}
    )
    published.build()
    conflict_claim = claim(text="总额=收入+运费", target="总额", doc="b")
    scenario_claim = Claim(
        Narrative(
            target="看板",
            business_domain=pub_claim.statement.business_domain,
            statement_type="scenario",
            assertion="看板查看合计。",
            metric_names=["合计"],
        ),
        conflict_claim.sources,
    )
    plan = NativePlan(
        published.docs, [conflict_claim, scenario_claim], True, zone_b_catalog=catalog
    )
    plan.build()
    assert conflict_claim.destination in ("conflict", "review_blocker")
    assert scenario_claim.destination == "review_blocker"
    assert "看板" in plan.blocked_targets

    # Embedded Chinese alias inside prose formula (both published & newly declared synonyms)
    conflict_orig = claim(text="合计=收入+运费", target="合计", doc="b")
    embedded = claim(text="应收=总额加服务费", target="应收", doc="b", line=3)
    plan2 = NativePlan(published.docs, [conflict_orig, embedded], True, zone_b_catalog=catalog)
    plan2.build()
    assert conflict_orig.destination in ("conflict", "review_blocker")
    assert embedded.destination == "review_blocker"
    assert "应收" in plan2.blocked_targets

    conflict_orig2 = claim(text="合计=收入+运费", target="合计", doc="b2")
    syn_decl = claim(kind="definition", text="合计又称应收。", target="合计", doc="b3")
    embedded_syn = claim(text="账单=应收加服务费", target="账单", doc="b4")
    plan3 = NativePlan(
        published.docs, [conflict_orig2, syn_decl, embedded_syn], True, zone_b_catalog=catalog
    )
    plan3.build()
    assert conflict_orig2.destination in ("conflict", "review_blocker")
    assert embedded_syn.destination == "review_blocker"
    assert "账单" in plan3.blocked_targets


@pytest.mark.parametrize(
    "formula", ["订单金额（只看已支付订单）", "订单金额只保留会员订单", "订单金额只包括会员订单"]
)
def test_sqlite_promotion_rejects_formula_embedded_filter_even_with_physical_only_reason(
    warehouse, formula
):
    with warehouse[2]() as db:
        assert not promotion_verified(
            db,
            "proj",
            "metric:d__m",
            {
                "ref": "metric:d__m",
                "business_formula": formula,
                "pending_reason": "物理字段未核实",
            },
            {"expression": {"sql": "SUM(amount)"}},
            None,
            None,
        )


def test_substantive_note_condition_prevents_silent_executable_admission():
    doc_text = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Category = 'A' | 仅统计金额大于零的订单 |\n"
    )
    f_item = claim(text="SUM(Amount)", target="合计", doc="sn1")
    flt = claim(
        kind="filter",
        text="| Category = 'A' | 仅统计金额大于零的订单 |",
        target="合计",
        doc="sn1",
        line=10,
    )
    plan = NativePlan(
        {}, [f_item, flt], True, zone_b_catalog=pinned(), document_texts={("sn1", "v1"): doc_text}
    )
    plan.build()
    assert f_item.destination == "pending_metrics"
    assert not plan.sql_variant_refs


def test_same_document_scoped_filter_does_not_attach_to_other_scope_metric():
    catalog = pinned()
    pub_claim = claim(text="SUM(Amount)", target="GMV", doc="p1")
    pub_claim.statement = pub_claim.statement.model_copy(update=dict(applicable_scope="线上"))
    pub = NativePlan(
        {}, [pub_claim], True, zone_b_catalog=catalog, document_texts={("p1", "v1"): SINGLE_TABLE}
    )
    pub.build()

    doc_text = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 固定条件 |\n"
    )
    off_formula = claim(text="SUM(Amount)", target="GMV", doc="d1")
    off_formula.statement = off_formula.statement.model_copy(update=dict(applicable_scope="线下"))
    on_filter = claim(
        kind="filter",
        text="| Category = 'A' | 固定条件 |",
        target="GMV",
        doc="d1",
        line=10,
    )
    on_filter.statement = on_filter.statement.model_copy(update=dict(applicable_scope="线上"))
    plan = NativePlan(
        pub.docs,
        [off_formula, on_filter],
        True,
        zone_b_catalog=catalog,
        document_texts={("d1", "v1"): doc_text},
    )
    plan.build()
    assert on_filter.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in plan.review_blockers)


def test_mixed_case_synonym_and_pending_alias_conflicts():
    catalog = pinned()
    # Mixed-case GmV displayed as 成交额 + GMV又称应收 + 应收=SUM(Amount)
    pub_gmv = claim(text="SUM(Amount)", target="GmV", doc="m1")
    pub_gmv.statement = pub_gmv.statement.model_copy(update=dict(display_label="成交额"))
    pub = NativePlan(
        {}, [pub_gmv], True, zone_b_catalog=catalog, document_texts={("m1", "v1"): SINGLE_TABLE}
    )
    pub.build()
    syn = claim(kind="definition", text="GMV又称应收。", target="GMV", doc="m2")
    dup = claim(text="SUM(Amount)", target="应收", doc="m3")
    check = NativePlan(
        pub.docs,
        [syn, dup],
        True,
        zone_b_catalog=catalog,
        document_texts={("m3", "v1"): SINGLE_TABLE},
    )
    check.build()
    assert dup.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in check.review_blockers)

    # Published pending GMV (with exception) + GMV又称应收 + unrestricted 应收=SUM(Amount)
    pend_gmv = claim(text="SUM(Amount)", target="GMV", doc="pm1")
    pend_gmv.statement = pend_gmv.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    pend_plan = NativePlan(
        {}, [pend_gmv], True, zone_b_catalog=catalog, document_texts={("pm1", "v1"): SINGLE_TABLE}
    )
    pend_plan.build()
    assert pend_gmv.destination == "pending_metrics"
    p_syn = claim(kind="definition", text="GMV又称应收。", target="GMV", doc="pm2")
    p_alias = claim(text="SUM(Amount)", target="应收", doc="pm3")
    p_check = NativePlan(
        pend_plan.docs,
        [p_syn, p_alias],
        True,
        zone_b_catalog=catalog,
        document_texts={("pm3", "v1"): SINGLE_TABLE},
    )
    p_check.build()
    assert p_alias.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in p_check.review_blockers)


def test_compound_default_scope_legacy_online_and_normalized_joint_scopes():
    from copy import deepcopy

    catalog = pinned()
    # 4a. Compound scope `全部 · 会员` without notes blocks same-scope exception
    c_pub = claim(text="SUM(Amount)", target="合计", doc="cd1")
    c_pub.statement = c_pub.statement.model_copy(update=dict(applicable_scope="全部 · 会员"))
    p1 = NativePlan(
        {}, [c_pub], True, zone_b_catalog=catalog, document_texts={("cd1", "v1"): SINGLE_TABLE}
    )
    p1.build()
    c_exc = claim(kind="exception", text="测试单除外", target="合计", doc="cd2")
    c_exc.statement = c_exc.statement.model_copy(
        update=dict(applicable_scope="全部 · 会员", exceptions=["测试单除外"])
    )
    p1_check = NativePlan(p1.docs, [c_exc], True, zone_b_catalog=catalog)
    p1_check.build()
    assert c_exc.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in p1_check.review_blockers)

    # 4b. Legacy ungrounded `事件 · 线上 · 固定条件` blocks same-scope `线上` exception
    legacy_docs = deepcopy(p1.docs)
    mpath = next(p for p in legacy_docs if p.startswith("semantic_models/"))
    legacy_docs[mpath]["datasets"][0]["metrics"][0]["description"] = "事件 · 线上 · 固定条件"
    on_exc = claim(kind="exception", text="测试单除外", target="合计", doc="lo1")
    on_exc.statement = on_exc.statement.model_copy(
        update=dict(applicable_scope="线上", exceptions=["测试单除外"])
    )
    lo_check = NativePlan(legacy_docs, [on_exc], True, zone_b_catalog=catalog)
    lo_check.build()
    assert on_exc.destination == "review_blocker"

    # 5a. Jointly published `线上  会员` + `线下` blocks conflicting `COUNT(Amount)` for `线上 会员`
    j1 = claim(text="SUM(Amount)", target="合计", doc="j1")
    j1.statement = j1.statement.model_copy(update=dict(applicable_scope="线上  会员"))
    j2 = claim(text="SUM(Amount)", target="合计", doc="j2")
    j2.statement = j2.statement.model_copy(update=dict(applicable_scope="线下"))
    joint = NativePlan(
        {},
        [j1, j2],
        True,
        zone_b_catalog=catalog,
        document_texts={("j1", "v1"): SINGLE_TABLE, ("j2", "v1"): SINGLE_TABLE},
    )
    joint.build()
    jmpath = next(p for p in joint.docs if p.startswith("semantic_models/"))
    assert len(joint.docs[jmpath]["datasets"][0]["metrics"]) == 2
    j3 = claim(text="COUNT(Amount)", target="合计", doc="j3")
    j3.statement = j3.statement.model_copy(update=dict(applicable_scope="线上 会员"))
    joint_check = NativePlan(
        joint.docs, [j3], True, zone_b_catalog=catalog, document_texts={("j3", "v1"): SINGLE_TABLE}
    )
    joint_check.build()
    assert j3.destination in ("conflict", "review_blocker")
    assert len(joint_check.docs[jmpath]["datasets"][0]["metrics"]) == 2

    # 5b. Overlapping pending windows across `线上  会员` vs `线上 会员` are blocked
    w1 = claim(text="SUM(Amount)", target="合计", doc="w1")
    w1.statement = w1.statement.model_copy(
        update=dict(
            applicable_scope="线上  会员",
            effective_from="2026-01-01",
            effective_to="2026-01-31",
        )
    )
    w2 = claim(text="SUM(Amount)", target="合计", doc="w2")
    w2.statement = w2.statement.model_copy(
        update=dict(
            applicable_scope="线上  会员",
            effective_from="2026-02-01",
            effective_to="2026-02-28",
        )
    )
    w_pub = NativePlan(
        {},
        [w1, w2],
        True,
        zone_b_catalog=catalog,
        document_texts={("w1", "v1"): SINGLE_TABLE, ("w2", "v1"): SINGLE_TABLE},
    )
    w_pub.build()
    w3 = claim(text="SUM(Amount)", target="合计", doc="w3")
    w3.statement = w3.statement.model_copy(
        update=dict(
            applicable_scope="线上 会员",
            effective_from="2026-02-28",
            effective_to="2026-03-31",
        )
    )
    w_check = NativePlan(
        w_pub.docs, [w3], True, zone_b_catalog=catalog, document_texts={("w3", "v1"): SINGLE_TABLE}
    )
    w_check.build()
    assert w3.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in w_check.review_blockers)


def test_braced_multiword_metric_ref_not_blocked_by_prefix_word():
    catalog = pinned()
    bad = claim(text="SUM(", target="Bad", doc="bw1")
    bad_rate = claim(text="SUM(Amount)", target="Bad Rate", doc="bw2")
    rev = claim(text="Revenue = ${Bad Rate} * 2", target="Revenue", doc="bw3")
    plan = NativePlan(
        {},
        [bad, bad_rate, rev],
        True,
        zone_b_catalog=catalog,
        document_texts={("bw1", "v1"): SINGLE_TABLE, ("bw2", "v1"): SINGLE_TABLE},
    )
    plan.build()
    assert bad.destination == "review_blocker"
    assert bad_rate.destination == "metric"
    assert rev.destination == "unassigned"


def test_promotion_rejects_zhibaokuo_filter_scope():
    original = {
        "business_formula": "合计金额",
        "scope": "只包括会员订单",
        "pending_reason": "物理字段未核实",
        "unit": "元",
        "entity": "订单",
        "bindings": {"orders.amount": "field:orders.amount"},
        "depends_on_metrics": [],
        "metric_variants": [],
        "required_filters": [],
        "exceptions": [],
        "null_handling": "忽略空值",
        "time_window": {"status": "not_applicable", "reason": "未限定"},
        "effective_from": {"status": "not_applicable", "reason": "未限定"},
        "effective_to": {"status": "not_applicable", "reason": "未限定"},
        "rounding": {"status": "not_applicable", "reason": "未限定"},
        "precision": {"status": "not_applicable", "reason": "未限定"},
    }
    candidate = dict(original, expression={"sql": "SUM(orders.amount)"})
    checks = equivalence_checks(original, candidate)
    assert checks["required_filters_equivalence"]["passed"] is False

    original_order_zhi = dict(original, scope="订单只包括会员订单")
    assert (
        equivalence_checks(original_order_zhi, dict(candidate, scope="订单只包括会员订单"))[
            "required_filters_equivalence"
        ]["passed"]
        is False
    )


def test_round9_substantive_notes_contradictions_and_unattributed_rows():
    catalog = pinned()
    # 1. Substantive notes 测试单除外 / 金额须大于零 degrade to pending_metrics
    for note in ("测试单除外", "金额须大于零"):
        doc = (
            SINGLE_TABLE
            + FIELD_LABELS
            + f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | {note} |\n"
        )
        f_item = claim(text="SUM(Amount)", target="合计", doc="n1")
        flt = claim(
            kind="filter",
            text=f"| Category = 'A' | {note} |",
            target="合计",
            doc="n1",
            line=10,
        )
        plan = NativePlan(
            {}, [f_item, flt], True, zone_b_catalog=catalog, document_texts={("n1", "v1"): doc}
        )
        plan.build()
        assert f_item.destination == "pending_metrics"
        assert not plan.sql_variant_refs

    # 2. Unattributed Markdown row with substantive note degrades even without filter claim
    doc_pos = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Category = 'A' | 仅统计金额大于零的订单 |\n"
    )
    f_only = claim(text="SUM(Amount)", target="合计", doc="u1")
    p_unattr = NativePlan(
        {}, [f_only], True, zone_b_catalog=catalog, document_texts={("u1", "v1"): doc_pos}
    )
    p_unattr.build()
    assert f_only.destination == "pending_metrics"
    assert not p_unattr.sql_variant_refs

    # 3. Contradictory substantive note (>0 vs <0) preserves explanation & triggers conflict
    f_pos = claim(text="SUM(Amount)", target="合计", doc="c1")
    flt_pos = claim(
        kind="filter",
        text="| Category = 'A' | 仅统计金额大于零的订单 |",
        target="合计",
        doc="c1",
        line=10,
    )
    pub_pos = NativePlan(
        {}, [f_pos, flt_pos], True, zone_b_catalog=catalog, document_texts={("c1", "v1"): doc_pos}
    )
    pub_pos.build()
    assert f_pos.destination == "pending_metrics"
    topic_md = next(d["markdown"] for p, d in pub_pos.docs.items() if p.startswith("knowledge/"))
    assert "仅统计金额大于零的订单" in topic_md

    doc_neg = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Category = 'A' | 仅统计金额小于零的订单 |\n"
    )
    f_neg = claim(text="SUM(Amount)", target="合计", doc="c2")
    flt_neg = claim(
        kind="filter",
        text="| Category = 'A' | 仅统计金额小于零的订单 |",
        target="合计",
        doc="c2",
        line=10,
    )
    contra = NativePlan(
        pub_pos.docs,
        [f_neg, flt_neg],
        True,
        zone_b_catalog=catalog,
        document_texts={("c2", "v1"): doc_neg},
    )
    contra.build()
    assert f_neg.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in contra.review_blockers)


def test_round9_cross_target_domain_filter_same_batch_ws_and_scenario_isolation():
    catalog = pinned()
    # 4. Published GMV + Other=SUM(Amount) + GMV filter in one doc -> GMV filter blocked, Other ok
    gmv_pub = claim(text="SUM(Amount)", target="GMV", doc="g0")
    pub = NativePlan(
        {}, [gmv_pub], True, zone_b_catalog=catalog, document_texts={("g0", "v1"): SINGLE_TABLE}
    )
    pub.build()
    doc_f = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 固定条件 |\n"
    )
    other_f = claim(text="SUM(Amount)", target="Other", doc="d1")
    gmv_flt = claim(
        kind="filter", text="| Category = 'A' | 固定条件 |", target="GMV", doc="d1", line=10
    )
    p4 = NativePlan(
        pub.docs,
        [other_f, gmv_flt],
        True,
        zone_b_catalog=catalog,
        document_texts={("d1", "v1"): doc_f},
    )
    p4.build()
    assert gmv_flt.destination == "review_blocker"
    assert other_f.destination == "metric"

    # 5. Same-batch SUM (`线上  会员` + `线下`) + COUNT (`线上 会员`) -> conflict, not 3 metrics
    s1 = claim(text="SUM(Amount)", target="合计", doc="s1")
    s1.statement = s1.statement.model_copy(update=dict(applicable_scope="线上  会员"))
    s2 = claim(text="SUM(Amount)", target="合计", doc="s2")
    s2.statement = s2.statement.model_copy(update=dict(applicable_scope="线下"))
    s3 = claim(text="COUNT(Amount)", target="合计", doc="s3")
    s3.statement = s3.statement.model_copy(update=dict(applicable_scope="线上 会员"))
    p5 = NativePlan(
        {},
        [s1, s2, s3],
        True,
        zone_b_catalog=catalog,
        document_texts={
            ("s1", "v1"): SINGLE_TABLE,
            ("s2", "v1"): SINGLE_TABLE,
            ("s3", "v1"): SINGLE_TABLE,
        },
    )
    p5.build()
    assert any(b["code"] == "METRIC_CONFLICT" for b in p5.review_blockers)
    assert not p5.sql_variant_refs

    # 7. Conflicting prose formulas + dependent + independent -> isolates conflict, builds indep
    c_a = claim(text="合计=收入+运费", target="合计", doc="p7a")
    c_b = claim(text="合计=收入-运费", target="合计", doc="p7b")
    c_dep = claim(text="应收=合计+服务费", target="应收", doc="p7c")
    c_ind = claim(text="独立=本金+利息", target="独立", doc="p7d")
    p7 = NativePlan({}, [c_a, c_b, c_dep, c_ind], True, zone_b_catalog=catalog)
    p7.build()
    assert c_a.destination == "conflict" and c_b.destination == "conflict"
    assert c_dep.destination == "review_blocker"
    assert c_ind.destination == "unassigned"

    # 8. Mixed-case published GmV (label=成交额) + GMV exc + scenario(成交额) -> both blocked
    ont_doc = {
        "ontology/sales.ontology.yaml": {
            "version": "0.3.0.dev0",
            "name": "sales",
            "description": "统计",
            "ontology": [
                {
                    "concept": "Event",
                    "type": "ValueType",
                    "extends": ["String"],
                    "description": "事件",
                    "annotations": {
                        "semantica": {
                            "schema_version": 1,
                            "ref": "concept:sales__event",
                            "display_name": "事件",
                        }
                    },
                }
            ],
        }
    }
    mc_pub = claim(text="SUM(Amount)", target="GmV", doc="mc1")
    mc_pub.statement = mc_pub.statement.model_copy(update=dict(display_label="成交额"))
    mc_plan = NativePlan(
        ont_doc,
        [mc_pub],
        True,
        zone_b_catalog=catalog,
        document_texts={("mc1", "v1"): SINGLE_TABLE},
    )
    mc_plan.build()
    mc_exc = claim(kind="exception", text="测试单除外", target="GMV", doc="mc2")
    mc_exc.statement = mc_exc.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    mc_scen = Claim(
        Narrative(
            target="看板",
            business_domain=mc_pub.statement.business_domain,
            statement_type="scenario",
            assertion="看板查看成交额。",
            metric_names=["成交额"],
        ),
        mc_exc.sources,
    )
    mc_check = NativePlan(mc_plan.docs, [mc_exc, mc_scen], True, zone_b_catalog=catalog)
    mc_check.build()
    assert mc_exc.destination == "review_blocker"
    assert mc_scen.destination == "review_blocker"

    # Non-blocking: distinct ASCII names `Order Value` vs `order_value` do not falsely collide
    ov_pub = claim(text="SUM(Amount)", target="Order Value", doc="ov1")
    ov_plan = NativePlan(
        {}, [ov_pub], True, zone_b_catalog=catalog, document_texts={("ov1", "v1"): SINGLE_TABLE}
    )
    ov_plan.build()
    ov_other = claim(text="SUM(Amount)", target="order_value", doc="ov2")
    ov_check = NativePlan(
        ov_plan.docs,
        [ov_other],
        True,
        zone_b_catalog=catalog,
        document_texts={("ov2", "v1"): SINGLE_TABLE},
    )
    ov_check.build()
    assert not ov_check.review_blockers
    assert ov_other.destination == "metric"


def test_round10_fail_closed_notes_bullets_alias_filters_and_agg_deps():
    catalog = pinned()
    # 1. Fail-closed filter notes: Only paid orders & 支付成功才计入 degrade to pending
    for note in ("Only paid orders", "支付成功才计入"):
        doc = (
            SINGLE_TABLE
            + FIELD_LABELS
            + f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | {note} |\n"
        )
        f_item = claim(text="SUM(Amount)", target="合计", doc="fc1")
        flt = claim(
            kind="filter",
            text=f"| Category = 'A' | {note} |",
            target="合计",
            doc="fc1",
            line=10,
        )
        plan = NativePlan(
            {}, [f_item, flt], True, zone_b_catalog=catalog, document_texts={("fc1", "v1"): doc}
        )
        plan.build()
        assert f_item.destination == "pending_metrics"
        assert not plan.sql_variant_refs

    # 2. Bullet restrictions under ## WHERE 过滤条件 without separate filter claim degrade
    for bullet in ("- 测试单除外", "- 金额须大于零"):
        doc = SINGLE_TABLE + f"## WHERE 过滤条件\n{bullet}\n"
        f_item = claim(text="SUM(Amount)", target="合计", doc="wb1")
        plan = NativePlan(
            {}, [f_item], True, zone_b_catalog=catalog, document_texts={("wb1", "v1"): doc}
        )
        plan.build()
        assert f_item.destination == "pending_metrics"
        assert not plan.sql_variant_refs

    # 3. Dropped filter lines from blocked peer never leak onto remaining target on retry
    doc_f = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 固定条件 |\n"
    )
    flt_line = doc_f.splitlines().index("| Category = 'A' | 固定条件 |") + 1
    other_retry = claim(text="SUM(Amount)", target="Other", doc="d1")
    retry_plan = NativePlan(
        {},
        [other_retry],
        True,
        zone_b_catalog=catalog,
        document_texts={("d1", "v1"): doc_f},
        dropped_filter_lines={("d1", "v1"): {flt_line}},
    )
    retry_plan.build()
    assert other_retry.destination == "metric"
    mpath = next(p for p in retry_plan.docs if p.startswith("semantic_models/"))
    m_ext = retry_plan.docs[mpath]["datasets"][0]["metrics"][0]["nonportable_extensions"][0]["data"]
    assert not m_ext.get("required_filters")

    # 4. New GMV (label=成交额) in doc A + Other + 成交额 filter in doc B -> no steal onto Other
    gmv_new = claim(text="SUM(Amount)", target="GMV", doc="da")
    gmv_new.statement = gmv_new.statement.model_copy(update=dict(display_label="成交额"))
    other_b = claim(text="SUM(Amount)", target="Other", doc="db")
    alias_flt = claim(
        kind="filter", text="| Category = 'A' | 固定条件 |", target="成交额", doc="db", line=10
    )
    p4 = NativePlan(
        {},
        [gmv_new, other_b, alias_flt],
        True,
        zone_b_catalog=catalog,
        document_texts={("da", "v1"): SINGLE_TABLE, ("db", "v1"): doc_f},
    )
    p4.build()
    assert other_b.destination == "metric"
    assert alias_flt.destination == "review_blocker"

    # 5. Promotion scope/formula `金额须大于零` fails equivalence checks
    original = {
        "business_formula": "合计金额",
        "scope": "金额须大于零",
        "pending_reason": "物理字段未核实",
        "unit": "元",
        "entity": "订单",
        "bindings": {"orders.amount": "field:orders.amount"},
        "depends_on_metrics": [],
        "metric_variants": [],
        "required_filters": [],
        "exceptions": [],
        "null_handling": "忽略空值",
        "time_window": {"status": "not_applicable", "reason": "未限定"},
        "effective_from": {"status": "not_applicable", "reason": "未限定"},
        "effective_to": {"status": "not_applicable", "reason": "未限定"},
        "rounding": {"status": "not_applicable", "reason": "未限定"},
        "precision": {"status": "not_applicable", "reason": "未限定"},
    }
    checks = equivalence_checks(original, dict(original, expression={"sql": "SUM(orders.amount)"}))
    assert checks["required_filters_equivalence"]["passed"] is False

    # 6. Mixed-case underscored `GmV_Sales` (label=成交额) + `GMV_SALES` exception -> conflict
    gs_pub = claim(text="SUM(Amount)", target="GmV_Sales", doc="gs1")
    gs_pub.statement = gs_pub.statement.model_copy(update=dict(display_label="成交额"))
    gs_plan = NativePlan(
        {}, [gs_pub], True, zone_b_catalog=catalog, document_texts={("gs1", "v1"): SINGLE_TABLE}
    )
    gs_plan.build()
    gs_exc = claim(kind="exception", text="测试单除外", target="GMV_SALES", doc="gs2")
    gs_exc.statement = gs_exc.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    gs_check = NativePlan(gs_plan.docs, [gs_exc], True, zone_b_catalog=catalog)
    gs_check.build()
    assert gs_exc.destination == "review_blocker"

    # 7. Derived=AGG(orders.Bad) is isolated when Bad fails grain mismatch
    bad_g = claim(target="Bad", text="SUM(Amount)", doc="bg1")
    good_g = claim(target="Good", text="SUM(Amount)", doc="bg2")
    derived_agg = claim(target="Derived", text="Derived=AGG(orders.Bad)", doc="bg3")
    p7 = NativePlan(
        {},
        [bad_g, good_g, derived_agg],
        True,
        zone_b_catalog=catalog,
        document_texts={
            ("bg1", "v1"): SINGLE_TABLE.replace("EventID", "Category"),
            ("bg2", "v1"): SINGLE_TABLE,
        },
    )
    p7.build()
    assert bad_g.destination == "review_blocker"
    assert derived_agg.destination == "review_blocker"
    assert good_g.destination == "metric"


def test_round11_dash_notes_bullet_contradiction_paren_filter_and_sql_literal_isolation():
    catalog = pinned()
    # 1a. WHERE row `| — | 只看已支付订单 |` and `| — | 保留两位小数 |` degrade to pending
    for note in ("只看已支付订单", "保留两位小数"):
        doc = SINGLE_TABLE + f"## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| — | {note} |\n"
        f_item = claim(text="SUM(Amount)", target="合计", doc="dn1")
        plan = NativePlan(
            {}, [f_item], True, zone_b_catalog=catalog, document_texts={("dn1", "v1"): doc}
        )
        plan.build()
        assert f_item.destination == "pending_metrics"
        assert not plan.sql_variant_refs

    # 1b. Structured EXPLANATORY note containing `测试单除外` degrades to pending
    exp_claim = claim(text="SUM(Amount)", target="合计", doc="se1")
    exp_claim.sources[0].rules = [
        dict(
            fingerprint=semantic_fingerprint(exp_claim.statement),
            physical_evidence=[
                dict(
                    candidate_id="c1",
                    formula="SUM(Amount)",
                    formula_span="L2-L2",
                    source_tables=[TABLE],
                    grain_columns=["EventID"],
                    dimensions=[],
                    filters=[
                        dict(
                            kind="REQUIRED",
                            expression="Category = 'A'",
                            source_span="L2-L2",
                        ),
                        dict(
                            kind="EXPLANATORY",
                            expression="测试单除外",
                            source_span="L2-L2",
                        ),
                    ],
                )
            ],
        )
    ]
    exp_plan = NativePlan(
        {}, [exp_claim], True, zone_b_catalog=catalog, document_texts={("se1", "v1"): FIELD_LABELS}
    )
    exp_plan.build()
    assert exp_claim.destination == "pending_metrics"
    assert not exp_plan.sql_variant_refs

    # 2. Contradictory WHERE bullets (- 金额须大于零 vs - 金额须小于零) conflict & keep topic text
    from semantica_agent.modules.distillation.topic_evidence import SourceSpan

    b_pos = claim(text="SUM(Amount)", target="合计", doc="bp1")
    p_pos = NativePlan(
        {},
        [b_pos],
        True,
        zone_b_catalog=catalog,
        document_texts={("bp1", "v1"): SINGLE_TABLE + "## WHERE 过滤条件\n- 金额须大于零\n"},
        document_lines={
            ("bp1", "v1"): {6: SourceSpan(doc_id="bp1", version_id="v1", start_line=6, end_line=6)}
        },
    )
    p_pos.build()
    assert b_pos.destination == "pending_metrics"
    topic_md = next(d["markdown"] for p, d in p_pos.docs.items() if p.startswith("knowledge/"))
    assert "金额须大于零" in topic_md
    b_neg = claim(text="SUM(Amount)", target="合计", doc="bp2")
    p_neg = NativePlan(
        p_pos.docs,
        [b_neg],
        True,
        zone_b_catalog=catalog,
        document_texts={("bp2", "v1"): SINGLE_TABLE + "## WHERE 过滤条件\n- 金额须小于零\n"},
        document_lines={
            ("bp2", "v1"): {6: SourceSpan(doc_id="bp2", version_id="v1", start_line=6, end_line=6)}
        },
    )
    p_neg.build()
    assert b_neg.destination == "review_blocker"
    assert any(b["code"] == "METRIC_CONFLICT" for b in p_neg.review_blockers)

    # 4. Parenthesized predicate `(Category = 'A')` conflicts with pending `Category = 'A'`
    doc_a = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| Category = 'A' | 固定条件 |\n"
    )
    doc_p = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| (Category = 'A') | 固定条件 |\n"
    )
    p_exc = claim(text="SUM(Amount)", target="合计", doc="pa1")
    p_exc.statement = p_exc.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    pa_plan = NativePlan(
        {}, [p_exc], True, zone_b_catalog=catalog, document_texts={("pa1", "v1"): doc_a}
    )
    pa_plan.build()
    assert p_exc.destination == "pending_metrics"
    p_rep = claim(text="SUM(Amount)", target="合计", doc="pa2")
    rep_plan = NativePlan(
        pa_plan.docs, [p_rep], True, zone_b_catalog=catalog, document_texts={("pa2", "v1"): doc_p}
    )
    rep_plan.build()
    assert p_rep.destination in ("conflict", "review_blocker")
    assert not rep_plan.sql_variant_refs

    # 5. Promotion rejects `测试订单不参与统计` scope and `订单金额为正` SQLite formula
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    orig = {
        "business_formula": "合计金额",
        "scope": "测试订单不参与统计",
        "pending_reason": "物理字段未核实",
        "unit": "元",
        "entity": "订单",
        "bindings": {"orders.amount": "field:orders.amount"},
        "depends_on_metrics": [],
        "metric_variants": [],
        "required_filters": [],
        "exceptions": [],
        "null_handling": "忽略空值",
        "time_window": {"status": "not_applicable", "reason": "未限定"},
        "effective_from": {"status": "not_applicable", "reason": "未限定"},
        "effective_to": {"status": "not_applicable", "reason": "未限定"},
        "rounding": {"status": "not_applicable", "reason": "未限定"},
        "precision": {"status": "not_applicable", "reason": "未限定"},
    }
    assert (
        equivalence_checks(orig, dict(orig, expression={"sql": "SUM(orders.amount)"}))[
            "exceptions_equivalence"
        ]["passed"]
        is False
    )
    with Session(create_engine("sqlite:///:memory:")) as db:
        assert not promotion_verified(
            db,
            "proj",
            "metric:d__m",
            {"business_formula": "订单金额为正"},
            {"expression": {"sql": "SUM(amount)"}},
            None,
            None,
        )

    # 6. `GmV_Sales` displayed as ASCII `Revenue` blocks `GMV_SALES` exc & conflicting COUNT;
    #    `Order Value` displayed as `成交额` does NOT conflate with `order_value`
    rev_pub = claim(text="SUM(Amount)", target="GmV_Sales", doc="rv1")
    rev_pub.statement = rev_pub.statement.model_copy(update=dict(display_label="Revenue"))
    rv_plan = NativePlan(
        {}, [rev_pub], True, zone_b_catalog=catalog, document_texts={("rv1", "v1"): SINGLE_TABLE}
    )
    rv_plan.build()
    rv_exc = claim(kind="exception", text="测试单除外", target="GMV_SALES", doc="rv2")
    rv_exc.statement = rv_exc.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    rv_check = NativePlan(rv_plan.docs, [rv_exc], True, zone_b_catalog=catalog)
    rv_check.build()
    assert rv_exc.destination == "review_blocker"
    rv_cnt = claim(text="COUNT(Amount)", target="GMV_SALES", doc="rv3")
    rv_cnt_check = NativePlan(
        rv_plan.docs,
        [rv_cnt],
        True,
        zone_b_catalog=catalog,
        document_texts={("rv3", "v1"): SINGLE_TABLE},
    )
    rv_cnt_check.build()
    assert rv_cnt.destination in ("conflict", "review_blocker")

    ov_zh = claim(text="SUM(Amount)", target="Order Value", doc="oz1")
    ov_zh.statement = ov_zh.statement.model_copy(update=dict(display_label="成交额"))
    oz_plan = NativePlan(
        {}, [ov_zh], True, zone_b_catalog=catalog, document_texts={("oz1", "v1"): SINGLE_TABLE}
    )
    oz_plan.build()
    oz_u = claim(text="SUM(Amount)", target="order_value", doc="oz2")
    oz_check = NativePlan(
        oz_plan.docs,
        [oz_u],
        True,
        zone_b_catalog=catalog,
        document_texts={("oz2", "v1"): SINGLE_TABLE},
    )
    oz_check.build()
    assert not oz_check.review_blockers and oz_u.destination == "metric"

    # 7. Published scope `全部` blocks narrower scope `线上` exception
    all_pub = claim(text="SUM(Amount)", target="合计", doc="ap1")
    all_plan = NativePlan(
        {}, [all_pub], True, zone_b_catalog=catalog, document_texts={("ap1", "v1"): SINGLE_TABLE}
    )
    all_plan.build()
    sub_exc = claim(kind="exception", text="测试单除外", target="合计", doc="ap2")
    sub_exc.statement = sub_exc.statement.model_copy(
        update=dict(applicable_scope="线上", exceptions=["测试单除外"])
    )
    sub_check = NativePlan(all_plan.docs, [sub_exc], True, zone_b_catalog=catalog)
    sub_check.build()
    assert sub_exc.destination == "review_blocker"

    # 8. SQL string literal `'Bad'` inside CASE WHEN never creates false dependency on blocked `Bad`
    bad_g = claim(target="Bad", text="SUM(Amount)", doc="sl1")
    lit_m = claim(
        target="有效笔数",
        text="COUNT(DISTINCT CASE WHEN Category = 'Bad' THEN Amount END)",
        doc="sl2",
    )
    lit_plan = NativePlan(
        {},
        [bad_g, lit_m],
        True,
        zone_b_catalog=catalog,
        document_texts={
            ("sl1", "v1"): SINGLE_TABLE.replace("EventID", "Category"),
            ("sl2", "v1"): SINGLE_TABLE,
        },
    )
    lit_plan.build()
    assert bad_g.destination == "review_blocker"
    assert lit_m.destination == "pending_metrics"


def test_wave_g_round12_regressions():
    """Cover every Codex Round 12 blocking and non-blocking invariant."""
    import json
    from contextlib import nullcontext

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from semantica_agent.db.base import Base
    from semantica_agent.modules.distillation.sql_variant_admission import (
        PinnedZoneBCatalog,
        stable_variant_metric_ref,
    )
    from semantica_agent.modules.distillation.synthesis_draft import _document_texts
    from semantica_agent.modules.distillation.topic_evidence import SourceSpan

    catalog = pinned()

    # 1. Published `全部` executable metric blocks narrower `线上` pending formula (and same-batch)
    all_pub = claim(text="SUM(Amount)", target="合计", doc="r12_1a")
    all_plan = NativePlan(
        {}, [all_pub], True, zone_b_catalog=catalog, document_texts={("r12_1a", "v1"): SINGLE_TABLE}
    )
    all_plan.build()
    assert all_pub.destination == "metric"

    sub_pending = claim(text="SUM(Amount)", target="合计", doc="r12_1b")
    sub_pending.statement = sub_pending.statement.model_copy(
        update=dict(applicable_scope="线上", exceptions=["测试单除外"])
    )
    sub_plan = NativePlan(
        all_plan.docs,
        [sub_pending],
        True,
        zone_b_catalog=catalog,
        document_texts={("r12_1b", "v1"): SINGLE_TABLE},
    )
    sub_plan.build()
    assert sub_pending.destination == "review_blocker"
    assert not sub_plan.unbound_variant_refs

    # Same-batch twin: `全部` executable + `线上` pending cannot coexist
    b_all = claim(text="SUM(Amount)", target="合计", doc="r12_1c")
    b_sub = claim(text="SUM(Amount)", target="合计", doc="r12_1d")
    b_sub.statement = b_sub.statement.model_copy(
        update=dict(applicable_scope="线上", exceptions=["测试单除外"])
    )
    b_plan = NativePlan(
        {},
        [b_all, b_sub],
        True,
        zone_b_catalog=catalog,
        document_texts={("r12_1c", "v1"): SINGLE_TABLE, ("r12_1d", "v1"): SINGLE_TABLE},
    )
    b_plan.build()
    assert not b_plan.sql_variant_refs
    assert b_sub.destination == "review_blocker"

    # 2. New `全部` formula + separate `线上` exception degrade to pending (never metric+rule)
    f_all = claim(text="SUM(Amount)", target="合计", doc="r12_2a")
    e_sub = claim(kind="exception", text="测试单除外", target="合计", doc="r12_2b")
    e_sub.statement = e_sub.statement.model_copy(
        update=dict(applicable_scope="线上", exceptions=["测试单除外"])
    )
    p2 = NativePlan(
        {},
        [f_all, e_sub],
        True,
        zone_b_catalog=catalog,
        document_texts={("r12_2a", "v1"): SINGLE_TABLE},
    )
    p2.build()
    assert not p2.sql_variant_refs
    assert f_all.destination == "pending_metrics"
    assert e_sub.destination != "rule"

    # 3. Mixed ASCII+CJK `GmV金额` (display_label=成交额) blocks `GMV金额` exception & COUNT(Amount)
    gmv_zh = claim(text="SUM(Amount)", target="GmV金额", doc="r12_3a")
    gmv_zh.statement = gmv_zh.statement.model_copy(update=dict(display_label="成交额"))
    gmv_plan = NativePlan(
        {}, [gmv_zh], True, zone_b_catalog=catalog, document_texts={("r12_3a", "v1"): SINGLE_TABLE}
    )
    gmv_plan.build()
    assert gmv_zh.destination == "metric"

    gmv_exc = claim(kind="exception", text="测试单除外", target="GMV金额", doc="r12_3b")
    gmv_exc.statement = gmv_exc.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    gmv_exc_plan = NativePlan(gmv_plan.docs, [gmv_exc], True, zone_b_catalog=catalog)
    gmv_exc_plan.build()
    assert gmv_exc.destination == "review_blocker"

    gmv_cnt = claim(text="COUNT(Amount)", target="GMV金额", doc="r12_3c")
    gmv_cnt_plan = NativePlan(
        gmv_plan.docs,
        [gmv_cnt],
        True,
        zone_b_catalog=catalog,
        document_texts={("r12_3c", "v1"): SINGLE_TABLE},
    )
    gmv_cnt_plan.build()
    assert gmv_cnt.destination in ("conflict", "review_blocker")
    assert not gmv_cnt_plan.sql_variant_refs

    # Long `Order Gross Value` (label=成交额) never conflates `order_gross_value`
    ogv = claim(text="SUM(Amount)", target="Order Gross Value", doc="r12_3d")
    ogv.statement = ogv.statement.model_copy(update=dict(display_label="成交额"))
    ogv_plan = NativePlan(
        {}, [ogv], True, zone_b_catalog=catalog, document_texts={("r12_3d", "v1"): SINGLE_TABLE}
    )
    ogv_plan.build()
    ogv_under = claim(text="SUM(Amount)", target="order_gross_value", doc="r12_3e")
    ogv_under_plan = NativePlan(
        ogv_plan.docs,
        [ogv_under],
        True,
        zone_b_catalog=catalog,
        document_texts={("r12_3e", "v1"): SINGLE_TABLE},
    )
    ogv_under_plan.build()
    assert ogv_under.destination == "metric" and not ogv_under_plan.review_blockers

    ogv_upper = claim(kind="exception", text="测试单除外", target="ORDER GROSS VALUE", doc="r12_3f")
    ogv_upper.statement = ogv_upper.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    ogv_upper_plan = NativePlan(ogv_plan.docs, [ogv_upper], True, zone_b_catalog=catalog)
    ogv_upper_plan.build()
    assert ogv_upper.destination == "review_blocker"

    # 4. Pending `Category = 'A' AND Amount > 0` blocks `(Category = 'A') AND Amount > 0` replay
    doc_raw = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Category = 'A' AND Amount > 0 | 固定条件 |\n"
    )
    doc_paren = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| (Category = 'A') AND Amount > 0 | 固定条件 |\n"
    )
    p4_a = claim(text="SUM(Amount)", target="合计", doc="r12_4a")
    p4_a.statement = p4_a.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    plan4_a = NativePlan(
        {}, [p4_a], True, zone_b_catalog=catalog, document_texts={("r12_4a", "v1"): doc_raw}
    )
    plan4_a.build()
    assert p4_a.destination == "pending_metrics"

    p4_b = claim(text="SUM(Amount)", target="合计", doc="r12_4b")
    plan4_b = NativePlan(
        plan4_a.docs,
        [p4_b],
        True,
        zone_b_catalog=catalog,
        document_texts={("r12_4b", "v1"): doc_paren},
    )
    plan4_b.build()
    assert p4_b.destination in ("conflict", "review_blocker")
    assert not plan4_b.sql_variant_refs

    # 5. Legacy `6a28300` missing-table pending with `(Category = 'A')` never coexists on replay
    doc_p5 = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n| (Category = 'A') | 固定条件 |\n"
    )
    empty_cat = PinnedZoneBCatalog(b_snapshot_ref="empty")
    p5_init = claim(text="SUM(Amount)", target="合计", doc="r12_5a")
    plan5_init = NativePlan(
        {}, [p5_init], True, zone_b_catalog=empty_cat, document_texts={("r12_5a", "v1"): doc_p5}
    )
    plan5_init.build()
    assert p5_init.destination == "pending_metrics"
    # Rewrite the pending ref to the exact `6a28300` pre-unnest digest
    legacy_6a_ref = stable_variant_metric_ref(
        p5_init.statement.business_domain, "合计", ["(category = 'A')"], canonicalize=False
    )
    assert legacy_6a_ref != p5_init.ref
    legacy_docs = {}
    for path, content in plan5_init.docs.items():
        raw_s = json.dumps(content, ensure_ascii=False).replace(p5_init.ref, legacy_6a_ref)
        legacy_docs[path] = json.loads(raw_s)

    p5_replay = claim(text="SUM(Amount)", target="合计", doc="r12_5b")
    plan5_replay = NativePlan(
        legacy_docs,
        [p5_replay],
        True,
        zone_b_catalog=catalog,
        document_texts={("r12_5b", "v1"): doc_p5},
    )
    plan5_replay.build()
    assert p5_replay.destination in ("conflict", "review_blocker")
    assert not plan5_replay.sql_variant_refs

    # 6. Promotions reject `限会员订单`, `忽略作废订单`, and SQLite `订单金额去掉赠品`
    base_orig = {
        "business_formula": "合计金额",
        "scope": "限会员订单",
        "pending_reason": "物理字段未核实",
        "unit": "元",
        "entity": "订单",
        "bindings": {"orders.amount": "field:orders.amount"},
        "depends_on_metrics": [],
        "metric_variants": [],
        "required_filters": [],
        "exceptions": [],
        "null_handling": "忽略空值",
        "time_window": {"status": "not_applicable", "reason": "未限定"},
        "effective_from": {"status": "not_applicable", "reason": "未限定"},
        "effective_to": {"status": "not_applicable", "reason": "未限定"},
        "rounding": {"status": "not_applicable", "reason": "未限定"},
        "precision": {"status": "not_applicable", "reason": "未限定"},
    }
    cand = dict(base_orig, expression={"sql": "SUM(orders.amount)"})
    assert equivalence_checks(base_orig, cand)["required_filters_equivalence"]["passed"] is False
    orig_ign = dict(base_orig, scope="忽略作废订单")
    assert (
        equivalence_checks(orig_ign, dict(orig_ign, expression={"sql": "SUM(orders.amount)"}))[
            "required_filters_equivalence"
        ]["passed"]
        is False
    )

    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(bind=eng)
    with SessionLocal() as db:
        assert (
            promotion_verified(
                db,
                "proj_r12",
                "metric:sales__m1",
                {"business_formula": "订单金额去掉赠品", "depends_on_metrics": []},
                {},
                None,
                None,
            )
            is False
        )

    # 7. Formula on line 1 + `- 金额须大于零` on line 7 binds explanation evidence to line 7
    doc_bullet = (
        "公式：SUM(Amount)\n"
        "## 数据源\n"
        f"- 表：`{TABLE}`\n"
        "## 粒度\n"
        "- `EventID`\n"
        "## WHERE 过滤条件\n"
        "- 金额须大于零\n"
    )
    assert doc_bullet.splitlines()[6] == "- 金额须大于零"
    lines_payload = [
        {"line_no": idx, "text": text} for idx, text in enumerate(doc_bullet.splitlines(), 1)
    ]

    class _FakeDb:
        no_autoflush = nullcontext()

        def execute(self, _stmt):
            return [("doc_b7", "v1", doc_bullet, json.dumps(lines_payload, ensure_ascii=False))]

    f7 = claim(text="SUM(Amount)", target="合计", doc="doc_b7", line=1)
    texts, doc_lines = _document_texts(_FakeDb(), "proj_r12", {"k": f7})
    assert 7 in doc_lines["doc_b7", "v1"]
    plan7 = NativePlan(
        {},
        [f7],
        True,
        zone_b_catalog=catalog,
        document_texts=texts,
        document_lines=doc_lines,
    )
    plan7.build()
    assert f7.destination == "pending_metrics"
    from semantica_agent.modules.semantics.topics import sha

    topic_doc = next(d for p, d in plan7.docs.items() if p.startswith("knowledge/"))
    cond_sec = next(
        s for s in topic_doc["sections"] if s["content_sha256"] == sha("适用条件为金额须大于零。")
    )
    cond_binding = next(
        b
        for b in plan7.bindings
        if b.knowledge_ref == topic_doc["ref"] and b.section_anchor == cond_sec["section_anchor"]
    )
    assert cond_binding.source_evidence_refs == [
        SourceSpan(doc_id="doc_b7", version_id="v1", start_line=7, end_line=7)
    ]


def test_wave_g_round13_structural_regressions():
    """Verify the four structural fixes closing all Codex Round 13 blockers."""
    import json

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from semantica_agent.db.base import Base
    from semantica_agent.modules.distillation.sql_variant_admission import (
        PinnedZoneBCatalog,
        stable_variant_metric_ref,
    )

    catalog = pinned()

    # 1. Blocked narrower-scope pending reports the real published `全部` ref
    all_pub = claim(text="SUM(Amount)", target="合计", doc="r13_1a")
    all_plan = NativePlan(
        {}, [all_pub], True, zone_b_catalog=catalog, document_texts={("r13_1a", "v1"): SINGLE_TABLE}
    )
    all_plan.build()
    assert all_pub.destination == "metric"

    sub_pending = claim(text="SUM(Amount)", target="合计", doc="r13_1b")
    sub_pending.statement = sub_pending.statement.model_copy(
        update=dict(applicable_scope="线上", exceptions=["测试单除外"])
    )
    sub_plan = NativePlan(
        all_plan.docs,
        [sub_pending],
        True,
        zone_b_catalog=catalog,
        document_texts={("r13_1b", "v1"): SINGLE_TABLE},
    )
    sub_plan.build()
    assert sub_pending.destination == "review_blocker"
    assert sub_plan.review_blockers[0]["target_ref"] == all_pub.ref
    assert sub_plan.review_blockers[0]["target_ref"] in all_plan.assets

    # 2. Published pending GMV (label=成交额, 全部) blocks executable gmv / 成交额 under 线上
    gmv_p = claim(text="SUM(Amount)", target="GMV", doc="r13_2a")
    gmv_p.statement = gmv_p.statement.model_copy(
        update=dict(display_label="成交额", exceptions=["测试单除外"])
    )
    gmv_p_plan = NativePlan(
        {}, [gmv_p], True, zone_b_catalog=catalog, document_texts={("r13_2a", "v1"): SINGLE_TABLE}
    )
    gmv_p_plan.build()
    assert gmv_p.destination == "pending_metrics"
    for alias in ("gmv", "成交额"):
        exec_sub = claim(text="SUM(Amount)", target=alias, doc="r13_2b")
        exec_sub.statement = exec_sub.statement.model_copy(update=dict(applicable_scope="线上"))
        p_check = NativePlan(
            gmv_p_plan.docs,
            [exec_sub],
            True,
            zone_b_catalog=catalog,
            document_texts={("r13_2b", "v1"): SINGLE_TABLE},
        )
        p_check.build()
        assert exec_sub.destination == "review_blocker"
        assert not p_check.sql_variant_refs
        assert p_check.review_blockers[0]["target_ref"] == gmv_p.ref

    # 3. Separator-free camelCase `OrderGrossValue` (label=成交额) blocks `ORDERGROSSVALUE`
    ogv = claim(text="SUM(Amount)", target="OrderGrossValue", doc="r13_3a")
    ogv.statement = ogv.statement.model_copy(update=dict(display_label="成交额"))
    ogv_plan = NativePlan(
        {}, [ogv], True, zone_b_catalog=catalog, document_texts={("r13_3a", "v1"): SINGLE_TABLE}
    )
    ogv_plan.build()
    ogv_exc = claim(kind="exception", text="测试单除外", target="ORDERGROSSVALUE", doc="r13_3b")
    ogv_exc.statement = ogv_exc.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    ogv_exc_plan = NativePlan(ogv_plan.docs, [ogv_exc], True, zone_b_catalog=catalog)
    ogv_exc_plan.build()
    assert ogv_exc.destination == "review_blocker"

    ogv_cnt = claim(text="COUNT(Amount)", target="ORDERGROSSVALUE", doc="r13_3c")
    ogv_cnt_plan = NativePlan(
        ogv_plan.docs,
        [ogv_cnt],
        True,
        zone_b_catalog=catalog,
        document_texts={("r13_3c", "v1"): SINGLE_TABLE},
    )
    ogv_cnt_plan.build()
    assert ogv_cnt.destination in ("conflict", "review_blocker")
    assert not ogv_cnt_plan.sql_variant_refs

    # 4. Legacy 6a28300 pending `(Category = 'A') AND Amount > 0` never coexists without parens
    doc_paren_and = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| (Category = 'A') AND Amount > 0 | 固定条件 |\n"
    )
    doc_plain_and = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Category = 'A' AND Amount > 0 | 固定条件 |\n"
    )
    empty_cat = PinnedZoneBCatalog(b_snapshot_ref="empty")
    p4_init = claim(text="SUM(Amount)", target="合计", doc="r13_4a")
    plan4_init = NativePlan(
        {},
        [p4_init],
        True,
        zone_b_catalog=empty_cat,
        document_texts={("r13_4a", "v1"): doc_paren_and},
    )
    plan4_init.build()
    legacy_ref = stable_variant_metric_ref(
        p4_init.statement.business_domain,
        "合计",
        ["(category = 'A') AND amount > 0"],
        canonicalize=False,
    )
    legacy_docs = {
        path: json.loads(json.dumps(val, ensure_ascii=False).replace(p4_init.ref, legacy_ref))
        for path, val in plan4_init.docs.items()
    }
    p4_replay = claim(text="SUM(Amount)", target="合计", doc="r13_4b")
    plan4_replay = NativePlan(
        legacy_docs,
        [p4_replay],
        True,
        zone_b_catalog=catalog,
        document_texts={("r13_4b", "v1"): doc_plain_and},
    )
    plan4_replay.build()
    assert p4_replay.destination in ("conflict", "review_blocker")
    assert not plan4_replay.sql_variant_refs

    # 5. Reversed AND operands or split filter rows produce identical canonical ref & block replay
    doc_rev = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Amount > 0 AND Category = 'A' | 固定条件 |\n"
    )
    doc_split = (
        SINGLE_TABLE
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Category = 'A' | 固定条件 |\n| Amount > 0 | 固定条件 |\n"
    )
    ref_a = stable_variant_metric_ref("统计", "合计", ["category = 'A' AND amount > 0"])
    ref_b = stable_variant_metric_ref("统计", "合计", ["amount > 0 AND category = 'A'"])
    ref_c = stable_variant_metric_ref("统计", "合计", ["category = 'A'", "amount > 0"])
    assert ref_a == ref_b == ref_c

    # Reversed / split executable filters reuse instead of conflicting
    ex_orig = claim(text="SUM(Amount)", target="合计", doc="r13_5e1")
    ex_plan = NativePlan(
        {},
        [ex_orig],
        True,
        zone_b_catalog=catalog,
        document_texts={("r13_5e1", "v1"): doc_plain_and},
    )
    ex_plan.build()
    assert ex_orig.destination == "metric"
    for alt_doc in (doc_rev, doc_split):
        ex_alt = claim(text="SUM(Amount)", target="合计", doc="r13_5e2")
        ex_alt_plan = NativePlan(
            ex_plan.docs,
            [ex_alt],
            True,
            zone_b_catalog=catalog,
            document_texts={("r13_5e2", "v1"): alt_doc},
        )
        ex_alt_plan.build()
        assert ex_alt.destination == "reuse" and ex_alt.ref == ex_orig.ref

    p5_exc = claim(text="SUM(Amount)", target="合计", doc="r13_5a")
    p5_exc.statement = p5_exc.statement.model_copy(update=dict(exceptions=["测试单除外"]))
    plan5_a = NativePlan(
        {}, [p5_exc], True, zone_b_catalog=catalog, document_texts={("r13_5a", "v1"): doc_plain_and}
    )
    plan5_a.build()
    assert p5_exc.destination == "pending_metrics"
    for alt_doc in (doc_rev, doc_split):
        p5_alt = claim(text="SUM(Amount)", target="合计", doc="r13_5b")
        plan5_alt = NativePlan(
            plan5_a.docs,
            [p5_alt],
            True,
            zone_b_catalog=catalog,
            document_texts={("r13_5b", "v1"): alt_doc},
        )
        plan5_alt.build()
        assert p5_alt.destination in ("conflict", "review_blocker")
        assert not plan5_alt.sql_variant_refs

    # 6. Mandatory calendar-month note `必须执行，限自然月核算` degrades to pending_metrics
    doc_month = (
        SINGLE_TABLE
        + FIELD_LABELS
        + "## WHERE 过滤条件\n| 条件 | 说明 |\n|---|---|\n"
        + "| Category = 'A' | 必须执行，限自然月核算 |\n"
    )
    p6_item = claim(text="SUM(Amount)", target="合计", doc="r13_6a")
    plan6 = NativePlan(
        {}, [p6_item], True, zone_b_catalog=catalog, document_texts={("r13_6a", "v1"): doc_month}
    )
    plan6.build()
    assert p6_item.destination == "pending_metrics"
    assert not plan6.sql_variant_refs

    # 7. Promotions reject `scope="金额保留两位"` / `"跳过内部订单"` and SQLite embedded clauses
    base_orig = {
        "business_formula": "合计金额",
        "scope": "金额保留两位",
        "pending_reason": "物理字段未核实",
        "unit": "元",
        "entity": "订单",
        "bindings": {"orders.amount": "field:orders.amount"},
        "depends_on_metrics": [],
        "metric_variants": [],
        "required_filters": [],
        "exceptions": [],
        "null_handling": "忽略空值",
        "time_window": {"status": "not_applicable", "reason": "未限定"},
        "effective_from": {"status": "not_applicable", "reason": "未限定"},
        "effective_to": {"status": "not_applicable", "reason": "未限定"},
        "rounding": {"status": "not_applicable", "reason": "未限定"},
        "precision": {"status": "not_applicable", "reason": "未限定"},
    }
    assert (
        equivalence_checks(base_orig, dict(base_orig, expression={"sql": "SUM(orders.amount)"}))[
            "null_and_rounding_semantics"
        ]["passed"]
        is False
    )
    orig_skip = dict(base_orig, scope="跳过内部订单")
    assert (
        equivalence_checks(orig_skip, dict(orig_skip, expression={"sql": "SUM(orders.amount)"}))[
            "required_filters_equivalence"
        ]["passed"]
        is False
    )
    eng = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(eng)
    SessionLocal = sessionmaker(bind=eng)
    with SessionLocal() as db:
        for embedded in ("订单金额保留两位", "订单金额跳过内部订单"):
            assert (
                promotion_verified(
                    db,
                    "proj_r13",
                    "metric:sales__m1",
                    {"business_formula": embedded, "depends_on_metrics": []},
                    {},
                    None,
                    None,
                )
                is False
            )
