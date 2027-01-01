"""Synthetic Stage 1 replay through both independent inventories and quorum."""

import pytest
from test_stage1_wave_b import span
from test_wave16b_stage1_predicate_grounding import _claim, _codes, _item

from semantica_agent.semantic_audit.contracts import (
    SemanticAuditResponse,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.policy import evaluate_quorum

PRED = "col_a <= fn_x('Ab', 'cd')"
NOTE = "甲项(乙项)"
ROW = f"| {PRED} | {NOTE} |"
OTHER = "col_a >= fn_x('Ef', 'cd')"
NEXT = f"| {OTHER} | 丙项(丁项) |"
DRIFT = "FORMULA_OR_UNIT_DRIFT"


def _check(source, candidate, kind="FILTER", value="<=", **fields):
    return _codes((span("s", source), [_claim(candidate, 1, **fields)], [_item(1, kind, value)]))


@pytest.mark.parametrize("sep", ["；", ";", "：", ":", "，", ",", "、", "|", "—", " - ", " "])
@pytest.mark.parametrize("first", [True, False])
def test_owned_rendering(sep, first):
    candidate = sep.join((NOTE, PRED) if first else (PRED, NOTE))
    assert not _check(ROW, candidate)
    assert not _check(ROW, candidate, "BOUNDARY", PRED)


@pytest.mark.parametrize(
    "changed",
    [
        PRED.replace("<=", "<"),
        PRED.replace("<=", ">="),
        PRED.replace("Ab", "ab"),
        PRED.replace("cd", "ef"),
        PRED.replace("col_a", "col_b"),
        PRED.replace("fn_x", "fn_y"),
        PRED + " OR col_b",
        PRED + " AND col_b = 1",
        PRED.replace("Ab", "Ａb"),
    ],
)
def test_inline_mutation(changed):
    assert DRIFT in _check(ROW, f"{NOTE}：{changed}")
    codes = _check(ROW, f"{changed}：{NOTE}")
    assert DRIFT in codes or codes == {"CONDITION_OMISSION", "MISSING_OBLIGATION"}


@pytest.mark.parametrize("mode", ["inline", "typed", "predicate", "annotation", "split", "extra"])
def test_neighbor_ownership(mode):
    claims = [_claim(f"{NOTE}：{PRED}", 1), _claim(f"{OTHER}；丙项(丁项)", 2)]
    if mode == "typed":
        claims[0].update(claim=PRED, conditions=[NOTE])
        claims[1].update(claim=OTHER, conditions=["丙项(丁项)"])
    if mode == "predicate":
        claims[0]["claim"] = f"{NOTE}：{OTHER}"
    if mode == "annotation":
        claims[0]["claim"] = f"丙项(丁项)：{PRED}"
    if mode == "split":
        claims[0]["claim"] = PRED
        claims[1]["conditions"] = [NOTE]
    if mode == "extra":
        claims[1]["claim"] += " OR col_b"
    items = [_item(1, "FILTER", PRED, 1, 2), _item(2, "FILTER", OTHER, 1, 2)]
    codes = _codes((span("s", ROW + "\n" + NEXT), claims, items))
    assert not codes if mode in {"inline", "typed"} else DRIFT in codes


HEADER = "| 甲项 | 乙项 | 丙项 | 丁项 |\n|---|:---|---:|:---:|"
DATA = f"| col_b | {PRED} | -4甲 | 20.0% |"
TABLE = f"{HEADER}\n{DATA}"
LABELED = f"甲项：col_b；乙项：{PRED}，丙项：-4甲；丁项：20.0%"


def _table(text=TABLE, candidate=LABELED, end=28):
    return _codes(
        (span("s", text, 26), [_claim(candidate, 26, 28)], [_item(end, "FILTER", "<=", start=26)])
    )


@pytest.mark.parametrize("sep", ["；", ",", "|", " — ", " - ", "、"])
def test_complete_anchor(sep):
    assert not _table(candidate=LABELED.replace("；", sep))


@pytest.mark.parametrize(
    "old,new",
    [
        ("col_b", "col_c"),
        ("-4", "4"),
        ("-4", "-5"),
        ("4甲", "4乙"),
        ("20.0%", "20%"),
        ("20.0%", "20.0"),
        ("20.0%", "19.0%"),
        ("Ab", "ab"),
        ("<=", "<"),
        ("丁项", "甲项"),
    ],
)
def test_complete_anchor_cell_mutations(old, new):
    assert DRIFT in _table(candidate=LABELED.replace(old, new))


def test_annotation_first_with_complete_table_coordinates():
    table = f"| 甲 | 乙 |\n|---|---|\n{ROW}"
    claim = _claim(f"{NOTE}：{PRED}", 1, 3)
    assert not _codes((span("s", table), [claim], [_item(3, "FILTER", PRED, start=1)]))


def test_neighboring_labeled_rows():
    text = TABLE + "\n" + DATA.replace(PRED, OTHER)
    claims = [_claim(LABELED, 28), _claim(LABELED.replace(PRED, OTHER), 29)]
    items = [_item(28, "FILTER", PRED, 1, 2), _item(29, "FILTER", OTHER, 1, 2)]
    assert not _codes((span("s", text, 26), claims, items))
    claims[1]["claim"] = LABELED
    assert DRIFT in _codes((span("s", text, 26), claims, items))


@pytest.mark.parametrize("conditions", [["甲项", "col_b = 1"], ["乙项"], ["甲项", "OR col_b"]])
def test_typed_annotation_must_be_complete_and_exclusive(conditions):
    source = f"| {PRED} | 甲项 |"
    assert not _check(source, PRED, conditions=["甲项"])
    assert DRIFT in _check(source, PRED, conditions=conditions)


@pytest.mark.parametrize("predicate", [PRED + "。", PRED + ".", f"`{PRED}`", f"`{PRED}`。"])
def test_annotation_first_sentence(predicate):
    assert not _check(ROW, f"{NOTE}：{predicate}")


@pytest.mark.parametrize(
    "extra",
    [
        dict(conditions=["col_b = 1"]),
        dict(conditions=["col_b = 1"], scope="甲项"),
        dict(scope="col_b = 1"),
        dict(exceptions=["col_b = 1"]),
        dict(effective_from="2025-01-01"),
        dict(effective_to="2025-01-01"),
    ],
)
def test_extra_condition_cannot_extend_inline_rendering(extra):
    assert DRIFT in _check(ROW, f"{PRED}：{NOTE}", **extra)


@pytest.mark.parametrize(
    "prefix",
    ["| 甲 | 乙 |\n|---|--|", "| 甲 | 甲 |\n|---|---|", "| 甲 | 乙 |\n|---|---|---|"],
)
@pytest.mark.parametrize("claim_start,anchor_start", [(1, 1), (1, 3), (3, 1)])
def test_invalid_prefix(prefix, claim_start, anchor_start):
    claim = _claim(f"{PRED}：{NOTE}", claim_start, 3)
    item = _item(3, "FILTER", PRED, start=anchor_start)
    assert DRIFT in _codes((span("s", f"{prefix}\n{ROW}"), [claim], [item]))


@pytest.mark.parametrize("predicate", [PRED, PRED.replace("Ab", "ab")])
def test_boundary_cannot_borrow_next_row(predicate):
    claim = _claim(f"{predicate}：{NOTE}", 2)
    assert DRIFT in _codes((span("s", ROW + "\n" + NEXT), [claim], [_item(1, "BOUNDARY", PRED)]))


@pytest.mark.parametrize(
    "old,new", [("col_b", "col_z"), ("-4甲", "-4乙"), ("20.0%", "20%"), ("'Ab'", "'ab'")]
)
def test_boundary_cell_identity(old, new):
    item = _item(3, "BOUNDARY", PRED, start=1)
    assert DRIFT in _codes((span("s", TABLE), [_claim(LABELED.replace(old, new), 1, 3)], [item]))


@pytest.mark.parametrize("kind", ["BOUNDARY", "CONDITION", "FILTER", "FORMULA"])
@pytest.mark.parametrize("operand", ["col_a", "fn_x(col_a)"])
def test_unquoted_predicate(kind, operand):
    source = f"| {operand} <= 4 | {NOTE} |"
    candidate = f"{NOTE}：{operand} <= 4"
    assert not _check(source, candidate, kind)
    assert DRIFT in _check(source, candidate + " OR col_b", kind)


def test_complete_range_and_single_row_neighbors():
    table = f"| 甲 | 乙 |\n|---|---|\n{ROW}\n{NEXT}"
    claims = [_claim(f"{NOTE}：{PRED}", 1, 3), _claim(f"{OTHER}；丙项(丁项)", 4)]
    items = [_item(3, "FILTER", PRED, 1, 2, start=1), _item(4, "FILTER", OTHER, 1, 2)]
    assert not _codes((span("s", table), claims, items))


def test_multi_row_anchor_cannot_be_reduced_to_one_claim():
    text = TABLE + "\n| col_c | 甲项 | -4甲 | 20.0% |"
    case = span("s", text, 26), [_claim(LABELED, 28)], [_item(29, "FILTER", "<=", start=26)]
    assert DRIFT in _codes(case)


def test_ambiguous_or_invalid_anchor():
    assert DRIFT in _table(TABLE.replace(":---:", "--"))
    two = TABLE + "\n" + DATA.replace("col_b", "col_c")
    assert DRIFT in _table(two, end=29)
    assert DRIFT in _table(two, LABELED.replace("col_b", "col_c"))


@pytest.mark.parametrize(
    "source",
    [
        "甲项/乙项", "甲项A/甲项B", "甲项 / 乙项", "甲项/乙项/丙项", "分类A/分类B",
        "选项为 red / blue 两种", "可选甲项1/乙项2两种", "选项：甲项 / B", "甲项/乙项（x = 1）",
    ],
)
def test_enumeration(source):
    assert not _check(source, source.replace("/", "、"), "FORMULA", None)


@pytest.mark.parametrize(
    "source,changed",
    [
        ("a / b", "b / a"),
        ("fn(a) / b", "b / fn(a)"),
        ("甲项 / 乙项 > 0", "乙项 / 甲项 > 0"),
        ("甲项 / 乙项 < col_a", "乙项 / 甲项 < col_a"),
        ("甲项 / 乙项 > 0", "甲项 * 乙项 > 0"),
        ("甲项数/乙项", "乙项/甲项数"),
        ("甲项/乙项数", "甲项、乙项数"),
        ("100 / 乙项", "100、乙项"),
        ("甲项 / 100", "甲项、100"),
        ("比值为甲项/乙项", "比值为甲项、乙项"),
        ("甲项为 col_a / col_b", "甲项为 col_b / col_a"),
        ("甲项 / 乙项 + 1", "乙项 / 甲项 + 1"),
        ("甲项 / 乙项 × 100%", "甲项、乙项 × 100%"),
        ("col_a / col_b", "col_b / col_a"),
        ("100 / 20", "20 / 100"),
        ("metric_x = 甲项/乙项", "metric_x = 乙项/甲项"),
        ("metric_x = 甲项/乙项", "metric_x = 丙项/丁项"),
        ("甲项除以乙项", "乙项除以甲项"),
        ("col_a / col_b", "col_a * col_b"),
        ("col_a - col_b", "col_b - col_a"),
        ("甲项/乙项，a / b", "甲项/乙项，b / a"),
    ],
)
def test_arithmetic(source, changed):
    assert DRIFT in _check(source, changed, "FORMULA", None)


@pytest.mark.parametrize(
    "marker",
    [
        "没有",
        "别只",
        "并非",
        "不要",
        "不是",
        "无",
        "未",
        "不可",
        "不得",
        "不能",
        "不应",
        "勿",
        "莫要",
    ],
)
def test_verbatim_negative(marker):
    source = f"甲项{marker}纳入乙项"
    assert not _check(source, source, "NEGATION", "甲项")
    assert "NEGATION_INVERSION" in _check(source, "甲项纳入乙项", "NEGATION", "甲项")


@pytest.mark.parametrize(
    "candidate",
    [
        "甲项纳入乙项",
        "甲项纳入乙项，丙项不得纳入乙项",
        "丙项不得纳入乙项",
        "甲项不得纳入丙项",
        "甲项仅在丙项时不得纳入乙项",
        "甲项不得纳入乙项；甲项纳入乙项",
        "甲项不得只纳入乙项",
    ],
)
def test_changed_polarity_or_scope(candidate):
    assert "NEGATION_INVERSION" in _check("甲项不得纳入乙项", candidate, "NEGATION", "甲项")


def test_complete_negative_clause_with_a_separate_sibling():
    clause = "甲项没有乙项"
    source = f"丙项；{clause}"
    assert not _check(source, clause, "NEGATION", clause)
    assert "NEGATION_INVERSION" in _check(source, "丙项没有乙项", "NEGATION", clause)


@pytest.mark.parametrize("kind", ["NEGATION", "EXCEPTION"])
@pytest.mark.parametrize(
    "marker,candidate",
    [
        ("没有", "甲项纳入乙项，丙项没有纳入丁项"),
        ("不得", "甲项不得不纳入乙项"),
        ("不得", "甲项仅在丙项时不得纳入乙项"),
        ("不得", "甲项不得纳入乙项；甲项纳入乙项"),
    ],
)
def test_table_polarity(kind, marker, candidate):
    source = f"| 甲项{marker}纳入乙项 | 丙项 |"
    assert "NEGATION_INVERSION" in _check(source, candidate, kind, "甲项")


@pytest.mark.parametrize("kind", ["NEGATION", "EXCEPTION"])
@pytest.mark.parametrize(
    "marker,literal", [("不得", "甲项"), ("莫要", "甲项莫要纳入乙项"), ("莫要", "甲项")]
)
def test_standalone_negative(kind, marker, literal):
    clause = f"甲项{marker}纳入乙项"
    assert not _check(f"丙项；{clause}", clause, kind, literal)


@pytest.mark.parametrize("kind", ["NEGATION", "EXCEPTION"])
def test_grounded_negative_scope_and_paraphrase(kind):
    source = "仅丙项时甲项不得纳入乙项"
    assert not _check(source, source, kind, "甲项", scope="仅丙项时")
    assert not _check("甲项不得纳入乙项", "甲项不能纳入乙项", kind, "甲项")
    assert not _check("甲项不得纳入乙项", "禁止将甲项纳入乙项", kind, "甲项")
    assert not _check("甲项不得纳入乙项", "甲项不能计入乙项", kind, "甲项")


def test_changed_scope_field():
    source = "甲项不要纳入乙项"
    assert "NEGATION_INVERSION" in _check(source, source, "NEGATION", source, scope="仅丙项")


def test_positive_substring_is_a_competing_assertion():
    source = "不得纳入甲项"
    claims = [_claim(source, 1), _claim("纳入甲项", 1)]
    codes = _codes((span("s", source), claims, [_item(1, "NEGATION", source, 1, 2)]))
    assert "NEGATION_INVERSION" in codes


def test_competing_sibling():
    source = "甲项没有乙项"
    for sibling in ["甲项有乙项", "丙项没有乙项"]:
        claims = [
            _claim(source if sibling.startswith("甲") else "甲项有乙项", 1),
            _claim(sibling, 1),
        ]
        codes = _codes((span("s", source), claims, [_item(1, "NEGATION", source, 1, 2)]))
        assert "NEGATION_INVERSION" in codes


def test_unresolved_still_vetoes():
    assert "UNRESOLVED_REFERENCE" in _check(ROW, f"{PRED}：{NOTE}", unresolved=["甲项"])


@pytest.mark.parametrize("change", ["-5", "5", "-4.0", "+4"])
def test_signed_argument_identity(change):
    pred = "col_a <= fn_x('Ab', -4)"
    source = f"| {pred} | 甲项 |"
    assert not _check(source, f"甲项：{pred}")
    assert DRIFT in _check(source, "甲项：" + pred.replace("-4", change))


@pytest.mark.parametrize("status", ["FAIL_BLOCKING", "INCOMPLETE", "missing_inventory"])
def test_quorum_still_blocks(status):
    rules = "col_a >= 1 → 甲项；col_a >= 2 → 乙项"
    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[dict(id="o", kind="CONDITION", polarity="REQUIRED", source_span=rules)],
    )
    roles = ("verifier_1", "verifier_2")
    verdict = dict(
        source_id="s",
        verdict="PASS",
        dispositions=[dict(obligation_id="o", disposition="COVERED", claim_ids=["m1"])],
    )
    votes = {role: SemanticAuditResponse(verdicts=[verdict]) for role in roles}
    inventories = {role: [inventory] for role in roles}
    if status == "missing_inventory":
        inventories.pop(roles[1])
    else:
        votes[roles[1]] = SemanticAuditResponse(verdicts=[dict(source_id="s", verdict=status)])
    decision = evaluate_quorum(
        ["s"], votes, required_verifiers=roles, inventories_by_verifier=inventories
    )
    assert decision.blocking_source_ids == {"s"}


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("甲项 / 乙项 != 0", "乙项 / 甲项 != 0"),
        ("甲项 / 乙项 ≠ 0", "乙项 / 甲项 ≠ 0"),
        ("甲项 / 乙项 乘以 100%", "乙项 / 甲项 乘以 100%"),
        ("甲项 / 乙项 / 丙项 > 0", "丁项 / 乙项 / 丙项 > 0"),
    ],
)
def test_chained_and_inequality_division_still_rejects(source, candidate):
    assert DRIFT in _check(source, candidate, "FORMULA", None)


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("选项为 red / blue 共两种", "选项为 red、blue 共两种"),
        ("选项：red / blue / green 三种", "选项：red、blue、green 三种"),
        ("选项为 red / blue 二选一", "选项为 red、blue 二选一"),
    ],
)
def test_ascii_choice_enumerations_avoid_arithmetic_drift(source, candidate):
    assert not _check(source, candidate, "FORMULA", None)


