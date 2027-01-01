"""Synthetic frozen statements for native projection."""

import pytest
from test_wave19g_native_projection import PAIR, build, claim

from semantica_agent.modules.distillation.native_plan import (
    NativePlan,
    PlanBlocker,
    _public_formula_annotations,
)
from semantica_agent.modules.distillation.sql_variant_plan import document_variants
from semantica_agent.modules.distillation.verified_variant_evidence import _formula_grounded

INVERSE = "col_a IN ('V1', 'V2')"
SQL = f"SUM(CASE WHEN NOT {INVERSE} THEN col_b ELSE 0 END)"
EXCLUSION = f"{INVERSE} 时不计入 col_b"


@pytest.mark.parametrize(
    "note",
    ["ELSE 0", "WHEN 条件未成立或为未知时，该行贡献为 0", "条件不为真时，该行对甲项的贡献为 0"],
)
def test_complement_and_complete_fallback(note):
    plan = build(sql=SQL, conditions=["NOT " + INVERSE], exceptions=[EXCLUSION, note])
    assert plan.docs and not plan.review_blockers
    assert plan.claims[0].statement.exceptions == [EXCLUSION, note]


@pytest.mark.parametrize("method", ["COUNT", "AVG"])
@pytest.mark.parametrize("note", ["FALSE OR UNKNOWN -> 该行贡献 0", EXCLUSION])
def test_non_additive_annotations_fail(method, note):
    rule = claim("formula", SQL.replace("SUM", method), 1, exceptions=[note, "ELSE 0"]).statement
    assert _public_formula_annotations(rule, admitted=True) is None


@pytest.mark.parametrize(
    "note",
    [
        EXCLUSION + ";",
        EXCLUSION.replace("col_b", "col_c"),
        "NOT " + EXCLUSION,
        EXCLUSION.replace(" 时", " /*x*/ 时"),
        "FALSE -> 0",
        "UNKNOWN -> 0",
    ],
)
def test_incomplete_or_changed_branch_fails(note):
    rule = claim("formula", SQL, 1, exceptions=[note, "ELSE 0"]).statement
    assert _public_formula_annotations(rule, admitted=True) is None


EQUATION = "指标甲 =\n SUM(\n col_b\n )\n范围：仅甲项\n区间：左闭右开"


def test_multiline_aggregate_with_independent_clauses():
    assert _formula_grounded("SUM(col_b)", EQUATION)
    assert not _formula_grounded("SUM(col_a)", EQUATION)
    assert not _formula_grounded("SUM(col_b)", EQUATION.replace("col_b", "t.col_b"))


@pytest.mark.parametrize("tail", ["+", "-", "*", "/", "AND", "OR", ")", "(", "\n+ SUM(col_a)"])
def test_equation_cannot_drop_continuation(tail):
    assert not _formula_grounded("SUM(col_b)", "指标甲 =\nSUM(col_b)\n\n" + tail)


ROW = "| col_a（属性甲）、col_b（属性乙） | 甲类 | 仅 col_b 为乙类 |"


def standalone(*claims):
    doc = "\n".join(c.statement.assertion for c in claims)
    plan = NativePlan({}, list(claims), True, document_texts={PAIR: doc})
    plan.build()
    return plan


@pytest.mark.parametrize("joint", [False, True])
def test_dictionary_preserves_exclusive_member(joint):
    def add(claims, lines):
        lines.append(ROW)
        claims.append(claim("definition", ROW, len(lines), target="集合甲"))

    plan = build(alter=add) if joint else standalone(claim("definition", ROW, 1, target="集合甲"))
    assert not plan.review_blockers and plan.claims[-1].destination == "rule"
    assert {"col_a", "col_b"} <= plan.restricted_identifiers
    text = str(plan.docs)
    assert "属性甲" in text and "仅 属性乙 为乙类" in text
    assert "col_a" not in text and "col_b" not in text


@pytest.mark.parametrize("damage", ["fingerprint", "label", "duplicate"])
def test_dictionary_fails_closed(damage):
    row = ROW.replace("属性乙", "属性甲") if damage == "duplicate" else ROW
    if damage == "label":
        row = row.replace("（属性乙）", "")
    peer = claim("definition", row, 1)
    if damage == "fingerprint":
        peer.sources[0].fingerprint = "a" * 64
    assert not standalone(peer).docs


