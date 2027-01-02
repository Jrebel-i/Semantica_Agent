"""Synthetic checks for row ownership, qualifications and mandatory actions."""

from dataclasses import replace

import pytest
from test_wave22b_grounding_binding import check, item

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.grounding import structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence


@pytest.mark.parametrize("channel", ["same", "companion"])
@pytest.mark.parametrize("literal", ["说明甲(不固定)", "不固定"])
def test_annotation_conflicting_polarity(channel, literal):
    source = "| col_c = 'X' | 说明甲(不固定) |"
    claim = Claim("filter", source, ("col_c = 'X'", "说明甲(不固定)"))
    fact = item(source, "FACT", literal)
    opposite = item(source, "FACT", literal, polarity="EXCLUDED")
    assert check(source, claim, fact, **{channel: (opposite,)}) == ["EXCEPTION_OMISSION"]
    other = item(source, "FACT", "说明乙", polarity="EXCLUDED")
    assert not check(source, claim, fact, **{channel: (other,)})


@pytest.mark.parametrize("content", ["不固定", "值仅示例", "≥90%"])
@pytest.mark.parametrize("inner_literal", [False, True])
@pytest.mark.parametrize("inner_condition", [False, True])
def test_annotation_proves_both_cells(content, inner_literal, inner_condition):
    predicate = "col_c = 'X'"
    note = f"说明甲({content})"
    source = f"| {predicate} | {note} |"
    literal = content if inner_literal else note
    qualifier = content if inner_condition else note
    fact = item(source, "FACT", literal)
    claim = Claim("filter", source, (predicate, qualifier))
    assert not check(source, claim, fact)
    for other in ("col_c <> 'X'", predicate + " AND col_a = 2"):
        altered = source.replace(predicate, other)
        for bad in (
            replace(claim, assertion=altered),
            replace(claim, conditions=(other, qualifier)),
            Claim("filter", altered, (other, qualifier)),
        ):
            assert check(source, bad, fact) == ["FORMULA_OR_UNIT_DRIFT"]
    for bad in (
        replace(claim, assertion=source.replace("说明甲", "说明乙")),
        replace(claim, conditions=(predicate, "限定乙")),
        replace(claim, formula=predicate), replace(claim, filters=(predicate,)),
        replace(claim, exceptions=(note,)), replace(claim, interval=("1", None)),
        replace(claim, unit="单位乙"), replace(claim, scope="仅限对象乙"),
    ):
        assert check(source, bad, fact), bad


def test_grounding_checks_enclosing_predicate_for_inner_literal():
    source = "| col_c = 'X' | 说明甲(不固定) |"
    for operator in ("=", "<>"):
        predicate = f"col_c {operator} 'X'"
        claim = Claim("filter", source.replace("=", operator), (predicate, "不固定"))
        for candidate, claims in ((claim.assertion, None), (claim.text, [claim])):
            defects = structured_defects("不固定", candidate, raw_source=source, claims=claims)
            expected = [] if operator == "=" else ["FORMULA_OR_UNIT_DRIFT"]
            assert [d.code for d in defects] == expected


@pytest.mark.parametrize("header", ["", "| 标题甲 | 标题乙 |\n| --- | --- |\n"])
def test_framed_choice_scope_must_repeat_complete_alternatives(header):
    row = "| 项甲、项乙、项丙 | 使用对象甲 |"
    source = header + row
    condition = "标题甲为项甲、项乙或项丙时"
    claim = Claim("definition", row, (condition,))
    obligation = item(source, "CONDITION", "使用对象甲")
    for scope in ("", "全局", "全部", "不适用", "标题甲", condition, "标题甲是项甲或项乙或项丙时"):
        assert not check(source, replace(claim, scope=scope), obligation)
    for scope in ("标题甲为项甲时", "标题甲为项甲且项乙时", "标题甲为项丁时", "标题乙"):
        assert check(source, replace(claim, scope=scope), obligation)


@pytest.mark.parametrize("labels", [("标识", "，角色"), ("场景 ID ", ",组合角色")])
def test_component_owner_and_sibling_must_agree(labels):
    link = "[主题乙](../主题乙.md)"
    source = f"| {link} | ID-001 | 说明乙 |"
    evidence = ResolvedEvidence("s", "", 1, 1, None, None, source)
    claim = Claim("reference", "主题甲的组件依赖引用独立知识主题 主题乙。", target="主题甲")
    definition = f"主题甲依赖组件 主题乙；其{labels[0]}为 ID-001{labels[1]}为 说明乙。"
    peer = Claim("definition", definition, target="主题甲", scope="主题甲")

    def defects(owner, reference, sibling):
        return validate_semantic_binding(
            item(source, "REFERENCE", link, owner), [reference], evidence, related_claims=[sibling]
        )

    for owner in (None, "主题甲"):
        assert not defects(owner, claim, peer)
        for old, new in (("主题甲", "主题丙"), ("001", "002"), ("说明乙", "说明丙")):
            assert defects(owner, claim, replace(peer, assertion=definition.replace(old, new)))
    blank = replace(claim, target="")
    sibling = replace(peer, target="", scope="")
    assert not defects("主题甲", blank, sibling)
    assert defects("主题丙", blank, sibling)
    assert defects("主题丙", claim, peer)
    assert defects(None, blank, sibling)
    assert defects(None, blank, peer)
    assert defects(None, claim, sibling)
    assert defects("主题甲", claim, replace(peer, target="主题丙"))


