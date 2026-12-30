"""Migration topics own only their process evidence; structured facts stay in Ossie."""

from types import SimpleNamespace

import pytest

from semantica_agent.modules.distillation.evidence_identity import Narrative, Rule
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan, PlanBlocker
from semantica_agent.modules.semantics.native import parse_topic, validate_tree


def statement(target, text, line, *, process=False, doc="policy", scope="订单"):
    data = dict(target=target, business_domain="机票", applicable_scope=scope, assertion=text)
    if process:
        rule = Narrative(statement_type="process", **data)
    else:
        rule = Rule(
            statement_type="definition",
            **data,
            object="订单",
            effective_from=None,
            effective_to=None,
            formula=None,
            unit="不适用",
            precision="不适用",
            grain="不适用",
            conditions=[],
            exceptions=[],
        )
    anchor = dict(doc_id=doc, version_id="v", start_line=line, end_line=line)
    return Claim(rule, [SimpleNamespace(anchor=anchor)])


@pytest.mark.parametrize(
    "case",
    ["explicit", "coincidence", "negation", "other", "scope", "release", "ambiguous", "fabricated"],
)
def test_cross_document_reference_requires_explicit_anchor_and_exact_target(case):
    payment = statement("支付", "支付指订单资金入账。", 1, doc="terms")
    payment.sources[0].anchor.update(version_id="terms-v", release_id="r")
    text = {
        "negation": "不引用《支付》，直接核对结果。",
        "coincidence": "完成支付后核对结果。",
        "other": "参见支付时间，完成支付后核对结果。",
    }.get(case, "参见《支付》，完成后核对结果。")
    flow = statement("支付流程", text, 1, process=True, scope="退款" if case == "scope" else "订单")
    flow.sources[0].anchor["release_id"] = "old" if case == "release" else "r"
    claims = [flow, payment]
    if case == "ambiguous":
        claims.append(statement("支付", "退款后重新支付。", 1, doc="other", scope="退款"))
        claims[-1].sources[0].anchor["release_id"] = "r"
    plan = NativePlan(
        {},
        claims,
        True,
        document_texts={
            ("terms", "terms-v"): payment.statement.assertion,
            ("policy", "v"): "完成后核对结果。" if case == "fabricated" else text,
            ("other", "v"): "退款后重新支付。",
        },
    )
    plan.build()
    if case == "explicit":
        assert len(flow.topic_owners) == 1 and "跨文档显式引用" in flow.reason
        assert not list(validate_tree(plan.docs, "warehouse"))
    else:
        assert not flow.topic_owners


@pytest.mark.parametrize(
    "text",
    [
        "不得引用《支付》",
        "禁止参考支付",
        "不再参见支付",
        "Do not refer to 支付",
        "严禁在此流程中，参考支付。",
    ],
)
def test_negative_cross_reference_cannot_link_topic(text):
    payment = statement("支付", "支付指订单资金入账。", 1, doc="terms")
    flow = statement("支付流程", text, 1, process=True)
    plan = NativePlan(
        {},
        [payment, flow],
        True,
        document_texts={
            ("terms", "v"): payment.statement.assertion,
            ("policy", "v"): text,
        },
    )
    plan.build()
    assert not flow.topic_owners


def test_each_process_source_needs_its_own_cross_document_reference():
    payment = statement("支付", "支付指订单资金入账。", 1, doc="terms")
    linked = statement("支付流程", "参见《支付》，核对结果。", 1, process=True)
    standalone = statement("支付流程", "提交申请。", 1, doc="another", process=True)
    claims = [standalone, payment, linked]
    plan = NativePlan(
        {},
        claims,
        True,
        document_texts={
            (c.sources[0].anchor["doc_id"], "v"): c.statement.assertion for c in claims
        },
    )
    plan.build()
    assert linked.topic_owners and standalone.topic_owners == []
    assert standalone.ref != linked.ref
    topics = {d["ref"]: d["markdown"] for p, d in plan.docs.items() if p.endswith(".md")}
    assert topics[standalone.ref] == "# 支付流程\n\n提交申请。\n"
    assert topics[linked.ref] == "# 支付流程\n\n参见《支付》，核对结果。\n"
    ontology = next(d for p, d in plan.docs.items() if p.startswith("ontology/"))
    (concept,) = ontology["ontology"]
    assert concept["annotations"]["semantica"]["knowledge_refs"] == [
        dict(ref=linked.ref, purpose="background")
    ]
    assert not list(validate_tree(plan.docs, "warehouse"))


def test_multi_source_process_cannot_borrow_a_local_or_explicit_link():
    payment = statement("支付", "支付指订单资金入账。", 1, doc="terms")
    flow = statement("支付流程", "核对结果。", 2, doc="terms", process=True)
    for doc in ("linked", "plain"):
        flow.sources.extend(statement("支付流程", "核对结果。", 1, doc=doc, process=True).sources)
    plan = NativePlan(
        {},
        [payment, flow],
        True,
        document_texts={
            ("terms", "v"): "支付指订单资金入账。\n核对结果。",
            ("linked", "v"): "参见《支付》，核对结果。",
            ("plain", "v"): "核对结果。",
        },
    )
    plan.build()
    assert flow.topic_owners == []


