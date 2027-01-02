"""Wave 24-B equivalences and their failure boundaries, using synthetic evidence."""

from dataclasses import replace

import pytest
from test_wave22b_grounding_binding import check, item
from test_wave23b_binding_fixes import assert_binding

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim

UNSAFE_SCOPES = (
    "全局", "各场景", "每种场景", "全部", "通用", "任意", "不限", "对象甲为值甲",
    "启用条件乙", "对象乙有效", "对象甲存在", "采用对象乙", "col_b", "ABC",
)


@pytest.mark.parametrize("second", ["条件丙时采用对象丁", "仅条件丙时采用对象丁"])
@pytest.mark.parametrize("scope", ["", "章节甲"])
def test_partition_keeps_both_ordered_branches(scope, second):
    first = "条件甲时采用对象乙"
    source = first + "；" + second + "。"
    claim = Claim("boundary", source, (first,), (second,), scope=scope)
    for obligation in (
        item(source, "CONDITION", first), item(source, "CONDITION", second.split("采用")[0]),
        item(source, "SCOPE", second), item(source, "EXCEPTION", second, polarity="EXCLUDED"),
    ):
        assert_binding(source, claim, obligation, valid=True)
        for bad in (
            replace(claim, exceptions=()), replace(claim, exceptions=(first,)),
            replace(claim, assertion=second + "；" + first), replace(claim, assertion=first),
            replace(claim, conditions=(first, "条件丁时")), replace(claim, conditions=()),
            replace(claim, exceptions=(second.replace("采用", "不采用"),)),
            *(replace(claim, scope=s) for s in UNSAFE_SCOPES),
            replace(claim, scope="所有场景"),
            replace(claim, scope="不适用于条件甲"),
        ):
            assert check(source, bad, obligation), bad


@pytest.mark.parametrize("kind", ["boundary", "definition"])
@pytest.mark.parametrize("end", ["", "。"])
@pytest.mark.parametrize("result", ["使用本指标", "路由到场景丙"])
def test_colon_rule_requires_complete_cells(kind, end, result):
    source = f"| 场景甲 | {result} |"
    claim = Claim(kind, f"场景甲：{result}{end}", ("场景甲",))
    obligation = item(source, "CONDITION", result)
    assert_binding(source, claim, obligation, valid=True)
    for bad in (
        replace(claim, conditions=()), replace(claim, conditions=("场景乙",)),
        replace(claim, assertion=result), replace(claim, assertion=f"场景甲：{result[:-1]}"),
        replace(claim, assertion=f"场景乙：{result}"), replace(claim, exceptions=(result,)),
        replace(claim, assertion=f"场景甲：{result}或执行乙"),
    ):
        assert check(source, bad, obligation), bad


@pytest.mark.parametrize("kind,value,owner", [
    ("CLASSIFICATION", "分类甲", "col_a, col_b, col_c, col_d"),
    ("DEFINITION", "说明甲", "col_a, col_b, col_c"),
    ("FACT", "说明甲", "`col_c`、col_b、col_a"),
])
def test_collective_member_set_depends_on_role(kind, value, owner):
    source = "| 分类甲 | col_a, col_b, col_c, col_d | 说明甲；`col_d` 仅代表含义乙 |"
    claim = Claim("definition", source, exceptions=("col_d 仅代表含义乙",), target="分类甲")
    obligation = item(source, kind, value, owner)
    assert_binding(source, claim, obligation, valid=True)
    wrong_set = "col_a, col_b, col_c" if kind == "CLASSIFICATION" else "col_a, col_b, col_c, col_d"
    for invalid in (
        owner + " 以外", owner + " 除外",
        "col_a, col_d", "col_a, col_b", owner + ", col_x", owner + ", col_a", wrong_set,
    ):
        assert check(source, claim, item(source, kind, value, invalid))
    other = "说明甲" if kind == "CLASSIFICATION" else "分类甲"
    assert check(source, claim, item(source, kind, other, owner))
    for exceptions in ((), ("col_c 仅代表含义乙",), ("col_d 仅代表含义丙",)):
        assert check(source, replace(claim, exceptions=exceptions), obligation)


@pytest.mark.parametrize("kind", ["DEFINITION", "FACT"])
def test_single_remaining_owner(kind):
    source = "| 分类甲 | col_a, col_b | 说明甲；`col_b` 仅代表含义乙 |"
    claim = Claim("definition", source, exceptions=("col_b 仅代表含义乙",), target="分类甲")
    obligation = item(source, kind, "说明甲", "col_a")
    assert_binding(source, claim, obligation, valid=True)
    assert check(source, replace(claim, exceptions=()), obligation)
    for owner in ("col_a 除外", "col_b", "col_c", "col_a, col_b"):
        assert check(source, claim, item(source, kind, "说明甲", owner))
    larger = source.replace("col_a,", "col_a, col_c,")
    assert_binding(larger, replace(claim, assertion=larger), item(larger, kind, "说明甲", "col_a"),
                   valid=kind == "DEFINITION")