def test_dimension_row_with_explanation():
    row = "| col_a | ✅ | GROUP BY | — |"
    plan = build(extra=row + " 可按属性甲分组。", raw=row)
    assert not plan.review_blockers and "可按属性甲分组" in str(plan.docs)
    assert "col_a" not in str(plan.docs)
    for extra in (" 可按属性乙分组。", " 仅限甲项。"):
        assert not build(extra=row + extra, raw=row).docs

    def add_exception(claims, lines):
        claims[-1] = claim(
            "definition",
            row,
            len(lines),
            applicable_scope=claims[-1].statement.applicable_scope,
            exceptions=["限制：—"],
        )

    assert not build(extra=row, alter=add_exception).docs


@pytest.mark.parametrize(
    "text",
    ["来源指纹：abcdef0123", "变体编号：甲一", "提取日期：2025年1月1日", "来源使用次数：123"],
)
def test_technical_identity_stays_private(text):
    assert not standalone(claim("definition", text, 1)).docs


def test_unique_definition_context_resolves_owner():
    first = claim("definition", "甲项定义", 1)
    second = claim("definition", "乙项定义", 2, object="乙项", applicable_scope="乙范围")
    third = claim("boundary", "仅限甲项", 3, applicable_scope="丙范围")
    plan = standalone(first, second, third)
    assert not plan.review_blockers
    rules = next(iter(plan.docs.values()))["annotations"]["semantica"]["rules"]
    owners = {r["description"]: r["concept_refs"] for r in rules}
    assert owners["仅限甲项"] == owners["甲项定义"] != owners["乙项定义"]


def test_competing_definition_owners_still_block():
    first = claim("definition", "甲项定义", 1)
    second = claim("definition", "乙项定义", 2, object="乙项", applicable_scope="乙范围")
    third = claim("boundary", "仅限甲项", 3, applicable_scope="乙范围")
    with pytest.raises(PlanBlocker) as exc:
        standalone(first, second, third)
    assert exc.value.code == "OWNER_AMBIGUOUS"


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("complete", [False, True])
def test_equation_requires_independent_constraint_coverage(complete, receipt):
    conditions = ["仅甲项", "左闭右开"] if complete else ["仅甲项"]
    items = [dict(candidate_id="f", formula="SUM(col_b)", formula_span=EQUATION)] if receipt else []
    parent = claim("formula", "SUM(col_b)", 1, raw=EQUATION, conditions=conditions, items=items)
    rejected = []
    variants, _ = document_variants([parent], EQUATION, {}, {}, rejected=rejected)
    assert bool(variants) == complete
    assert (parent in rejected) != complete


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("clause", ["条件", "过滤条件", "范围", "区间"])
def test_positive_equation_clause_cannot_be_an_exception(receipt, clause):
    text = f"指标甲 =\nSUM(\n  col_b\n)\n{clause}：仅甲项"
    items = [dict(candidate_id="f", formula="SUM(col_b)", formula_span=text)] if receipt else []
    parent = claim("formula", "SUM(col_b)", 1, raw=text, exceptions=["仅甲项"], items=items)
    rejected = []
    variants, _ = document_variants([parent], text, {}, {}, rejected=rejected)
    assert not variants and parent in rejected


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("quote", ["'", '"'])
def test_sql_literal_newline_is_not_a_space(receipt, quote):
    formula = f"COUNT(NULLIF(col_a, {quote}V1 V2{quote}))"
    text = "指标甲 =\n" + formula.replace("V1 V2", "V1\nV2")
    items = [dict(candidate_id="f", formula=formula, formula_span=text)] if receipt else []
    parent = claim("formula", formula, 1, raw=text, items=items)
    assert not _formula_grounded(formula, text)
    variants, _ = document_variants([parent], text, {}, {})
    assert not variants


def test_leading_scope_and_complete_table_formula_are_supported():
    assert _formula_grounded("SUM(col_b)", "范围：仅甲项\n指标甲 = SUM(col_b)",
                             qualifications={"仅甲项"})
    assert _formula_grounded("SUM(col_b)", "| SUM(col_b) |")


