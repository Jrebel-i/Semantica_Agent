"""Synthetic Wave 25-B checks at the semantic binding boundary."""

from dataclasses import replace

import pytest
from test_wave22b_grounding_binding import check, item, rule

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def bind(source, obligation, *claims, related=()):
    evidence = ResolvedEvidence("s", "", 1, 1, None, None, source)
    return validate_semantic_binding(obligation, claims, evidence, related_claims=related)


@pytest.mark.parametrize("predicate,note", [
    ("col_t <= f('X', '%Y-%m-%d')", "说明甲(值仅示例)"),
    ("col_c = 'X'", "筛选甲(不固定)"),
    ("col_c = 'X'", "说明甲(≥90%)"),
])
@pytest.mark.parametrize("outer", [True, False])
def test_filter_fact_requires_both_identical_cells(predicate, note, outer):
    source = f"| {predicate} | {note} |"
    assertion = source if outer else source.strip("| ")
    claim = rule("filter", assertion, (predicate, note))
    obligation = item(source, "FACT", note)
    assert not check(source, claim, obligation)
    changed = note.replace("不固定", "固定").replace("仅", "非").replace("90", "80")
    for bad in (
        replace(claim, conditions=(predicate, changed)),
        replace(claim, assertion=assertion.replace(note, changed)),
        replace(claim, conditions=(predicate,)), replace(claim, conditions=(note, predicate)),
        replace(claim, conditions=(*claim.conditions, "col_a = 2")),
        replace(claim, filters=("col_a = 2",)), replace(claim, formula=predicate),
        replace(claim, exceptions=(note,)), replace(claim, scope="不适用于对象甲"),
        replace(claim, assertion=assertion + "\n| col_a = 2 | 说明乙 |"),
    ):
        assert check(source, bad, obligation), bad
    for other in {predicate.replace("<=", "<"), predicate.replace("%m-%d", "%m"),
                  predicate.replace("'X'", "'Y'"), predicate + " AND col_a = 2"} - {predicate}:
        assert check(source, replace(claim, conditions=(other, note)), obligation)
        altered = assertion.replace(predicate, other)
        assert check(source, replace(claim, assertion=altered), obligation)
    assert bind(source, obligation, claim, claim)
    assert bind(source, obligation, replace(claim, conditions=(predicate,)), related=(claim,))
    borrowed = f"| col_a = 'Y' | {note} |"
    multiple = source.replace(note, "说明乙(限定乙)") + "\n" + borrowed
    assert check(multiple, claim, item(multiple, "FACT", note))
    assert check(source, claim, item(source, "FACT", changed))


@pytest.mark.parametrize("header", ["", "| 标题甲 | 处理方式 |\n| --- | --- |\n"])
@pytest.mark.parametrize("verb", ["为", "是"])
def test_header_qualifies_only_the_full_ordered_choice(header, verb):
    row = "| 项甲、项乙、项丙 | 使用本指标 |"
    source = header + row
    condition = f"标题甲{verb}项甲、项乙或项丙时"
    claim = Claim("definition", row, (condition,))
    obligation = item(source, "CONDITION", "使用本指标")
    assert not check(source, claim, obligation)
    for bad in ("项甲和项乙或项丙", "项甲、项乙且项丙", "项甲或项乙", "项甲、项乙或项丁",
                "项乙、项甲或项丙", "项甲、项乙或项丙或项丁"):
        assert check(source, replace(claim, conditions=(f"标题甲为{bad}时",)), obligation)
    for prefix in ("仅限标题甲", "若标题甲", "标题甲且条件乙", "标题甲为值甲且标题乙"):
        bad = replace(claim, conditions=(condition.replace("标题甲", prefix),))
        assert check(source, bad, obligation)
    if header:
        wrong_header = condition.replace("标题甲", "标题乙")
        assert check(source, replace(claim, conditions=(wrong_header,)), obligation)
    for assertion in (
        row.replace("本指标", "指标乙"), "使用本指标", "项甲、项乙、项丙：使用本指标",
    ):
        assert check(source, replace(claim, assertion=assertion), obligation)


def test_rendered_reference_requires_both_cells():
    link = "[主题乙](../主题乙.md)"
    source = f"| 请求甲 | 使用{link}中的规则 |"
    claim = rule("reference", "请求甲，使用主题乙中的规则。")
    for literal in (link, "主题乙"):
        obligation = item(source, "REFERENCE", literal)
        assert not check(source, claim, obligation)
        for text in (
            "使用主题乙中的规则。", "请求乙，使用主题乙中的规则。", "请求甲，使用主题乙。",
            "请求甲，使用[主题乙](./wrong.md)中的规则。", "仅限本地，请求甲，使用主题乙中的规则。",
            "使用 主题乙 中的规则。", f"使用{link}中的规则。", "主题乙",
        ):
            assert check(source, replace(claim, assertion=text), obligation)
        assert check(source, replace(claim, scope="仅限本地"), obligation)
    duplicate = source.replace("请求甲", link)
    assert check(duplicate, claim, item(duplicate, "REFERENCE", link))