@pytest.mark.parametrize("kind", ["CONDITION", "FILTER"])
def test_masked_conditions_belong_to_their_own_lines(kind):
    anchor = "- **条件甲**：col_a >= 3"
    source = "- 标签乙：条件乙。\n" + anchor + "\n- 条件丙"
    claim = Claim("definition", source, ("条件乙", "col_a >= 3", "条件丙"))
    assert check(anchor, claim, item(anchor, kind, "col_a >= 3")) == ["CONDITION_OMISSION"]
    obligation = item(source, kind, "col_a >= 3")
    assert_binding(source, claim, obligation, valid=True)
    local = replace(claim, assertion=anchor)
    assert check(source, local, obligation) == ["CONDITION_OMISSION"]
    assert not check(source, replace(local, conditions=("col_a >= 3",)), obligation)
    for bad in (
        replace(claim, conditions=(*claim.conditions, "条件丁")),
        replace(claim, assertion=source.replace("条件乙", "条件丁")),
        replace(claim, assertion=source.replace("col_a", "col_b")),
        replace(claim, conditions=("条件乙", "条件丙")),
        replace(claim, conditions=("条件乙", "col_a <= 3")),
        replace(claim, conditions=("条件乙", "col_b >= 3")),
    ):
        assert check(source, bad, obligation), bad


@pytest.mark.parametrize("kind", ["CONDITION", "FILTER"])
def test_masked_sibling_cannot_replace_local_predicate(kind):
    predicate = "col_a = 'A B'"
    sibling = "col_a != 'A B'"
    anchor = "- **条件甲**：" + predicate
    source = anchor + "\n- " + sibling
    claim = Claim("filter", source, (sibling,))
    for evidence in (anchor, source):
        assert check(evidence, claim, item(evidence, kind, predicate)) == ["CONDITION_OMISSION"]
    both = replace(claim, conditions=(predicate, sibling))
    for evidence in (anchor, source):
        assert check(evidence, both, item(evidence, kind, predicate)) == ["CONDITION_OMISSION"]


@pytest.mark.parametrize("kind", ["CONDITION", "FILTER"])
def test_heading_cannot_supply_missing_conjunct(kind):
    predicate = "col_a >= 3 AND col_b = 5"
    source = "- **条件甲**：" + predicate
    claim = Claim("filter", source, ("章节甲", predicate), scope="章节甲")
    obligation = item(source, kind, predicate)
    assert not check(source, claim, obligation)
    for partial in ("col_a >= 3", "col_b = 5"):
        bad = replace(claim, conditions=("章节甲", partial))
        assert check(source, bad, obligation) == ["CONDITION_OMISSION"]


@pytest.mark.parametrize("field", ["章节甲", "章节甲：col_a = 'A B'", "筛选条件：col_a = 'A B'"])
def test_masked_predicate_accepts_only_grounded_labels_and_restatement(field):
    predicate = "col_a = 'A B'"
    source = f"- **条件甲**：{predicate}"
    claim = Claim("filter", source, (field,), scope="章节甲")
    obligation = item(source, "FILTER", predicate)
    assert not check(source, claim, obligation)
    for invalid in ("章节乙", "章节乙：" + predicate, "条件丁", "章节甲：col_a = 'AB'",
                    "筛选条件：col_b = 'A B'", "筛选条件：col_a != 'A B'", "筛选条件：col_a",
                    "筛选条件：col_a = 'A B' 或条件乙", "不" + predicate):
        assert check(source, replace(claim, conditions=(invalid,)), obligation), invalid
    for scope in (*UNSAFE_SCOPES, "col_b = 3", "未启用条件乙", "共三项"):
        assert check(source, replace(claim, conditions=(scope,), scope=scope), obligation)
    assert check(source, replace(claim, assertion="条件甲", conditions=("章节甲",)), obligation)
    swapped = replace(claim, assertion="col_b = 'A B'", conditions=("章节甲", predicate))
    assert check(source, swapped, obligation)
    local = replace(claim, assertion=predicate, conditions=("章节甲",))
    assert check(source, local, obligation)


def test_masked_prose_condition_keeps_subject_and_predicate():
    source = "- **对象甲满足条件乙时**，执行动作甲。"
    claim = Claim("boundary", source, ("当对象甲满足条件乙时",))
    obligation = item(source, "CONDITION", "对象甲满足条件乙时")
    assert not check(source, claim, obligation)
    for field in ("当对象乙满足条件乙时", "当对象甲不满足条件乙时", "当对象甲满足条件丙时"):
        assert check(source, replace(claim, conditions=(field,)), obligation)


@pytest.mark.parametrize("formula", ["col_a + col_b", "指标甲 = col_a + col_b"])
def test_formula_with_collective_prerequisite_and_default_unit(formula):
    prerequisite = "两个组件统一单位后才能相加"
    source = f"{prerequisite}；默认单位为 UNIT_A；指标甲 = col_a + col_b。"
    claim = Claim(
        "formula", source, (prerequisite,), formula=formula, unit="UNIT_A", target="指标甲"
    )
    obligation = item(source, "UNIT", "UNIT_A", "指标甲的默认单位")
    assert_binding(source, claim, obligation, valid=True)
    for invalid in ("col_a - col_b", "col_b + col_a", "col_a + col_c", "col_a", "col_a + col_b + 1",
                    "指标乙 = col_a + col_b", "col_a + col_b * UNIT_B"):
        assert check(source, replace(claim, formula=invalid), obligation)
    for bad in (
        replace(claim, unit="UNIT_B"), replace(claim, target="指标乙"),
        replace(claim, conditions=()), replace(claim, conditions=("统一单位后相加",)),
        replace(claim, assertion=source.replace("才能", "不能")),
    ):
        assert check(source, bad, obligation)


