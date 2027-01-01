"""Synthetic evidence checked through the Stage 2 binding entry point."""

from dataclasses import replace

import pytest
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation import semantic_wire as wire
from semantica_agent.modules.distillation.semantic_verify import BatchSemanticExtractV2
from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.grounding import structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def bind(source, claim, literal, kind="CONDITION", owner="甲", *, others=()):
    item = ObligationItem(
        id="o", source_span=source, kind=kind, value_or_operator=literal,
        polarity="REQUIRED", applies_to=owner,
    )
    evidence = ResolvedEvidence("s", "", 1, 1, None, None, source)
    return [d.code for d in validate_semantic_binding(item, [claim, *others], evidence)]


@pytest.mark.parametrize("kind", ["FILTER", "CONDITION"])
def test_two_cell_filter_preserves_alternatives_and_qualification(kind):
    options = "col_a / col_b / col_c"
    choice = "按条件选择其一"
    row = f"| {options} | {choice} |"
    claim = Claim("filter", row, (options, choice))
    assert not bind(row, claim, choice, kind)
    split = replace(claim, conditions=("col_a", "col_b", "col_c", choice))
    assert not bind(row, split, choice, kind)
    rendered = f"{options}，{choice}"
    assert not bind(row, Claim("filter", rendered, (rendered,)), choice, kind)
    assert bind(row, Claim("definition", choice, (choice,)), choice, kind)
    assert bind(row, replace(claim, conditions=(choice,)), None, kind)
    partial = row.replace("col_b", "col_b?")
    assert bind(partial, replace(claim, assertion=partial), choice, kind)
    for bad in (
        replace(claim, conditions=(choice,)),
        replace(claim, conditions=("col_a / col_c", choice)),
        replace(claim, conditions=("col_b / col_a / col_c", choice)),
        replace(claim, conditions=(choice, options)),
        replace(claim, assertion=f"{choice} | {options}"),
        replace(claim, assertion=row.replace("col_b", "col_d")),
        replace(claim, conditions=(options, "不" + choice)),
        replace(claim, exceptions=(choice,)),
    ):
        assert bind(row, bad, choice, kind)


@pytest.mark.parametrize(
    "source", ["当甲时，建议执行乙", "| 当甲时 | 建议执行乙 |", "若甲，建议执行乙"]
)
@pytest.mark.parametrize("typed", ["definition", "boundary"])
def test_action_is_bound_to_its_trigger(source, typed):
    trigger = "若甲" if source.startswith("若") else "当甲时"
    claim = Claim(typed, source, (trigger,))
    assert not bind(source, claim, trigger)
    assert not bind(source, claim, "建议执行乙")
    for bad in (
        replace(claim, conditions=()),
        replace(claim, conditions=("建议执行乙",)),
        replace(claim, conditions=("当甲时", "建议执行乙")),
        replace(claim, assertion="建议执行乙"),
        replace(claim, assertion=source.replace("甲", "丙")),
    ):
        assert bind(source, bad, "建议执行乙")


@pytest.mark.parametrize(("source", "conditions", "literal"), [
    ("| 建议执行乙 | 当甲时 |", ("建议执行乙",), "当甲时"),
    ("| 当甲时 | 若乙 |", ("当甲时",), "若乙"),
    ("| 甲 | 建议执行乙 |", ("甲",), "建议执行乙"),
    ("若甲，执行乙，若丙，执行丁", ("若甲",), "执行丁"),
    ("| 当甲时 | 执行乙 |", ("执行乙",), "当甲时"),
    ("当甲时，执行乙", (), "当甲时"),
    ("当甲时，执行乙", ("执行乙",), "当甲时"),
])
def test_condition_requires_unambiguous_structured_antecedent(source, conditions, literal):
    claim = Claim("boundary", source, conditions)
    assert bind(source, claim, literal) == ["CONDITION_OMISSION"]