@pytest.mark.parametrize("receipt", [False, True])
@pytest.mark.parametrize("op", ["AND", "OR"])
def test_verified_clauses_can_surround_equation(receipt, op):
    predicate = f"col_a = 'V1' {op} col_b > 0"
    text = f"范围：仅甲项\n指标甲 = SUM(col_b)\n过滤条件：{predicate}"
    items = [dict(
        candidate_id="f", formula="SUM(col_b)", formula_span=text,
        filters=[dict(expression=predicate, source_span=predicate, kind="REQUIRED")],
    )] if receipt else []
    parent = claim(
        "formula", "SUM(col_b)", 1, raw=text, applicable_scope="仅甲项",
        conditions=[] if receipt else [predicate], items=items,
    )
    variants, _ = document_variants([parent], text, {}, {})
    assert variants
    if receipt:
        assert variants[0].evidence.required_filters == [predicate]


@pytest.mark.parametrize("text", [
    "| SUM(col_b) |\n+", "AND\n| SUM(col_b) |", "| SUM(col_b) |\n\nOR col_a",
    "范围：仅甲项\nSUM(col_b)\n过滤条件：col_a = 1 AND",
    "SUM(col_b)\n过滤条件：OR col_a = 1",
    "SUM(col_b)\n过滤条件：col_a = 1 OR col_b =",
    "SUM(\n范围：仅甲项\ncol_b)",
])
def test_broken_formula_or_predicate_continuation(text):
    assert not _formula_grounded("SUM(col_b)", text)


def test_verified_dictionary_rows_supply_distinct_labels():
    first = claim("definition", "| col_a | 属性甲 |", 1)
    second = claim("definition", "| col_b | 属性乙 |", 2)
    third = claim("definition", "| col_a、col_b | 甲类 | 仅 col_b 为乙类 |", 3)
    plan = standalone(first, second, third)
    assert not plan.review_blockers and "仅 属性乙 为乙类" in str(plan.docs)
    assert "col_a" not in str(plan.docs) and "col_b" not in str(plan.docs)
    conflict = claim("definition", "| col_a | 属性丙 |", 4)
    assert not standalone(first, second, third, conflict).docs


def test_dimension_without_variant_requires_same_owner_label():
    first = claim("definition", "| col_a | 属性甲 |", 1)
    row = "| col_a | ✅ | GROUP BY | — | 可按属性甲分组。"
    plan = standalone(first, claim("definition", row, 2))
    assert not plan.review_blockers and "可按属性甲分组" in str(plan.docs)
    assert "col_a" not in str(plan.docs) and not plan.physical
    other = claim("definition", row, 2, target="集合乙")
    assert standalone(first, other).review_blockers and not other.ref


def test_distinct_field_roles_survive_projection():
    row = "| col_a | 属性甲 | col_b | 属性乙 |"
    peer = claim("definition", row, 1, conditions=["仅 col_a"], exceptions=["除 col_b 外"])
    plan = standalone(peer)
    assert not plan.review_blockers
    text = str(plan.docs)
    assert "仅 属性甲" in text and "除 属性乙 外" in text
    assert "col_a" not in text and "col_b" not in text


@pytest.mark.parametrize("joint", [False, True])
def test_bare_member_requires_independent_label(joint):
    row = "| col_a（属性甲）、foo | 甲类 | 仅 foo 为乙类 |"
    plan = build(extra=row) if joint else standalone(claim("definition", row, 1))
    assert {"col_a", "foo"} <= plan.restricted_identifiers
    assert not plan.docs and plan.review_blockers


def test_bare_member_with_verified_label_is_replaced_everywhere():
    first = claim("definition", "| foo | 属性乙 |", 1)
    row = "| col_a（属性甲）、foo | 甲类 | 仅 foo 为乙类 |"
    plan = standalone(first, claim("definition", row, 2))
    assert "foo" in plan.restricted_identifiers
    assert "仅 属性乙 为乙类" in str(plan.docs) and "foo" not in str(plan.docs)