def test_same_name_scopes_do_not_mix_and_steps_follow_original_order():
    def build(reverse):
        claims = []
        for scope in ("机票订单", "退改订单"):
            claims.append(statement("订单终端", f"{scope}下单使用的设备。", 1, scope=scope))
            for line in (3, 2):
                claims.append(
                    statement(
                        "订单终端流程", f"{scope}办理第{line}步。", line, scope=scope, process=True
                    )
                )
        plan = NativePlan({}, claims[::-1] if reverse else claims, True)
        plan.build()
        topics = {d["ref"]: d["markdown"] for p, d in plan.docs.items() if p.endswith(".md")}
        assert len(topics) == 2
        rules = {
            r["ref"]: r["concept_refs"]
            for p, doc in plan.docs.items()
            if p.startswith("ontology/")
            for r in doc["annotations"]["semantica"]["rules"]
        }
        for definition, flow in zip(claims[::3], claims[1::3], strict=True):
            assert flow.topic_owners == rules[definition.ref]
            scope = flow.statement.applicable_scope
            assert (
                topics[flow.ref] == f"# 订单终端流程\n\n{scope}办理第2步。\n\n{scope}办理第3步。\n"
            )
            assert len(flow.topic_owners) == 1 and "同文档" in flow.reason
        return topics, plan.bindings

    assert build(True) == build(False)


def test_seven_anchors_one_paragraph_and_manual_edits_are_protected():
    def claims():
        return [
            statement("支付流程", "先核对订单。", line, process=True) for line in range(7, 0, -1)
        ]

    plan = NativePlan({}, claims(), True)
    plan.build()
    (binding,) = plan.bindings
    assert [s.start_line for s in binding.source_evidence_refs] == list(range(1, 8))
    path = next(p for p in plan.docs if p.endswith(".md"))
    assert plan.docs[path]["markdown"].count("先核对订单。") == 1
    assert NativePlan(plan.docs, claims(), True).build() == []
    edited = parse_topic(path, "# 支付流程\n\n人工核对金额。\n")
    plan.docs[path] = edited
    with pytest.raises(PlanBlocker, match="重新绑定"):
        NativePlan(plan.docs, claims(), True).build()
    assert plan.docs[path] == edited


def test_only_process_content_in_source_order_and_links_stay_on_matching_concepts():
    payment = statement("支付", "支付指订单资金入账。", 1)
    shipping = statement("出票", "出票指订单出票完成。", 10)
    step1 = statement("支付流程", "首步提交申请。", 3, process=True)
    step2 = statement("支付流程", "下一步核对结果。", 4, process=True)
    issuer = statement("出票流程", "完成后向用户发出行程单。", 11, process=True)
    other = statement("支付流程", "通过原渠道退回。", 8, process=True, scope="退款")
    peer = statement("改签", "改签指订单行程变更。", 2, doc="change")
    plan = NativePlan({}, [issuer, step2, peer, payment, step1, shipping, other], True)
    plan.build()
    topics = {d["ref"]: d["markdown"] for p, d in plan.docs.items() if p.endswith(".md")}
    assert len(topics) == 3
    assert topics[step1.ref] == "# 支付流程\n\n首步提交申请。\n\n下一步核对结果。\n"
    assert topics[issuer.ref] == "# 出票流程\n\n完成后向用户发出行程单。\n"
    assert step2.paragraph == step1.ref + "#p2"
    assert not any(c.paragraph for c in (payment, shipping, peer))
    assert len(plan.bindings) == 4
    assert {s.start_line for b in plan.bindings for s in b.source_evidence_refs} == {3, 4, 8, 11}
    ontology = next(d for p, d in plan.docs.items() if p.startswith("ontology/"))
    links = {
        c["annotations"]["semantica"]["display_name"]: c["annotations"]["semantica"].get(
            "knowledge_refs", []
        )
        for c in ontology["ontology"]
    }
    assert links["支付"] == [dict(ref=step1.ref, purpose="background")]
    assert links["出票"] == [dict(ref=issuer.ref, purpose="background")]
    assert not links["改签"]
    assert not list(validate_tree(plan.docs, "warehouse"))
    assert (
        NativePlan(plan.docs, [payment, shipping, step1, step2, issuer, peer, other], True).build()
        == []
    )


def test_same_words_do_not_implicitly_reuse_an_unscoped_manual_topic():
    path = "knowledge/manual/payment.md"
    existing = parse_topic(path, "# 支付流程\n\n首步提交申请。\n")
    one = statement("支付流程", "首步提交申请。", 1, process=True)
    two = statement("支付流程", "首步提交申请。", 2, process=True, scope="退款")
    plan = NativePlan({path: existing}, [one, two], True)
    plan.build()
    assert plan.docs[path] == existing
    assert len({one.ref, two.ref, existing["ref"]}) == 3
    assert len(plan.bindings) == 2
