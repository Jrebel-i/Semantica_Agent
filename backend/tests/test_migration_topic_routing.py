"""Migration topics own only their process evidence; structured facts stay in Ossie."""

from types import SimpleNamespace

from semantica_agent.modules.distillation.evidence_identity import Narrative, Rule
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
from semantica_agent.modules.semantics.native import validate_tree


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
    from semantica_agent.modules.semantics.native import parse_topic

    path = "knowledge/manual/payment.md"
    existing = parse_topic(path, "# 支付流程\n\n首步提交申请。\n")
    one = statement("支付流程", "首步提交申请。", 1, process=True)
    two = statement("支付流程", "首步提交申请。", 2, process=True, scope="退款")
    plan = NativePlan({path: existing}, [one, two], True)
    plan.build()
    assert plan.docs[path] == existing
    assert len({one.ref, two.ref, existing["ref"]}) == 3
    assert len(plan.bindings) == 2