def test_explanation_cannot_supply_a_label():
    row = "| col_a、col_b | 甲类 | 仅 col_b（仅限乙项）为乙类 |"
    first = claim("definition", "| col_a | 属性甲 |", 1)
    assert not standalone(first, claim("definition", row, 2)).docs
    second = claim("definition", "| col_b | 属性乙 |", 2)
    plan = standalone(first, second, claim("definition", row, 3))
    assert "仅 属性乙（仅限乙项）为乙类" in str(plan.docs)


@pytest.mark.parametrize("row", [
    "| col_a | 属性甲 | col_a | 属性乙 |",
    "| col_a（属性甲） | 甲类 | 提取日期：昨日 |",
    "| col_a（属性甲） | 甲类 | 来源指纹：abcdef0123 |",
    "| col_a（属性甲） | 甲类 来源指纹：abcdef0123 |",
])
def test_invalid_dictionary_cell_blocks_projection(row):
    assert not standalone(claim("definition", row, 1)).docs
    assert not build(extra=row).docs


@pytest.mark.parametrize("key", ["conditions", "exceptions", "applicable_scope"])
def test_dictionary_metadata_in_annotations_blocks_projection(key):
    value = "提取日期：昨日"
    changes = {key: value if key == "applicable_scope" else [value]}
    assert not standalone(claim("definition", ROW, 1, **changes)).docs


def test_two_cell_qualification_appears_once():
    plan = standalone(claim("definition", "| col_a（限制甲） | 属性甲 |", 1))
    rules = next(iter(plan.docs.values()))["annotations"]["semantica"]["rules"]
    assert rules[0]["description"] == "属性甲（限制甲）"


def test_dimension_cannot_borrow_from_another_object():
    first = claim("definition", "| col_a | 属性甲 |", 1)
    row = "| col_a | ✅ | GROUP BY | — | 可按属性甲分组。"
    other = claim("definition", row, 2, object="乙项")
    assert standalone(first, other).review_blockers and not other.ref


def test_unique_contextual_owner_precedes_distinct_canonical_fallback():
    first = claim("definition", "甲项定义", 1, object="指标甲")
    second = claim("definition", "乙项定义", 2, object="乙项")
    third = claim("boundary", "仅限乙项", 3, object="乙项", applicable_scope="丙范围")
    plan = standalone(first, second, third)
    rules = next(iter(plan.docs.values()))["annotations"]["semantica"]["rules"]
    owners = {r["description"]: r["concept_refs"] for r in rules}
    assert owners["仅限乙项"] == owners["乙项定义"] != owners["甲项定义"]


def test_only_canonical_definition_can_break_a_context_tie_with_no_match():
    first = claim("definition", "甲项定义", 1, object="指标甲")
    second = claim("definition", "乙项定义", 2, object="乙项")
    third = claim("boundary", "仅限甲项", 3, applicable_scope="丙范围")
    plan = standalone(first, second, third)
    rules = next(iter(plan.docs.values()))["annotations"]["semantica"]["rules"]
    owners = {r["description"]: r["concept_refs"] for r in rules}
    assert owners["仅限甲项"] == owners["甲项定义"] != owners["乙项定义"]


def test_filter_clause_cannot_be_discharged_by_scope_only():
    text = "指标甲 =\nSUM(col_b)\n过滤条件：仅甲项"
    by_scope = claim("formula", "SUM(col_b)", 1, raw=text, applicable_scope="仅甲项")
    rejected = []
    variants, _ = document_variants([by_scope], text, {}, {}, rejected=rejected)
    assert not variants and by_scope in rejected
    by_cond = claim("formula", "SUM(col_b)", 1, raw=text, conditions=["仅甲项"])
    variants, _ = document_variants([by_cond], text, {}, {})
    assert variants


def test_multiline_arithmetic_and_equation_with_trailing_metadata_remain_grounded():
    assert _formula_grounded("SUM(col_a) - SUM(col_b)", "SUM(col_a)\n- SUM(col_b)")
    with_meta = "指标甲 = SUM(col_b)\n## 涉及表\n- hive.db_a.tbl_a\n## 粒度\n- col_k"
    assert _formula_grounded("SUM(col_b)", with_meta)
