"""Synthetic prose frames and arithmetic controls for slash-separated labels."""

import pytest

from semantica_agent.modules.semantics.extensions import rule_has_expression


@pytest.mark.parametrize("frame", ["常见说法", "说法", "口径", "视角", "场景", "维度", "习惯"])
def test_framed_pair(frame):
    assert not rule_has_expression(f"角色甲/角色乙{frame}")
    assert rule_has_expression(f"甲额/乙数{frame}")
    assert rule_has_expression(f"甲/乙量{frame}")
    assert rule_has_expression(f"甲 / 乙{frame}")


@pytest.mark.parametrize("prefix", ["看某", "按某", "针对", "区分", "覆盖"])
@pytest.mark.parametrize("labels", ["甲/乙", "甲/乙/丙", "方甲/方乙/方丙的明细", "甲/乙统计"])
def test_prefixed_list(prefix, labels):
    assert not rule_has_expression(prefix + labels)


@pytest.mark.parametrize(
    "hint",
    (
        "计算 公式 除以 比值 比率 相除 之比 占比 合计 分子 分母 "
        "乘以 加上 减去 之商 相乘 相加 相减 求商 求积 求和"
    ).split(),
)
def test_calculation_hint_applies_across_the_line(hint):
    assert rule_has_expression(f"{hint}：角色甲/角色乙常见说法")
    assert rule_has_expression(f"看某甲项/乙项{hint}")


@pytest.mark.parametrize("measure", ["值", "额", "数", "率", "量", "分子", "分母"])
def test_measure_in_any_position(measure):
    assert rule_has_expression(f"按某甲{measure}/乙/丙统计")
    assert rule_has_expression(f"针对甲/乙{measure}/丙")
    assert rule_has_expression(f"看某甲/乙/丙{measure}的明细")
    assert rule_has_expression(f"覆盖甲/乙{measure}统计")


@pytest.mark.parametrize(
    "text",
    [
        "看某甲/乙的值",
        "看某甲/乙/丙的总额",
        "看某甲/乙的总量明细",
        "针对甲/乙数条件",
        "覆盖甲/乙数范围统计",
        "甲/乙数的常见说法",
        "按某甲/乙乘以丙",
        "甲/乙加上丙说法",
        "甲/乙之商口径",
        "看某一百/二十",
        "三/四口径",
        "看某甲/乙\n/ 分母",
        "看某甲/乙\n/SELECT",
        "看某甲/乙/\r丙",
        "甲A/乙B维度",
        "甲A/乙B分组",
        "类型A/分类B维度",
        "## 甲额 / 乙数维度",
        "## 甲/乙数维度",
        "## 甲 / 乙维度",
        "类别-子类甲/乙数维度：甲项",
        "看某甲/-乙",
        "甲/+乙口径",
    ],
)
def test_prose_cannot_mask_arithmetic(text):
    assert rule_has_expression(text)


@pytest.mark.parametrize(
    "text",
    [
        "类型A/类型B维度",
        "类别-子类甲/子类乙维度：甲项",
        "| 类别-子类甲/子类乙维度 |",
        "## 甲/乙维度",
        "甲/乙的常见说法",
    ],
)
def test_structural_pairs_remain_prose(text):
    assert not rule_has_expression(text)


@pytest.mark.parametrize("operator", list("+-*=<>"))
def test_mixed_operators(operator):
    assert rule_has_expression(f"角色甲{operator}乙/丙常见说法")
    assert rule_has_expression(f"区分甲/乙{operator}丙")


@pytest.mark.parametrize(
    "text",
    [
        "按某甲额/乙数/丙量统计",
        "看某分子/分母",
        "甲/乙占比口径",
        "计算甲/乙常见说法",
        "甲数/乙常见说法",
        "甲/乙数常见说法",
        "看某甲/乙数常见说法",
        "甲乙/丙丁",
        "甲/乙/丙",
        "针对甲/乙/丙/丁",
        "看某甲 /乙/丙的明细",
        "按某甲/乙 / 丙",
        "类别甲 / 类别乙说法",
        "甲A/乙口径",
        "看某甲/乙B",
        "按某甲/2/丙",
        "SELECT/乙场景",
        "覆盖甲/COUNT",
        "`甲/乙常见说法`",
        "`甲`/`乙`口径",
        "看某甲/乙，丙丁/戊己",
        "看某甲/乙再乘一百",
        "看某甲额/乙量统计结果",
        "甲额/乙量统计结果口径",
    ],
)
def test_ambiguous_or_expression_text_stays_restricted(text):
    assert rule_has_expression(text)


@pytest.mark.parametrize("text", ["区分Y/N", "区分T/F", "标志位：区分Y/N"])
def test_flag_pair_with_list_prefix_stays_allowed(text):
    assert not rule_has_expression(text)