@pytest.mark.parametrize("state", ["不可用", "缺失"])
def test_negative_trigger_preserves_positive_consequent(state):
    trigger = f"当组件{state}时"
    source = trigger + "，执行甲并记录乙"
    claim = Claim("boundary", source, (f"组件{state}",))
    assert not bind(source, claim, trigger)
    assert not bind(source, claim, "执行甲", "FACT")
    for bad in (
        replace(claim, assertion=source.replace(state, "可用")),
        replace(claim, scope="组件可用时"),
        replace(claim, scope="不执行甲"),
        replace(claim, conditions=("组件可用",)),
        replace(claim, assertion=source.replace("执行", "不执行")),
        replace(claim, assertion=source.replace("记录", "不记录")),
        replace(claim, assertion=source.split("并")[0]),
        replace(claim, exceptions=("记录乙",)),
    ):
        for literal, kind in [(trigger, "CONDITION"), ("执行甲", "FACT")]:
            assert bind(source, bad, literal, kind) == ["NEGATION_INVERSION"]


@pytest.mark.parametrize("literal", ["统一单位", "统一单位后才能相加"])
def test_normalization_condition_requires_grounded_owner(literal):
    source = "甲统一单位后才能相加"
    claim = Claim("boundary", source, ("统一单位",), target="甲")
    assert not bind(source, claim, literal, "UNIT", "甲的单位")
    for bad in (
        replace(claim, target="乙"),
        replace(claim, object_name="乙"),
        replace(claim, unit="U"),
        replace(claim, conditions=()),
        replace(claim, conditions=(), unit=literal),
        replace(claim, conditions=("相加",)),
        replace(claim, assertion="甲相加"),
        replace(claim, assertion="甲相加后统一单位"),
        replace(claim, exceptions=("统一单位",)),
    ):
        assert bind(source, bad, literal, "UNIT", "甲的单位")
    missing = replace(claim, conditions=(), unit=literal)
    assert bind(source, missing, literal, "UNIT", others=(missing,)) == ["FORMULA_OR_UNIT_DRIFT"]
    assert bind(source.replace("甲", "乙"), claim, literal, "UNIT", "甲的单位")


@pytest.mark.parametrize("source", ["聚合前须将甲转换为统一单位", "甲聚合前须转换为统一单位"])
def test_prerequisite_before_aggregation(source):
    action = "转换为统一单位"
    claim = Claim("boundary", source, (action,), target="甲")
    assert not bind(source, claim, action, "UNIT")
    assert bind(source, replace(claim, target="乙"), action, "UNIT", "乙")


@pytest.mark.parametrize(("clause", "action"), [
    ("甲统一单位后才能相加", "甲统一单位后才能相加"),
    ("聚合前须将甲转换为统一单位", "转换为统一单位"),
])
def test_normalization_and_scalar_have_separate_proofs(clause, action):
    source = clause + "；默认单位为 U。"
    claim = Claim("boundary", source, (action,), target="甲", unit="U")
    for literal in (action, "U"):
        assert not bind(source, claim, literal, "UNIT")
        for bad in (
            replace(claim, unit="V"),
            replace(claim, conditions=()),
            replace(claim, conditions=("聚合",)),
            replace(claim, target="乙", object_name="乙", conditions=()),
            replace(claim, target="乙", object_name="乙"),
        ):
            assert bind(source, bad, literal, "UNIT", bad.target) == ["FORMULA_OR_UNIT_DRIFT"]


def test_descriptive_unit_retains_exact_assignment_and_owner():
    source = "甲的默认单位为 U。"
    claim = Claim("definition", source, unit="默认单位为 U", target="甲")
    assert not bind(source, claim, "U", "UNIT")
    for bad in (
        replace(claim, target="乙"),
        replace(claim, unit="默认单位为 V"),
        replace(claim, unit="默认单位为 UU"),
        replace(claim, unit="默认单位为 U 或 V"),
        replace(claim, defaulted_fields=("unit",)),
    ):
        assert bind(source, bad, "U", "UNIT") == ["FORMULA_OR_UNIT_DRIFT"]