def test_linked_non_owning_claim_executable_exception_blocks():
    codes = _codes(
        (
            span("s", ROW + "\n丙项"),
            [_claim(f"{PRED}：{NOTE}", 1), _claim("丙项", 2, exceptions=["col_b = 1"])],
            [_item(1, "FILTER", PRED, 1, 2)],
        )
    )
    assert DRIFT in codes


@pytest.mark.parametrize("kind", ["FILTER", "BOUNDARY"])
def test_reversed_malformed_table_prefix_blocks(kind):
    text = f"| 甲 | 乙 |\n|---|--|\n| {NOTE} | {PRED} |"
    codes = _codes(
        (span("s", text), [_claim(f"{NOTE}：{PRED}", 3)], [_item(3, kind, PRED, start=1)])
    )
    assert DRIFT in codes


@pytest.mark.parametrize("kind", ["NEGATION", "EXCEPTION"])
@pytest.mark.parametrize(
    "candidate",
    [
        "甲项纳入乙项但没有纳入丁项",
        "甲项纳入乙项且丙项没有纳入丁项",
        "乙项没有纳入甲项",
        "甲项在丙项时没有纳入乙项",
    ],
)
def test_conjunction_swapped_and_scoped_negation_rejects(kind, candidate):
    source = "| 甲项没有纳入乙项 | 丙项 |"
    assert "NEGATION_INVERSION" in _check(source, candidate, kind, "甲项")


