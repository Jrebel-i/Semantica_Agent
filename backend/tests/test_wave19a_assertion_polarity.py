"""Obligation-local assertion checks through two materialized V3 votes."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item

BASE = "甲项不得纳入乙项"
INVERSION = "NEGATION_INVERSION"


@pytest.fixture(params=["NEGATION", "EXCEPTION"])
def check(request):
    def replay(source, summary, *, line=1, literal="甲项", sibling=None, **fields):
        end = line + source.count("\n")
        claims = [_claim(summary, end, **fields)]
        if sibling:
            claims.append(_claim(sibling, end))
        item = _item(end, request.param, literal, *range(1, len(claims) + 1), start=line)
        return _codes((span("s", source, line), claims, [item]))

    return replay


@pytest.mark.parametrize(
    "source,summary,fields",
    [
        ("甲项使用乙项，不使用丙项。", "甲项使用乙项，不使用丙项", {}),
        ("甲项先核对状态；不得直接采用乙项。", "甲项先核对状态；不得直接采用乙项", {}),
        ("仅丙项时" + BASE, BASE, dict(conditions=["仅丙项时"])),
        ("甲项在丙项时不得纳入乙项", BASE, dict(scope="在丙项时")),
        (BASE + "且不得纳入丙项", "甲项不能纳入乙项且不能纳入丙项", {}),
        (BASE + "且不得纳入丙项", "甲项不能纳入乙项或丙项", {}),
        (BASE + "；丙项不得纳入丁项", BASE, {}),
        ("甲项并非乙项", "甲项并非乙项", {}),
        ("甲项莫要纳入乙项；丙项不得纳入丁项", "甲项莫要纳入乙项", {}),
        (BASE, "禁止将甲项纳入乙项", {}),
        (BASE, "甲项不能计入乙项", {}),
        ("甲项与乙项来源不同，不得直接合并", "甲项与乙项来源不同，不得直接合并", {}),
        ("甲项未知，不得合并", "甲项未知，不得合并", {}),
        ("## 丙项\n" + BASE, BASE, dict(scope="丙项")),
        ("2025-01-01，" + BASE, BASE, dict(effective_from="2025-01-01")),
    ],
)
def test_qualified_assertion(check, source, summary, fields):
    assert not check(source, summary, **fields)


@pytest.mark.parametrize(
    "line,source,summary,fields",
    [
        (14, "未指定乙项时，甲项采用丙项", "未指定乙项时，甲项采用丙项", {}),
        (
            49,
            "- **甲签**：甲项按乙项取值，不把丙项改为丁项。",
            "甲项按乙项取值，不把丙项改为丁项",
            {},
        ),
        (52, "甲项不取乙项，也不取丙项", "甲项不取乙项，也不取丙项", {}),
        (59, "甲项包含乙项，不与丙项再次相加", "甲项包含乙项，不与丙项再次相加", {}),
        (68, "当前丙项，甲项不得纳入乙项", BASE, dict(scope="当前丙项")),
        (32, "甲项指向乙项，不直接指向丙项", "甲项指向乙项，不直接指向丙项", {}),
        (55, "甲项先核对乙项，不得仅因丙项采用丁项", "甲项先核对乙项，不得仅因丙项采用丁项", {}),
        (
            77,
            "| 丙项 | 甲项核对乙项且不得采用丁项 |",
            "甲项核对乙项且不得采用丁项",
            dict(scope="丙项"),
        ),
        (
            77,
            "| 按甲项汇总，但乙项不支持甲项 | 丙项 |",
            "按甲项汇总，但乙项不支持甲项时，结果名称为“丙项”",
            {},
        ),
        (82, "甲项归于乙项，不能按丙项拆分", "甲项归于乙项，不能按丙项拆分", {}),
        (71, "**丁签**：甲项不得纳入乙项", "甲项不能计入乙项", {}),
    ],
)
def test_synthetic_sentence_structures(check, line, source, summary, fields):
    assert not check(source, summary, line=line, **fields)


@pytest.mark.parametrize(
    "summary",
    [
        "甲项纳入乙项",
        "乙项不得纳入甲项",
        "甲项不得纳入丙项",
        "甲项不得移出乙项",
        "甲项不得不纳入乙项",
        "甲项不得只纳入乙项",
        BASE + "但可纳入乙项",
        "甲项纳入乙项且丙项不得纳入丁项",
        "甲项纳入乙项，丙项未知",
    ],
)
def test_changed_assertion(check, summary):
    assert INVERSION in check(BASE, summary)


@pytest.mark.parametrize(
    "source,summary,fields",
    [
        (BASE + "且不得纳入丙项", BASE + "且不得纳入丙项但可纳入丙项", {}),
        ("甲项先核对乙项，不得采用丙项", "甲项先核对乙项，不得采用丙项但甲项可采用丙项", {}),
        ("未指定乙项时，甲项采用丙项", "未指定乙项时，甲项不采用丙项", {}),
        ("甲项不同意乙项", "甲项同意乙项，丙项不得纳入丁项", {}),
        (BASE, "丙项", dict(scope=BASE)),
        ("仅丙项，" + BASE, BASE, {}),
        (BASE, "仅丙项，" + BASE, {}),
        ("甲项不取乙项，也不取丙项", "甲项不取乙项，也取丙项", {}),
        (
            "| 按甲项汇总，但乙项不支持甲项 | 丙项 |",
            "按甲项汇总，但乙项不支持甲项时，结果名称为“丁项”",
            {},
        ),
        (
            "| 按甲项汇总，但乙项不支持甲项 | 丙项 |",
            "按甲项汇总，但乙项支持甲项时，结果名称为“丙项”",
            {},
        ),
        (BASE, BASE, dict(conditions=["仅丙项"])),
        (BASE, BASE, dict(scope="仅丙项")),
        ("仅丙项时" + BASE, BASE, {}),
        ("仅丙项时，" + BASE, BASE, {}),
        (BASE + "且不得纳入丙项", BASE, {}),
        (BASE + "且不得纳入丙项", BASE + "且可纳入丙项", {}),
        (BASE, "仅丙项时，" + BASE, {}),
        (BASE, "甲项纳入乙项", dict(exceptions=[BASE])),
        ("甲项未知；丙项不得纳入丁项", "丙项不得纳入丁项", {}),
        ("甲项莫要纳入乙项；丙项不得纳入丁项", "丙项不得纳入丁项", {}),
        (BASE, BASE, dict(sibling="甲项纳入乙项")),
        (BASE, "甲项纳入乙项", dict(exceptions=["丙项不得纳入丁项"])),
        ("| 仅丙项 | 丁项 |\n| 甲项不得纳入乙项 | 戊项 |", BASE, dict(scope="仅丙项")),
        (
            "| 2025-01-01 | 丁项 |\n| 甲项不得纳入乙项 | 戊项 |",
            BASE,
            dict(effective_from="2025-01-01"),
        ),
    ],
)
def test_qualification_and_ownership(check, source, summary, fields):
    assert INVERSION in check(source, summary, **fields)


@pytest.mark.parametrize("kind", ["NEGATION", "EXCEPTION"])
def test_row_local_anchor_uses_governing_heading_only(kind):
    text = f"## 丙项\n| 甲标 | 乙标 |\n|---|---|\n| 丁项 | 乙项 |\n| {BASE} | 戊项 |"
    for scope in ["丙项", "甲标", "丁项"]:
        codes = _codes((span("s", text), [_claim(BASE, 5, scope=scope)], [_item(5, kind, "甲项")]))
        assert (INVERSION in codes) == (scope == "丁项")


@pytest.mark.parametrize("kind", ["NEGATION", "EXCEPTION"])
def test_interval_cannot_come_from_neighbor_claim(kind):
    text = "| 2025-01-01 至 2025-02-01 | 丙项 |\n| 甲项不得纳入乙项 | 丁项 |"
    claims = [
        _claim("丙项", 1, effective_from="2025-01-01", effective_to="2025-02-01"),
        _claim(BASE, 2, effective_from="2025-01-01", effective_to="2025-02-01"),
    ]
    codes = _codes((span("s", text), claims, [_item(2, kind, "甲项", 1, 2, start=1)]))
    assert INVERSION in codes


@pytest.mark.parametrize(
    "source,summary",
    [
        ("| 按甲项汇总，但乙项不支持甲项 | 丙项 |", "| 按甲项汇总，但乙项不支持甲项 | 丁项 |"),
        ("甲项先核对乙项，不得采用丙项", "丁项先核对乙项，不得采用丙项"),
        (BASE, f"{BASE}，但可将甲项纳入乙项"),
        ("未指定乙项时，甲项采用丙项", "未指定乙项时，甲项采用丙项，但甲项不采用丙项"),
    ],
)
def test_r2_consequence_subject_and_competing_assertions(check, source, summary):
    assert INVERSION in check(source, summary)