def test_materialized_aggregate_scope_survives_structured_grounding():
    scope, expr = "范围（仅甲）", "SUM(col_a)"
    source = f"{expr}；{scope}"
    span = frozen_source(source)
    rule = dict(
        target="甲", object="甲", business_domain="甲域", applicable_scope=scope,
        statement_type="formula", assertion=source, formula=expr,
    )
    extract = wire.Stage2ExtractWireV3(
        claims=[dict(source_id=span["id"], lines=[7, 7], rule=rule)]
    )
    payload = wire.normalize_extract(extract, wire.Stage2EvidenceIndex([span]))
    (item,) = BatchSemanticExtractV2.model_validate(payload).formulas_and_grains
    claim = Claim.from_rule(item.rule, defaulted_fields=item.defaulted_fields)
    assert claim.unit == "不适用" and "unit" in claim.defaulted_fields
    assert not bind(source, claim, scope, "SCOPE")
    assert not structured_defects(source, claim.text, allow_subset=True, raw_source=source)
    assert bind(source, replace(claim, unit="U"), scope, "SCOPE")
    assert bind(source, replace(claim, defaulted_fields=()), scope, "SCOPE")
    assert bind(source, replace(claim, formula="- " + expr), scope, "SCOPE")


@pytest.mark.parametrize(("expr", "mutation"), [
    ("SUM(col_a)", "- SUM(col_a)"),
    ("SUM(IF(col_a = '＞', col_b, col_c))", "SUM(IF(col_a = '>', col_b, col_c))"),
])
def test_aggregate_preserves_raw_operators_and_quoted_operands(expr, mutation):
    scope = "范围（仅甲）"
    source = f"{expr}；{scope}"
    claim = Claim("formula", source, formula=expr)
    assert not bind(source, claim, scope, "SCOPE")
    for bad in (
        replace(claim, formula=mutation),
        replace(claim, assertion=source.replace(expr, mutation)),
    ):
        assert bind(source, bad, scope, "SCOPE") == ["FORMULA_OR_UNIT_DRIFT"]


def test_scope_and_independently_grounded_aggregate():
    scope = "范围（仅甲）"
    expr = "SUM(col_a)"
    source = f"{expr}；{scope}"
    claim = Claim("formula", source, formula=expr)
    assert not bind(source, claim, scope, "SCOPE")
    assert not bind(source, replace(claim, assertion=scope), scope, "SCOPE")
    for bad in (
        replace(claim, formula="MAX(col_a)"),
        replace(claim, formula="SUM(col_b)"),
        replace(claim, formula="-SUM(col_a)"),
        replace(claim, formula=expr + " + F(col_b)"),
        replace(claim, assertion=source.replace(expr, "-" + expr)),
        replace(claim, assertion=scope + "；F(col_b)"),
        replace(claim, scope="F(col_a)"),
        replace(claim, assertion=source.replace("甲", "乙")),
    ):
        assert "FORMULA_OR_UNIT_DRIFT" in bind(source, bad, scope, "SCOPE")
    assert bind(scope, claim, scope, "SCOPE")


def test_contradictory_scope_division_and_semicolon_branches():
    # Contradictory scopes must reject across selection, trigger, and normalization rules.
    row = "| col_a / col_b / col_c | 按条件选择其一 |"
    assert bind(
        row,
        Claim("filter", row, ("col_a / col_b / col_c", "按条件选择其一"), scope="不按条件选择其一"),
        "按条件选择其一",
        "CONDITION",
    )
    trow = "| 当甲时 | 建议执行乙 |"
    assert bind(
        trow,
        Claim("boundary", trow, ("当甲时",), scope="不建议执行乙"),
        "建议执行乙",
        "CONDITION",
    )
    assert bind(
        "甲统一单位后才能相加",
        Claim("boundary", "甲统一单位后才能相加", ("统一单位",), target="甲", scope="不统一单位"),
        "统一单位",
        "UNIT",
    )
    # Arithmetic division inside a table trigger is not an alternative-selection list.
    div_row = "| 当 col_a / col_b > 0 时 | 建议执行丙 |"
    assert not bind(
        div_row,
        Claim("definition", div_row, ("当 col_a / col_b > 0 时",)),
        "建议执行丙",
        "CONDITION",
    )
    # Independent semicolon-separated conditional branches stay valid when both triggers survive.
    dual = "当甲时，执行乙；当丙时，执行丁"
    assert not bind(
        dual,
        Claim("boundary", dual, ("当甲时", "当丙时")),
        "当丙时",
        "CONDITION",
    )