def test_positive_sibling_cannot_satisfy_negative_obligation():
    assert "NEGATION_INVERSION" in _check(
        "甲项不得纳入乙项；甲项纳入丙项", "甲项纳入丙项", "NEGATION", "甲项"
    )


@pytest.mark.parametrize("kind", ["NEGATION", "EXCEPTION"])
def test_comma_separated_verbatim_negative_survives(kind):
    assert not _check("丙项可纳入丁项，甲项不得纳入乙项", "甲项不得纳入乙项", kind, "甲项")


def test_executable_subtraction_quoted_ident_and_left_quoted_literal():
    assert DRIFT in _check(
        "| col_a = 'Ab' AND col_b < 30 | 3 |", "col_a = 'Ab' AND col_b < 30 - 3", "FILTER", "<"
    )
    assert DRIFT in _check(
        '| col_a = \'Ab\' AND "a b" <= 4 | 甲项(乙项) |',
        '甲项(乙项)：col_a = \'Ab\' AND "a  b" <= 4',
        "FILTER",
        "col_a",
    )
    assert DRIFT in _check(
        "| 'Ab' = col_a | 甲项(乙项) |", "甲项(乙项)：'ab' = col_a", "BOUNDARY", "'Ab' = col_a"
    )


def test_numeric_neighboring_claims_linked_together_pass():
    r1 = "| col_a <= 4 | 甲项 |"
    r2 = "| col_a >= 5 | 乙项 |"
    text = f"| 条件 | 说明 |\n|---|---|\n{r1}\n{r2}"
    c1 = _claim("col_a <= 4：甲项", 1, 3)
    c2 = _claim("col_a >= 5：乙项", 4)
    items = [
        _item(3, "FILTER", "col_a <= 4", 1, 2, start=1),
        _item(4, "FILTER", "col_a >= 5", 1, 2),
    ]
    assert not _codes((span("s", text), [c1, c2], items))


def test_annotation_first_preserves_embedded_backtick_identifier():
    source = "| col_a <= `col_b` | 甲项(乙项) |"
    assert not _check(source, "甲项(乙项)：col_a <= `col_b`")
    assert not _check(source, "col_a <= `col_b`：甲项(乙项)")
