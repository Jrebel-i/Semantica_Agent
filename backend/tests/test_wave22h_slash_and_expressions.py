"""Categorical punctuation and arithmetic in flattened dictionary rows."""

import pytest

from semantica_agent.modules.semantics.extensions import rule_has_expression


@pytest.mark.parametrize(
    "text",
    [
        "编码/名称",
        "甲类/乙类/丙类",
        "是/否",
        "Y/N",
        "类型甲/类型乙、是/否",
        "类别-子类A/子类B：编码/名称、甲项/乙项说明",
        "类别-甲项：甲项编码/甲项名称、乙项编码",
        "度量-甲数/乙项：甲项说明、乙项说明",
        "甲项/乙项说明",
        "维度-甲乙/丙丁：甲项说明、乙项说明",
        "度量-分类甲/分类乙：子项甲/子项乙说明",
        "类别-甲乙/丙丁：甲项、乙项",
        "标志位：各类Y/N开关或标记",
        "| 类别-甲乙/丙丁 | 甲组/乙组/丙组数、是/否 |",
        "| 类别-甲项 | 编码/名称、甲类/乙类/丙类 |",
    ],
)
def test_categorical_slashes(text):
    assert not rule_has_expression(text)


@pytest.mark.parametrize(
    "text",
    [
        "分子/分母",
        "值/量",
        "甲值/乙数",
        "甲额/乙量",
        "甲乙/丙丁",
        "甲项 / 乙项 / 丙数",
        "甲项-乙项/丙项",
        "类别-甲项：甲乙/丙丁、编码/名称",
        "甲项 / 甲项合计",
        "A / B",
        "A - B",
        "甲项 - 乙项",
        "甲值-乙值",
        "12-3",
        "甲项+乙项",
        "甲项*乙项",
        "甲项÷乙项",
        "甲项×乙项",
        "A = B",
        "A > B",
        "A < B",
        "ABS(1)",
        "SUM(1)",
        "甲类/乙类、甲乙/丙丁",
        "类别-甲项：甲乙 / 丙丁、是/否",
        "类别-甲项：甲乙/丙丁",
        "类别-甲项：编码/名称。甲乙/丙丁、乙项",
        "类别-甲项：编码/名称，甲乙/丙丁、乙项",
        "CASE WHEN 1 THEN 2 END",
        "${甲项}",
        "`甲项`",
        "类别-甲值/乙量：甲项、乙项",
        "类别-甲项：编码/名称、甲额/乙数",
        "类别-甲项：甲值/乙值/丙值、是/否",
        "类别-甲项：分子/分母、甲类/乙类",
        "类别-甲项：甲类/SELECT、乙项",
        "类别-甲项：甲类/乙类/2",
        "类别-甲项：甲类/乙类、Y/N+1",
        "类别-甲项：甲类/乙类、A / B",
        "计算公式：甲类/乙类/丙类",
        "Y/N AS A",
        "| 指标 | 总额/总量/总数 |",
        "| 指标 | 甲项/乙项/丙数 |",
    ],
)
def test_expressions_remain_restricted(text):
    assert rule_has_expression(text)
