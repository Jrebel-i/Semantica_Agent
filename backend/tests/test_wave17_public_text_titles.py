"""Disclosure checks for synthetic titles and subtraction at the public boundary."""

import pytest

from semantica_agent.modules.distillation.public_projection import project_public_prose
from semantica_agent.modules.semantics.extensions import mask_title_separators, rule_has_expression
from semantica_agent.semantic_audit.public_text import (
    contains_sql_arithmetic,
    contains_sql_predicate_or_expression,
    unsafe_business_formula,
    unsafe_public_text,
)

TITLE = "Alpha Beta - Gamma - Delta"
ROW = f"{TITLE} | 5 | 2026-08-19"
PROSE = f"来源：看板 {TITLE}；计数 4；日期 2026-08-19。"


def assert_private(text: str) -> None:
    assert contains_sql_arithmetic(text)
    assert contains_sql_predicate_or_expression(text)
    assert unsafe_public_text(text)
    assert unsafe_business_formula(text)
    assert project_public_prose(text, source_text=text) is None


@pytest.mark.parametrize(
    "text",
    [
        f"| {ROW} |",
        ROW,
        "Alpha   Beta - Gamma | 5 | 2026-08-19",
        "| Portal Alpha - PQR - XY | 5 | 2026-08-19 |",
        "| Alpha Beta - Gamma - Q1 | 12 | 2026-07-01 |",
        "| Alpha Beta - Q1 | — | 5 | 2026-08-19 |",
        "| Alpha Beta - Q1 |   | 5 | 2026-08-19 |",
        "| 2024-02-29 | Alpha\tBeta\t-\tGamma | 0 |",
        PROSE,
        f"来源（累计统计，注①排序说明）：看板 {TITLE}；计数 4；日期 2026-08-19。",
        f"日期:2026-08-19; {TITLE}; 数量: 5",
    ],
)
@pytest.mark.parametrize("ending", ["", "\n", "\r\n"])
def test_metadata_survives_projection(text: str, ending: str) -> None:
    original = text + ending
    assert (
        mask_title_separators(original)
        == text.replace(" - ", "   ").replace("\t-\t", "\t \t") + ending
    )
    assert not contains_sql_arithmetic(original)
    assert not contains_sql_predicate_or_expression(original)
    assert not unsafe_public_text(original)
    assert not rule_has_expression(original)
    projected = project_public_prose(original, source_text=original)
    assert projected is not None and projected.text == text
    assert unsafe_business_formula(original)


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_markdown_bullets_and_headings_preserve_projection(ending: str) -> None:
    for sample in (
        f"- First item{ending}- Second item",
        f"## Alpha{ending}- Beta",
    ):
        assert not contains_sql_arithmetic(sample)
        assert not unsafe_public_text(sample)
        assert not rule_has_expression(sample)
        projected = project_public_prose(sample, source_text=sample)
        assert projected is not None and projected.text == sample
    assert_private(f"a{ending}- b")


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_unbordered_table_keeps_adjacent_arithmetic_visible(ending: str) -> None:
    table = ending.join(["标题 | 数量 | 日期", "--- | --- | ---", ROW, ROW, ""])
    assert not unsafe_public_text(table)
    assert not rule_has_expression(table)
    assert project_public_prose(table, source_text=table) is not None
    assert_private(table + "a - b")
    assert_private(table + "Alpha - Beta Gamma | 1 | 2026-08-19")


@pytest.mark.parametrize(
    "text",
    [
        "Alpha - Beta",
        "Alpha - Beta Gamma",
        "Alpha - Beta - Gamma Delta",
        "Alpha Beta - Gamma Delta",
        "Alpha Beta - Gamma",
        "Order Alpha - Beta",
        TITLE,
        "SELECT Alpha Beta, Gamma - Delta Echo",
        "a - b",
        "X - Y",
        "alpha - beta",
        "ALPHA - BETA",
        "value_a - value_b",
        "Alpha Beta + Gamma Delta",
        "`Alpha Beta` - `Gamma Delta`",
        '"Alpha Beta" - "Gamma Delta"',
        "'Alpha Beta' - 'Gamma Delta'",
        "[Alpha Beta] - [Gamma Delta]",
        "Alpha Beta − Gamma",
        "Alpha Beta － Gamma",
        "Alpha Beta\u200b - Gamma",
        f"{TITLE}；a - b",
        f"| {TITLE} | Alpha - Beta |",
        f"{TITLE} 2026-08-19",
    ],
)
def test_bare_expressions_and_implicit_aliases_stay_private(text: str) -> None:
    assert_private(text)