@pytest.mark.parametrize("expression,prefix", [("5 + col_b", "."), ("col_a + col_b", "- ")])
def test_formula_preserves_leading_arithmetic(expression, prefix):
    prerequisite = "两个组件统一单位后才能相加"
    source = f"{prerequisite}；默认单位为 UNIT_A；指标甲 = {expression}。"
    claim = Claim(
        "formula", source, (prerequisite,), formula=expression, unit="UNIT_A", target="指标甲"
    )
    obligation = item(source, "UNIT", "UNIT_A", "指标甲的默认单位")
    assert not check(source, claim, obligation)
    assert check(source, replace(claim, formula=prefix + expression), obligation)


def test_normalization_text_can_only_repeat_the_grounded_operation():
    prerequisite = "两个组件统一单位后才能相加"
    source = f"{prerequisite}；默认单位为 UNIT_A。"
    claim = Claim(
        "formula", source, (prerequisite,), formula=prerequisite, unit="UNIT_A", target="指标甲"
    )
    obligation = item(source, "UNIT", "UNIT_A", "指标甲的默认单位", "NEUTRAL")
    assert_binding(source, claim, obligation, valid=True)
    for formula in ("col_a + col_b", prerequisite.replace("相加", "相减"), "UNIT_A"):
        assert check(source, replace(claim, formula=formula), obligation)


@pytest.mark.parametrize("actions", [(), ("必须执行甲", "记录乙"), ("必须执行甲，记录乙",)])
def test_negative_trigger_boundary_preserves_every_action(actions):
    trigger = "任一项不可用时"
    source = trigger + "，必须执行甲，记录乙。"
    claim = Claim("boundary", source, (trigger,), actions, scope="章节甲")
    for obligation in (item(source, "CONDITION", trigger), item(source, "FACT", "记录乙")):
        assert_binding(source, claim, obligation, valid=True)
        for bad in (
            *(replace(claim, scope=s) for s in UNSAFE_SCOPES),
            replace(claim, scope="全部适用"), replace(claim, scope="任一项可用时"),
            replace(claim, conditions=()), replace(claim, conditions=("任一项可用时",)),
            replace(claim, assertion=source.replace("必须", "不得")),
            replace(claim, assertion=source.replace("，记录乙", "")),
            replace(claim, exceptions=("记录乙", "必须执行甲")),
            replace(claim, exceptions=("必须执行甲",)),
        ):
            assert check(source, bad, obligation), bad


@pytest.mark.parametrize("verb,state", [("标明", "未应用该筛选"), ("需说明", "未启用该条件")])
@pytest.mark.parametrize("trigger", ["", "任一项不可用时"])
@pytest.mark.parametrize("polarity", ["REQUIRED", "NEUTRAL"])
def test_disclosure_affirms_a_negative_state(verb, state, trigger, polarity):
    prefix = trigger + "，必须执行甲，" if trigger else ""
    source = prefix + verb + state + "。"
    claim = Claim("boundary", source, (trigger,) if trigger else ())
    for literal in (verb + state, verb + state + "。", state):
        obligation = item(source, "FACT", literal, polarity=polarity)
        assert_binding(source, claim, obligation, valid=True)
        for scope in (*UNSAFE_SCOPES, "主体已激活", "主体是成员", "只限对象甲"):
            assert check(source, replace(claim, scope=scope), obligation), scope
        if trigger:
            exception = replace(
                claim, statement_type="exception", exceptions=("必须执行甲", verb + state)
            )
            assert not check(source, replace(exception, scope=trigger), obligation)
            assert check(source, replace(exception, scope="全局"), obligation)
        for bad in (
            replace(claim, assertion=source.replace(verb, "")),
            replace(claim, assertion=source.replace("未", "已")),
            replace(claim, assertion=source.replace(verb, "不得" + verb)),
            replace(claim, exceptions=(state,)),
        ):
            assert check(source, bad, obligation), bad


def test_round2_guards_filters_and_boundary_second_branch():
    masked = "- **条件甲**：col_a >= 3 AND col_b = 5"
    bad_filter = Claim(
        "filter", masked, ("章节甲",), filters=("col_a >= 3",), scope="章节甲"
    )
    for kind in ("CONDITION", "FILTER"):
        assert check(masked, bad_filter, item(masked, kind, "col_a >= 3 AND col_b = 5"))
    paired = "条件甲时采用对象乙；条件丙时采用对象丁。"
    half = Claim("boundary", "条件甲时采用对象乙", ("条件甲时采用对象乙",))
    assert check(paired, half, item(paired, "BOUNDARY", "条件丙时采用对象丁", polarity="REQUIRED"))