def test_component_reference_requires_same_anchor_definition():
    link = "[主题乙](../../dir/主题乙.md)"
    source = f"| {link} | ID-001 | 角色说明乙 |"
    obligation = item(source, "REFERENCE", link, "主题甲")
    claim = Claim("reference", "主题甲的组件依赖引用独立知识主题 主题乙。", target="主题甲")
    peer = Claim(
        "definition", "主题甲依赖组件 主题乙；其标识为 ID-001，角色为 角色说明乙。", target="主题甲"
    )
    assert not bind(source, obligation, claim, related=(claim, peer))
    assert not bind(source, obligation, claim, peer)
    assert not bind(source, obligation, claim, related=(peer,))
    assert not bind(
        source, obligation, replace(claim, target=""), related=(replace(peer, target=""),)
    )
    duplicate = source.replace("角色说明乙", link)
    assert bind(duplicate, item(duplicate, "REFERENCE", link, "主题甲"), claim, related=(peer,))
    assert bind(source, obligation, claim)
    for bad in (
        replace(peer, statement_type="reference"), replace(peer, target="主题丙"),
        replace(peer, conditions=("仅限本地",)), replace(peer, scope="仅限本地"),
        *(replace(peer, assertion=peer.assertion.replace(old, new)) for old, new in (
            ("甲", "丙"), ("依赖", "不依赖"), ("主题乙", "主题丙"),
            ("001", "002"), ("说明乙", "说明丙"),
        )),
    ):
        assert bind(source, obligation, claim, related=(bad,)), bad
    for bad in (
        replace(claim, scope="仅限本地"), replace(claim, exceptions=("主题乙",)),
        replace(claim, conditions=("仅限本地",)), replace(claim, target="主题丙"),
        *(replace(claim, assertion=claim.assertion.replace("主题乙", text)) for text in (
            "[主题乙](./wrong.md)", "主题丙", "主题乙，仅限本地",
        )),
    ):
        assert bind(source, obligation, bad, related=(peer,)), bad


@pytest.mark.parametrize("kind", ["exception", "boundary"])
@pytest.mark.parametrize("coordinated", [True, False])
def test_negative_trigger_keeps_heading_and_ordered_actions(kind, coordinated):
    if coordinated:
        trigger = "任一项不可用时"
        result = "必须明确列出缺失项并使用降级名称"
        actions = (trigger + "，必须明确列出缺失项", trigger + "，必须使用降级名称")
    else:
        trigger = "无可用甲或字段不可用时"
        result = "不把缺失解释为 0，不据此宣称结构完整"
        actions = tuple(result.split("，"))
    source = trigger + "，" + result + "。"
    claim = Claim(kind, source, (trigger,), actions, scope="使用规则")
    obligation = item(source, "CONDITION", trigger)
    assert not check(source, claim, obligation)
    excluded = item(source, "EXCEPTION", result, polarity="EXCLUDED")
    assert not check(source, claim, excluded)
    for bad in (
        replace(claim, exceptions=actions[:1]), replace(claim, exceptions=actions[::-1]),
        replace(claim, conditions=("条件乙时",)), replace(claim, scope="仅限本地"),
        replace(claim, scope="对象甲为值乙"),
    ):
        assert check(source, bad, obligation), bad
        assert check(source, bad, excluded), bad
    if not coordinated:
        assert check(source, replace(claim, scope="全局"), obligation)
    if coordinated:
        for text in (actions[1].replace("必须", ""), actions[1].replace(trigger, "条件乙时")):
            assert check(source, replace(claim, exceptions=(actions[0], text)), obligation)


@pytest.mark.parametrize("subject", ["各组件", "各组成项", "各子项"])
def test_qualified_component_unit_requires_complete_prerequisite(subject):
    owner = f"指标甲的{subject}在相加前"
    first, second = owner + "必须先完成统一单位", "再参与组合计算"
    source = first + "，" + second + "。"
    claim = Claim("definition", source, (first, second), unit="统一单位", target="指标甲")
    obligation = item(source, "UNIT", "统一单位", owner)
    assert not check(source, claim, obligation)
    split = replace(claim, conditions=("在相加前", "必须先完成统一单位", second))
    assert not check(source, split, obligation)
    repeated = source.replace(second, second + "并统一单位")
    duplicate = item(repeated, "UNIT", "统一单位", owner)
    assert check(repeated, replace(claim, assertion=repeated), duplicate)
    for bad in (
        replace(claim, unit="UNIT_B"), replace(claim, target="指标乙"),
        replace(claim, assertion=source.replace("相加", "相减")),
        replace(claim, formula="col_a - col_b"),
        replace(claim, conditions=(first,)), replace(claim, conditions=(second, first)),
        replace(claim, conditions=(first.replace("相加", "相减"), second)),
        replace(claim, conditions=()), replace(claim, exceptions=(second,)),
    ):
        assert check(source, bad, obligation), bad
    for other in (owner.replace("甲", "乙"), owner.replace("相加", "相减")):
        assert check(source, claim, item(source, "UNIT", "统一单位", other))