@pytest.mark.parametrize(
    "title",
    [
        "Alpha - Beta Gamma",
        "Alpha - Beta - Gamma Delta",
        "Alpha Beta - 10",
        "Alpha Beta - metric_a",
        "Alpha Beta - SUM(x)",
        "Alpha Beta - Gamma * 2",
        "SELECT Alpha Beta - Gamma",
        "Alpha Beta - (Gamma)",
        "Alpha Beta - -Gamma",
        "Alpha Beta - Gamma.Delta",
        "Alpha Beta - gamma",
        "Alpha Beta - X",
        "Alpha Beta - ABCDEFG",
        "Q1 Alpha - Gamma",
        "Alpha - Q1",
        "Alpha Beta - X1_2",
        "Alpha Beta - x1",
        "Alpha Beta - Gamma / Delta",
        "Alpha Beta - Gamma % Delta",
        "Alpha Beta - Gamma !",
        "Alpha Beta - Gamma = Delta",
        "Alpha Beta - Gamma < Delta",
        "Alpha Beta - Gamma > Delta",
        "Alpha Beta − Gamma",
        "Alpha Beta － Gamma",
        "Alpha Beta\u200b - Gamma",
        "Alpha Beta - `Gamma`",
    ],
)
def test_invalid_title_in_metadata_stays_private(title: str) -> None:
    assert_private(f"| {title} | 5 | 2026-08-19 |")


@pytest.mark.parametrize(
    "text",
    [
        f"| {TITLE} | 5 |",
        f"| {TITLE} | 2026-08-19 |",
        f"| {TITLE} | 5 | 2026-02-30 |",
        f"| {ROW} | Echo |",
        f"| {TITLE} | 1.5 | 2026-08-19 |",
        f"{TITLE}；日期 2026-08-19。",
        f"{TITLE}；数量 5；日期 2026-02-29。",
        f"{TITLE}；数量 5；\n日期 2026-08-19。",
        f"{TITLE}；数量 5.5；日期 2026-08-19。",
        f"{PROSE}；a - b",
        f"来源（a = 1）：看板 {TITLE}；计数 4；日期 2026-08-19。",
        f"来源（a - b）：看板 {TITLE}；计数 4；日期 2026-08-19。",
        f"| {ROW} |\nx = 1",
    ],
)
def test_metadata_must_be_verified_on_one_line(text: str) -> None:
    assert_private(text)


@pytest.mark.parametrize(
    "keyword",
    "SELECT SUM CASE WHEN THEN ELSE END AND OR NOT IN IS NULL FROM WHERE AS AVG MIN MAX COUNT "
    "COALESCE CAST DISTINCT GROUP BY ORDER HAVING JOIN ON UNION ALL TRUE FALSE IF NULLIF MATCH "
    "POSITION OPENJSON XMLTABLE".split(),
)
def test_sql_words_disqualify_the_entire_chain(keyword: str) -> None:
    token = keyword if len(keyword) == 2 else keyword.title()
    text = f"| Alpha Beta - {token} - Delta | 5 | 2026-08-19 |"
    assert_private(text)
    assert rule_has_expression(text)


@pytest.mark.parametrize("char", "\u200b\u200c\u200d\u2060\ufeff")
@pytest.mark.parametrize("pattern", ["a{} - b", "a {}- b", "a -{} b", "a - {}'2'"])
def test_invisible_characters_cannot_hide_subtraction(char: str, pattern: str) -> None:
    assert_private(pattern.format(char))
    assert rule_has_expression(pattern.format(char))


@pytest.mark.parametrize("text", ["a -\nb", "a -\n'2'", "a\r\n- b", "a\n-\nb", "a-\nb"])
def test_multiline_subtraction_stays_private(text: str) -> None:
    assert_private(text)
    assert rule_has_expression(text)


def test_count_and_date_do_not_hide_bitwise_expressions() -> None:
    assert unsafe_public_text("a | 5 | 2026-08-19")


def test_quoted_prose_is_not_subtraction() -> None:
    text = "来源：'说明' - 中文。"
    assert not contains_sql_arithmetic(text)
    assert not contains_sql_predicate_or_expression(text)
    assert not unsafe_public_text(text)
    assert not unsafe_business_formula(text)
    assert not rule_has_expression(text)
    assert project_public_prose(text, source_text=text) is not None


def test_formula_operands_do_not_get_the_prose_exception() -> None:
    assert unsafe_business_formula(f"Result = {TITLE}")