@pytest.mark.parametrize("subject", ["主题甲", "主题乙"])
@pytest.mark.parametrize("ending", ["", "。"])
def test_reference_keeps_subject_and_one_optional_stop(subject, ending):
    link = "[主题乙](../主题乙.md)"
    source = f"| {subject} | 使用{link}中的规则{ending} |"
    text = f"{subject}，使用主题乙中的规则"
    obligation = item(source, "REFERENCE", link, "主题甲")
    claim = Claim("reference", text, scope="主题甲", target="主题甲")
    for assertion in (text, text + "。", source):
        assert not check(source, replace(claim, assertion=assertion), obligation)
    for assertion in (text + "。。", "使用主题乙中的规则。"):
        assert check(source, replace(claim, assertion=assertion), obligation)
    assert check(source, replace(claim, scope="仅限本地", target="仅限本地"), obligation)


def split_actions(first, second, scope="使用规则"):
    trigger = "任一项不可用时"
    result = f"必须{first}并{second}"
    source = f"{trigger}，{result}。"
    actions = tuple(f"{trigger}，必须{action}" for action in (first, second))
    claim = Claim("exception", source, (trigger,), actions, scope=scope)
    return source, claim, item(source, "EXCEPTION", result, polarity="EXCLUDED")


@pytest.mark.parametrize(
    "scope", ["全局", "全部", "不限", "对象甲符合条件乙", "限区域甲", "对象位于区域甲"]
)
def test_split_actions_require_local_scope(scope):
    source, claim, excluded = split_actions("列出项甲", "记录原因", scope)
    assert check(source, claim, excluded) == ["EXCEPTION_OMISSION"]
    assert check(source, claim, item(source, "CONDITION", claim.conditions[0]))


@pytest.mark.parametrize("first,second", [
    ("记录", "发请求"), ("合", "记录"), ("执行合", "记录"), ("执行归", "记录"),
    ("执行吞", "记录"), ("执行兼", "记录"), ("统一", "记录"),
    ("记录", "行操作"), ("执行", "入操作"), ("记录", "对象乙"), ("列", "记录原因"),
    ("记录", "列出项甲"), ("记录", "非对象甲"), ("记录", "不使用"), ("记录", "未完成"),
    ("记录", "且使用"), ("记录", "存操作"), ("记录", "购操作"),
])
def test_lexical_compounds_are_not_two_actions(first, second):
    source, claim, excluded = split_actions(first, second)
    assert check(source, claim, excluded) == ["EXCEPTION_OMISSION"]


@pytest.mark.parametrize("joiner", ["并", "并且", "且"])
def test_negative_object_does_not_hide_missing_action(joiner):
    source, claim, excluded = split_actions("列出不可用项", "记录原因")
    source = source.replace("并", joiner)
    result = excluded.value_or_operator.replace("并", joiner)
    excluded = item(source, "EXCEPTION", result, polarity="EXCLUDED")
    claim = replace(claim, assertion=source)
    complete = claim if joiner == "并" else replace(claim, exceptions=(result,))
    assert not check(source, complete, excluded)
    partial = replace(claim, exceptions=claim.exceptions[:1])
    assert check(source, partial, excluded) == ["EXCEPTION_OMISSION"]


def test_prerequisite_scope_must_match_owner_or_timing():
    owner = "对象甲的各组件在相加前"
    steps = (owner + "必须先完成统一单位", "再参与组合计算")
    source = "，".join(steps) + "。"
    claim = Claim("definition", source, steps, unit="统一单位", target="对象甲")
    obligation = item(source, "UNIT", claim.unit, owner)
    for scope in ("全部", owner, "对象甲", "在相加前", "相加前", "各组件在相加前"):
        assert not check(source, replace(claim, scope=scope), obligation)
    for scope in ("在相减前", "在相加后", "对象乙"):
        assert check(source, replace(claim, scope=scope), obligation)


def test_is_not_null_and_parenthesized_filter_annotations_reject_mutation():
    for pred, mutated in (
        ("col_c IS NOT NULL", "col_c IS NULL"),
        ("(col_c = 'X')", "(col_c <> 'X')"),
    ):
        source = f"| {pred} | 筛选甲(不固定) |"
        good = Claim("filter", source, (pred, "不固定"))
        bad = Claim("filter", f"| {mutated} | 筛选甲(不固定) |", (mutated, "不固定"))
        obligation = item(source, "FACT", "不固定")
        assert not check(source, good, obligation)
        assert check(source, bad, obligation)


def test_header_table_rejects_conflicting_scope_on_all_condition_shapes():
    source = "| 标题甲 | 说明 |\n| --- | --- |\n| 项甲、项乙、项丙 | 执行动作甲 |"
    obligation = item(source, "CONDITION", "执行动作甲")
    for conditions in (("项甲、项乙、项丙",), ("项甲", "项乙", "项丙")):
        bad = Claim(
            "definition", "| 项甲、项乙、项丙 | 执行动作甲 |", conditions, scope="标题甲为项丁时"
        )
        assert check(source, bad, obligation)


def test_component_reference_rejects_negated_identifier_and_preserves_doc_frame():
    comp_src = "| [主题乙](../主题乙.md) | ID-001 | 角色甲 |"
    ref = Claim("reference", "主题甲的组件依赖引用独立知识主题 主题乙。", target="主题甲")
    neg_peer = Claim(
        "definition", "主题甲依赖组件 主题乙；其标识不为 ID-001，角色为 角色甲。", target="主题甲"
    )
    evidence = ResolvedEvidence("s", "", 1, 1, None, None, comp_src)
    assert validate_semantic_binding(
        item(comp_src, "REFERENCE", "[主题乙](../主题乙.md)", "主题甲"),
        [ref],
        evidence,
        related_claims=[neg_peer],
    )
    doc_src = "| 请求甲 | [主题乙](../主题乙.md)。 |"
    doc_claim = Claim("reference", "请求甲使用主题乙文档。")
    assert not check(doc_src, doc_claim, item(doc_src, "REFERENCE", "[主题乙](../主题乙.md)"))
