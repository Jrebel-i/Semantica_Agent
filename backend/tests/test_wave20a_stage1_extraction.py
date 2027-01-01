"""Synthetic V3 evidence replay for assertion and physical row ownership."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item

INVERSION = "NEGATION_INVERSION"
DRIFT = "FORMULA_OR_UNIT_DRIFT"


def _negative(source, summary, literal="甲", *, sibling=None, **fields):
    claims = [_claim(summary, 1, **fields)]
    if sibling:
        claims.append(_claim(sibling, 1))
    item = _item(1, "NEGATION", literal, *range(1, len(claims) + 1))
    return _codes((span("s", source), claims, [item]))


@pytest.mark.parametrize("source", ["| 甲项 | 乙项未定 |", "甲项，乙项未定"])
def test_literal_in_another_constituent_requires_complete_owner(source):
    assert not _negative(source, source, "甲项")
    for summary in ["乙项未定", "甲项", "| 丙项 | 乙项未定 |"]:
        assert INVERSION in _negative(source, summary, "甲项")


@pytest.mark.parametrize("separator", ["。也", "。", "，并", "，也"])
def test_subject_sharing_requires_both_negatives(separator):
    source = f"甲不取乙{separator}不取丙。"
    assert not _negative(source, source)
    assert INVERSION in _negative(source, "甲不取乙")


def test_independent_sentences_and_coordinated_negatives():
    source = "甲取乙，不取丙。丁取戊，不取己。"
    items = [_item(1, "NEGATION", "甲", 1), _item(1, "NEGATION", "丁", 2)]
    claims = [_claim("甲取乙，不取丙", 1), _claim("丁取戊，不取己", 1)]
    assert not _codes((span("s", source), claims, items))
    claims[1] = _claim("丁取戊", 1)
    assert INVERSION in _codes((span("s", source), claims, items))
    assert INVERSION in _negative("甲不取乙，也不取丙", "甲不取乙")
    assert INVERSION in _negative("甲取乙，不取丙", "丁取乙，不取丙")
    assert INVERSION in _negative("甲取乙，不取丙", "不取丙")
    assert INVERSION in _negative("甲取乙，不取丙", "甲取乙，不取丙，但可取丙")


@pytest.mark.parametrize("antecedent", ["未选乙时", "不选乙时"])
def test_same_claim_antecedent_and_consequence(antecedent):
    source = antecedent + "，甲取丙"
    fields = dict(conditions=[antecedent])
    assert not _negative(source, source)
    assert not _negative(source, "甲取丙", **fields)
    assert INVERSION in _negative(source, "甲不取丙", **fields)
    assert INVERSION in _negative(source, "甲取丙", sibling=antecedent)
    assert INVERSION in _negative(source, "甲取丙", sibling="甲不取丙", **fields)
    assert INVERSION in _negative(source, "甲取丙", sibling="甲取丁", **fields)
    assert INVERSION in _negative(source, "甲取丙", scope=antecedent)
    assert INVERSION in _negative(source + "。" + antecedent + "，甲取丁", "甲取丙", **fields)
    dual = antecedent + "，甲取丙。已选乙时，甲取丁"
    assert not _negative(dual, dual)
    two_line = antecedent + "，甲取丙\n已选乙时，甲取丁"
    item = _item(2, "NEGATION", "甲", 1, 2, start=1)
    assert INVERSION in _codes(
        (span("s", two_line), [_claim("甲取丙", 1, **fields), _claim("甲取丁", 2)], [item])
    )
    assert not _codes(
        (
            span("s", two_line),
            [_claim("甲取丙", 1, **fields), _claim("甲取丁", 2, conditions=["已选乙时"])],
            [item],
        )
    )


@pytest.mark.parametrize(
    "source,sibling",
    [("未选乙时，甲取丙。已选乙时，甲取丁", "甲取丁"), ("未选乙时，甲取丙", "甲取丙")],
)
def test_conditional_sibling_needs_its_own_qualification(source, sibling):
    assert INVERSION in _negative(source, "甲取丙", conditions=["未选乙时"], sibling=sibling)


@pytest.mark.parametrize(
    "source,positive",
    [
        ("甲取乙而非丙", "甲取丙"),
        ("甲取乙而不是丙", "甲取丙"),
        ("甲不能再次取乙", "甲再次取乙"),
        ("甲不能把乙移到丙", "甲把乙移到丙"),
        ("甲与乙不同", "甲和乙相同"),
        ("甲与乙不同", "乙与甲相同"),
        ("甲与乙不同", "甲与乙完全相同"),
    ],
)
def test_faithful_negative_cannot_hide_a_competing_positive(source, positive):
    assert INVERSION in _negative(source, source, sibling=positive)
    assert INVERSION in _negative(source, source + "，" + positive)


def test_explicit_comparison_requires_all_arguments():
    source = "甲与乙不同"
    assert not _negative(source, source)
    assert INVERSION in _negative(source, "甲与乙相同")
    assert INVERSION in _negative(source, source, sibling="甲与乙相同")
    assert INVERSION in _negative(source, "乙与甲不同")


@pytest.mark.parametrize(
    "left,right",
    [
        ("甲不能把乙移到丙", "甲不能将乙移到丙"),
        ("甲不是乙", "甲并非乙"),
        ("甲不代表乙", "甲并不代表乙"),
        ("甲不能再次取乙", "甲不能再取乙"),
        ("甲不把乙移到丙", "甲不将乙移到丙"),
        ("甲取乙而非丙", "甲取乙而不是丙"),
        ("甲不要用乙", "甲不要使用乙"),
    ],
)
def test_grammar_preserves_arguments(left, right):
    assert not _negative(left, right)
    assert not _negative(right, left)
    assert INVERSION in _negative(left, right.replace("乙", "丁"))


@pytest.mark.parametrize("summary", ["甲不宜取乙", "乙不得取甲", "甲不得不取乙"])
def test_modality_and_order(summary):
    assert INVERSION in _negative("甲不得取乙", summary)


PRED = "a = 7"
NOTE = "甲项(不取乙)"
ROW = f"| {PRED} | {NOTE} |"


@pytest.mark.parametrize("conditions", [["甲项，不取乙"], ["甲项", "不取乙"]])
def test_owned_typed_negative(conditions):
    assert not _negative(ROW, PRED, "不取乙", conditions=conditions)
    assert not _negative(ROW, PRED, "甲项", conditions=conditions)
    assert not _negative(ROW, PRED + "，甲项，不取乙", "不取乙")
    assert DRIFT in _negative(ROW, "a = 8", "不取乙", conditions=conditions)
    assert DRIFT in _negative(ROW, PRED, "不取乙", conditions=["甲项"])
    text = ROW + "\n| a = 8 | 丙项(不取丁) |"
    claims = [
        _claim(PRED, 1, conditions=["丙项，不取丁"]),
        _claim("a = 8", 2, conditions=conditions),
    ]
    assert DRIFT in _codes((span("s", text), claims, [_item(1, "NEGATION", "不取乙", 1, 2)]))


@pytest.mark.parametrize("mark", ["。", ".", ""])
@pytest.mark.parametrize("conditions", [[NOTE], [NOTE, PRED], [PRED, NOTE]])
def test_predicate_and_typed_note(mark, conditions):
    claim = _claim(PRED + mark, 1, conditions=conditions)
    assert not _codes((span("s", ROW), [claim], [_item(1, "FILTER", PRED)]))


@pytest.mark.parametrize(
    "summary,conditions",
    [
        (PRED + "。。", [NOTE]),
        (PRED + ".", [PRED]),
        (PRED, ["a > 7", NOTE]),
        (PRED, [PRED, NOTE, "b = 1"]),
        ("7 = a。", [PRED, NOTE]),
        ("a != 7。", [NOTE]),
    ],
)
def test_predicate_drift(summary, conditions):
    claim = _claim(summary, 1, conditions=conditions)
    assert DRIFT in _codes((span("s", ROW), [claim], [_item(1, "FILTER", PRED)]))


TABLE = "| 甲 | 乙 | 丙 | 丁 |\n|---|---|---|---|\n| ◇ | f(1) = 'A' | 4 | 20.0% |"
PROSE = "甲 ◇，乙 f(1) = 'A'，丙 4，丁 20.0%"


@pytest.mark.parametrize("before,after", [("\n", ""), ("", "\n"), (" \n\n", "\n \n")])
def test_blank_evidence_edges(before, after):
    source = span("s", before + TABLE + after)
    claim = _claim(PROSE, 3 + before.count("\n"))
    item = _item(source.end_line, "FACT", None, start=1)
    assert not _codes((source, [claim], [item]))


@pytest.mark.parametrize(
    "table,row",
    [(TABLE.replace("---", "--"), 4), ("```\n" + TABLE + "\n```", 5), (TABLE[:-1], 4)],
)
def test_invalid_table_edges(table, row):
    source = span("s", "\n" + table + "\n")
    item = _item(source.end_line, "FACT", None, start=1)
    assert DRIFT in _codes((source, [_claim(PROSE, row)], [item]))


def test_unfenced_table_at_same_coordinates():
    source = span("s", "\n\n" + TABLE + "\n\n")
    item = _item(source.end_line, "FACT", None, start=1)
    assert not _codes((source, [_claim(PROSE, 5)], [item]))


def test_partial_table():
    assert DRIFT in _codes(
        (span("s", TABLE), [_claim(PROSE, 3)], [_item(3, "FACT", None, start=2)])
    )


def test_adjacent_numeric_labels():
    def replay(summary):
        return _codes((span("s", TABLE), [_claim(summary, 3)], [_item(3, "FACT", None)]))

    compact = PROSE.replace("丁 ", "丁")
    assert not replay(compact)
    assert not replay(compact.replace("丙 ", "丙"))
    for value in ["丙04，丁20.0%", "丙4，丁20%", "丁20.0%"]:
        assert DRIFT in replay(compact.split("丙")[0] + value)


def _formula(source, summary):
    return _codes((span("s", source), [_claim(summary, 1)], [_item(1, "FORMULA", None)]))


def test_whole_approximation_code_span():
    source = "`7 - 4 ≈ 3`"
    assert not _formula(source, "7 - 4 ≈ 3")
    for candidate in ["7 - 4 = 3", "4 - 7 ≈ 3", "7 - 4 ≈ -3", "7 + 4 ≈ 3"]:
        assert DRIFT in _formula(source, candidate)
    assert DRIFT in _formula("`7 - 4` ≈ 3", "7 - 4 ≈ 3")


@pytest.mark.parametrize(
    "source",
    ["公式为甲加乙", "公式为甲项加乙值", "甲加乙等于丙", "甲加 乙", "甲 加乙", "甲项加乙值"],
)
def test_addition_preserved_in_context(source):
    assert DRIFT in _formula(source, source.replace("加", "与"))


def test_word_without_operands_is_not_arithmetic():
    assert not _formula("甲项加工乙项", "甲项工乙项")
    assert not _formula("甲项加乙丙项", "甲项乙丙项")
    assert not _formula("甲项 加乙 丙项", "甲项 乙 丙项")
    for source in [
        "7加4",
        "7减4",
        "甲加乙",
        "甲减乙",
        "甲项加乙项",
        "甲项加上乙项",
        "甲项减去乙项",
    ]:
        assert DRIFT in _formula(source, source.replace("加", "与").replace("减", "与"))
