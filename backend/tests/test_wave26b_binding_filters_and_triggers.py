"""Synthetic Wave 26-B binding and grounding regressions."""

from dataclasses import replace

import pytest
from test_wave22b_grounding_binding import check, item

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.grounding import structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence

PREDICATE = "col_t <= f('X', '%Y-%m-%d')"
NOTE = "筛选甲(值仅示例)"
ROW = f"| {PREDICATE} | {NOTE} |"
FILTER = Claim("filter", ROW, (PREDICATE, NOTE), scope="口径变体：指标甲", target="指标甲")


@pytest.mark.parametrize("kind", ["FACT", "CLASSIFICATION"])
@pytest.mark.parametrize("literal", [NOTE, "值仅示例"])
def test_annotation_requires_the_complete_row_and_matching_target(kind, literal):
    obligation = item(ROW, kind, literal)
    for scope in ("口径变体：指标甲", "指标变体: 指标甲", "指标：指标甲", "主题：指标甲",
                  "", "全局", "全部", "不适用", "标题甲"):
        claim = replace(FILTER, scope=scope, conditions=(PREDICATE, literal))
        assert not check(ROW, claim, obligation), scope
        assert not structured_defects(literal, claim.text, raw_source=ROW, claims=[claim])
    for scope, target in (("口径变体：指标乙", "指标甲"), (FILTER.scope, ""),
                          ("仅限：指标甲", "指标甲"), ("排除：指标甲", "指标甲"),
                          ("主题：仅限甲", "仅限甲")):
        assert check(ROW, replace(FILTER, scope=scope, target=target), obligation)
    for other in (PREDICATE.replace("<=", ">="), PREDICATE.replace("%m", "%d"),
                  PREDICATE.replace("col_t", "col_z"), PREDICATE + " AND col_z = 1"):
        bad = replace(FILTER, assertion=ROW.replace(PREDICATE, other), conditions=(other, NOTE))
        assert check(ROW, bad, obligation)
        assert structured_defects(literal, bad.text, raw_source=ROW, claims=[bad])
    opposite = item(ROW, kind, literal, polarity="EXCLUDED")
    assert check(ROW, FILTER, obligation, companion=(opposite,)) == ["EXCEPTION_OMISSION"]
    assert check(ROW, FILTER, obligation, same=(opposite,)) == ["EXCEPTION_OMISSION"]


def grounding_codes(source, literal, claim, candidate=None):
    return [d.code for d in structured_defects(
        literal, claim.text if candidate is None else candidate, raw_source=source, claims=[claim]
    )]


@pytest.mark.parametrize("kind", ["FACT", "CLASSIFICATION"])
@pytest.mark.parametrize("literal,other", [(NOTE, "值仅示例"), ("值仅示例", NOTE)])
def test_annotation_owner_and_polarity_follow_the_verified_cell(kind, literal, other):
    required = item(ROW, kind, literal)
    redirected = replace(FILTER, scope="主题：指标乙", target="指标乙")
    assert check(ROW, redirected, required) == ["FORMULA_OR_UNIT_DRIFT"]
    assert check(ROW, redirected, item(ROW, kind, literal, owner="指标乙")) == []
    excluded = item(ROW, kind, other, polarity="EXCLUDED")
    assert check(ROW, FILTER, required, same=(excluded,)) == ["EXCEPTION_OMISSION"]
    assert check(ROW, FILTER, required, companion=(excluded,)) == ["EXCEPTION_OMISSION"]
    for change in ({"applies_to": "指标乙"}, {"source_span": ROW + " "},
                   {"value_or_operator": "示例"}):
        peer = excluded.model_copy(update=change)
        assert check(ROW, FILTER, required, same=(peer,)) == []


@pytest.mark.parametrize("changes", [
    dict(formula="col_z > f('X', '%Y-%m-%d')"), dict(exceptions=(PREDICATE,)),
    dict(filters=(PREDICATE,)), dict(interval=("1", None)),
    dict(conditions=(*FILTER.conditions, PREDICATE)), dict(scope=PREDICATE),
    dict(unit=PREDICATE), dict(formula="g(col_z)"),
])
def test_grounding_exempts_only_the_predicate_and_its_condition(changes):
    assert grounding_codes(ROW, NOTE, FILTER) == []
    assert grounding_codes(ROW, NOTE, replace(FILTER, **changes)) == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("field", ["formula", "scope"])
def test_standalone_annotation_rejects_additional_executable_calls(field):
    claim = Claim("filter", NOTE)
    assert grounding_codes(NOTE, NOTE, claim) == []
    bad = replace(claim, **{field: "g(col_z)"})
    assert grounding_codes(NOTE, NOTE, bad) == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("candidate", [FILTER.text.replace("<=", ">=", 1),
                                       FILTER.text.replace("<=", ">="), FILTER.text + "\ng(col_z)"])
def test_grounding_checks_the_actual_candidate(candidate):
    assert grounding_codes(ROW, NOTE, FILTER, candidate) == ["FORMULA_OR_UNIT_DRIFT"]


@pytest.mark.parametrize("kind", ["FACT", "CLASSIFICATION"])
@pytest.mark.parametrize("predicate", ["col_a = 'X'", "f(col_a) > 1"])
def test_annotation_percentage_is_exact(kind, predicate):
    source = f"| {predicate} | 筛选甲(≥90%) |"
    claim = replace(FILTER, assertion=source, conditions=(predicate, "≥90%"))
    obligation = item(source, kind, "≥90%")
    assert check(source, claim, obligation) == []
    assert grounding_codes(source, "≥90%", claim) == []
    for pred, note in ((predicate, ">90%"), (predicate, "≥91%"),
                       (predicate.replace("col_a", "col_z"), "≥90%")):
        bad = replace(claim, assertion=f"| {pred} | 筛选甲({note}) |", conditions=(pred, note))
        assert check(source, bad, obligation) == ["FORMULA_OR_UNIT_DRIFT"]
        assert grounding_codes(source, "≥90%", bad) == ["FORMULA_OR_UNIT_DRIFT"]


BULLETS = "- 维度甲：`col_a`。\n- 维度乙：`col_b`。"
CONDITIONS = ("维度甲：`col_a`（可选）", "维度乙：`col_b`(可选)")
OPTIONAL = Claim("filter", BULLETS, CONDITIONS, scope="可选筛选条件")


@pytest.mark.parametrize("kind", ["FILTER", "CONDITION"])
@pytest.mark.parametrize("statement", ["filter", "definition", "boundary"])
@pytest.mark.parametrize("prefix", ["- ", "* ", "1. ", "1) ", "1、 "])
def test_optional_bullets_bind_only_the_owning_line(kind, statement, prefix):
    source = BULLETS.replace("- ", prefix, 1).replace("- ", prefix.replace("1", "2"))
    for scope in ("可选筛选条件", "可选过滤条件", "可选筛选", "可选条件"):
        claim = replace(OPTIONAL, assertion=source, statement_type=statement, scope=scope)
        for line, literal in zip(source.splitlines(), ("col_a", "col_b"), strict=True):
            for span in (line, source):
                assert not check(span, claim, item(span, kind, literal, polarity="OPTIONAL"))
        assert claim.assertion == source and claim.conditions == CONDITIONS


@pytest.mark.parametrize("span", [BULLETS, BULLETS.splitlines()[0]])
def test_optional_bullets_fail_closed(span):
    obligation = item(span, "FILTER", "col_a", polarity="OPTIONAL")
    for polarity in ("REQUIRED", "EXCLUDED"):
        assert check(span, OPTIONAL, item(span, "FILTER", "col_a", polarity=polarity))
    for changes in (
        dict(conditions=CONDITIONS[:1]), dict(conditions=CONDITIONS[::-1]),
        dict(conditions=(CONDITIONS[0].replace("col_a", "col_z"), CONDITIONS[1])),
        dict(conditions=(*CONDITIONS, "条件丙")), dict(scope="全局"), dict(scope="仅限甲"),
        dict(formula="col_a"), dict(exceptions=("例外甲",)), dict(filters=("col_a",)),
        dict(interval=("1", None)), dict(unit="单位甲"), dict(statement_type="rule"),
        dict(assertion=BULLETS.replace("维度甲", "维度丙")),
        dict(assertion=BULLETS.replace("- ", "* ")),
        dict(assertion=BULLETS + "\n" + BULLETS.splitlines()[0],
             conditions=(*CONDITIONS, CONDITIONS[0])),
    ):
        assert check(span, replace(OPTIONAL, **changes), obligation), changes
    evidence = ResolvedEvidence("s", "", 1, 1, None, None, span)
    assert validate_semantic_binding(obligation, [OPTIONAL, OPTIONAL], evidence)


@pytest.mark.parametrize("prefix", ["- ", "1、 "])
def test_optional_inventory_checks_unmasked_markers_and_exact_literals(prefix):
    source = BULLETS.replace("- ", prefix)
    claim = replace(OPTIONAL, assertion=source)
    line = source.splitlines()[0]
    for span in (source, line):
        obligation = item(span, "CONDITION", line, polarity="OPTIONAL")
        assert not check(span, claim, obligation)
        assert check(span, claim, item(span, "CONDITION", "col_z", polarity="OPTIONAL"))
        assert check(span, claim, item(span, "CONDITION", line, polarity="REQUIRED"))
        assert check(span, replace(claim, scope="全局"), obligation)
        assert check(span, replace(claim, conditions=CONDITIONS[:1]), obligation)
        assert check(span, replace(claim, conditions=CONDITIONS[::-1]), obligation)
        plain = replace(claim, conditions=("维度甲：`col_a`。", "维度乙：`col_b`."))
        assert not check(span, plain, obligation)
        assert check(span, replace(plain, conditions=plain.conditions[::-1]), obligation)


def binding_codes(obligation, *claims, offset=0):
    evidence = ResolvedEvidence("s", "", 1, 1, offset, None, obligation.source_span)
    return [d.code for d in validate_semantic_binding(obligation, claims, evidence)]


@pytest.mark.parametrize("kind", ["FILTER", "CONDITION"])
@pytest.mark.parametrize("span", [BULLETS, BULLETS.splitlines()[0]])
def test_optional_shape_cannot_fall_back_to_generic_binding(kind, span):
    obligation = item(span, kind, "col_a", polarity="OPTIONAL")
    assert binding_codes(obligation, OPTIONAL) == []
    assert binding_codes(obligation, OPTIONAL, offset=3) == ["CONDITION_OMISSION"]
    for conditions in ((), ("维度乙：`col_b`", "维度甲：`col_a`")):
        bad = replace(OPTIONAL, scope="全局", conditions=conditions)
        assert check(span, bad, obligation) == ["CONDITION_OMISSION"]


@pytest.mark.parametrize("sibling", [
    "col_a != 1", "col_a = 2", "col_b = col_a", "未使用 col_b", "col_b 不低于 2",
    *(word + "使用 col_b" for word in ("必须", "不得", "禁止", "不可", "排除", "除外")),
])
@pytest.mark.parametrize("full", [True, False])
def test_optional_siblings_must_be_independent(sibling, full):
    for other, expected in (("col_b = 2", []), (sibling, ["CONDITION_OMISSION"])):
        source = f"- col_a = 1\n- {other}"
        claim = replace(OPTIONAL, assertion=source, conditions=("col_a = 1", other))
        span = source if full else source.splitlines()[0]
        obligation = item(span, "FILTER", "col_a = 1", polarity="OPTIONAL")
        assert check(span, claim, obligation) == expected


@pytest.mark.parametrize("second,expected", [("col_b", []), ("col_a", ["CONDITION_OMISSION"])])
def test_optional_predicates_compare_operands_inside_calls(second, expected):
    conditions = ("f(col_a) > 1", f"f({second}) > 2")
    source = "\n".join(f"- {value}" for value in conditions)
    claim = replace(OPTIONAL, assertion=source, conditions=conditions)
    obligation = item(source, "FILTER", "col_a", polarity="OPTIONAL")
    assert check(source, claim, obligation) == expected


@pytest.mark.parametrize("first,second,literal", [
    ("项甲", "项甲（可选）", "1. 项甲"),
    ("col_a", "col_a", "col_a"), ("col_a", "col_a。", "1. col_a"),
    ("col_alpha", "col_b", "col_a"), ("col_a", "col_b", None),
])
@pytest.mark.parametrize("full", [True, False])
def test_optional_owner_requires_unique_complete_identifier(first, second, literal, full):
    source = f"1. {first}\n2. {second}"
    span = source if full else source.splitlines()[0]
    claim = replace(OPTIONAL, assertion=source, conditions=(first, second))
    obligation = item(span, "CONDITION", literal, polarity="OPTIONAL")
    assert check(span, claim, obligation) == ["CONDITION_OMISSION"]


def test_complete_span_requires_verbatim_siblings():
    section = "## 可选筛选条件\n" + BULLETS
    assert not check(section, OPTIONAL, item(section, "FILTER", "col_a", polarity="OPTIONAL"))
    obligation = item(BULLETS, "FILTER", "col_a", polarity="OPTIONAL")
    changed = replace(
        OPTIONAL, assertion=BULLETS.replace("col_b", "col_z"),
        conditions=(CONDITIONS[0], CONDITIONS[1].replace("col_b", "col_z")),
    )
    assert check(BULLETS, changed, obligation)
    assert check(BULLETS, OPTIONAL, item(BULLETS, "FILTER", "维度", polarity="OPTIONAL"))


TRIGGER = "任一项不可用时"
RESULT = "必须列出项甲并使用名称乙"
RULE = f"{TRIGGER}，{RESULT}。"
ACTIONS = ("必须列出项甲", "必须使用名称乙")
EXCEPTION = Claim("exception", RULE, (TRIGGER,), ACTIONS, scope="规则甲")


@pytest.mark.parametrize("prefix", ["", "1. ", "2) ", "3、 ", "- ", "* ", "+ "])
@pytest.mark.parametrize("statement", ["exception", "boundary"])
def test_shared_trigger_keeps_both_mandatory_actions(prefix, statement):
    source = prefix + RULE
    for assertion in (RULE, source):
        claim = replace(EXCEPTION, assertion=assertion, statement_type=statement)
        obligation = item(source, "EXCEPTION", RESULT, polarity="EXCLUDED")
        assert not check(source, claim, obligation)
        repeated = replace(claim, exceptions=tuple(f"{TRIGGER}，{a}" for a in ACTIONS))
        assert not check(source, repeated, obligation)
        assert not check(source, claim, item(source, "CONDITION", TRIGGER))


@pytest.mark.parametrize("prefix", ["", "1. "])
def test_shared_trigger_requires_exact_local_inventory(prefix):
    source = prefix + RULE
    obligation = item(source, "EXCEPTION", RESULT, polarity="EXCLUDED")
    for changes in (
        dict(exceptions=ACTIONS[::-1]), dict(exceptions=ACTIONS[:1]),
        dict(exceptions=("列出项甲", ACTIONS[1])), dict(exceptions=(ACTIONS[0], "使用名称乙")),
        dict(conditions=("项乙不可用时",)), dict(assertion=RULE.replace("任一项", "项乙")),
        dict(assertion=RULE.replace("名称乙", "名称丙")), dict(conditions=(TRIGGER, "条件乙")),
        dict(filters=("col_a = 1",)), dict(formula="col_a"),
        *(dict(scope=s) for s in ("全局", "全部", "不限", "限区域甲", "对象甲符合条件乙")),
    ):
        assert check(source, replace(EXCEPTION, **changes), obligation), changes


@pytest.mark.parametrize("modality", ["必须", "不得", "禁止", "不可"])
@pytest.mark.parametrize("parts", [("列出项甲", "使用名称乙"), ("使用名称乙", "列出项甲")])
@pytest.mark.parametrize("statement", ["exception", "boundary"])
def test_coordinated_actions_preserve_order_and_each_modality(modality, parts, statement):
    result = modality + "并".join(parts)
    source = RULE.replace(RESULT, result)
    actions = tuple(modality + part for part in parts)
    claim = replace(EXCEPTION, statement_type=statement, assertion=source, exceptions=actions)
    opposite = "不得" if modality == "必须" else "必须"
    for obligation, code in (
        (item(source, "EXCEPTION", result, polarity="EXCLUDED"), "EXCEPTION_OMISSION"),
        (item(source, "CONDITION", TRIGGER), "CONDITION_OMISSION"),
    ):
        assert check(source, claim, obligation) == []
        repeated = replace(claim, exceptions=tuple(f"{TRIGGER}，{a}" for a in actions))
        assert check(source, repeated, obligation) == []
        for bad in (actions[::-1], actions[:1], actions[1:], (actions[0], opposite + parts[1]),
                    tuple(opposite + part for part in parts), repeated.exceptions[::-1]):
            assert check(source, replace(claim, exceptions=bad), obligation) == [code]


@pytest.mark.parametrize("kind,code", [("EXCEPTION", "EXCEPTION_OMISSION"),
                                       ("CONDITION", "CONDITION_OMISSION")])
@pytest.mark.parametrize("prefix", ["", "1、 ", "1. ", "- "])
def test_prefixed_trigger_needs_line_start_and_one_owner(kind, code, prefix):
    trigger = "当甲不满足时"
    rule = RULE.replace(TRIGGER, trigger)
    source = prefix + rule
    obligation = (item(source, kind, RESULT, polarity="EXCLUDED") if kind == "EXCEPTION"
                  else item(source, kind, trigger))
    for assertion in (rule, source):
        claim = replace(EXCEPTION, assertion=assertion, conditions=(trigger,), target="指标甲")
        assert binding_codes(obligation, claim) == []
        assert binding_codes(obligation, claim, offset=2) == ([code] if prefix else [])
        if prefix:
            nested = obligation.model_copy(update={"source_span": prefix + source})
            assert binding_codes(nested, claim) == [code]
        assert binding_codes(obligation, replace(claim, exceptions=ACTIONS[::-1])) == [code]
        other = replace(claim, target="指标乙")
        assert binding_codes(obligation, other) == [code]
        assert binding_codes(obligation, claim, other) == [code]
        unowned = obligation.model_copy(update={"applies_to": ""})
        assert binding_codes(unowned, claim, other) == [code]


@pytest.mark.parametrize("first,second", [
    ("记录", "发请求"), ("合", "记录"), ("执行合", "记录"), ("使用名称乙", "列项甲"),
])
def test_shared_trigger_does_not_split_compounds(first, second):
    result = f"必须{first}并{second}"
    source = RULE.replace(RESULT, result)
    claim = replace(EXCEPTION, assertion=source, exceptions=(f"必须{first}", f"必须{second}"))
    obligation = item(source, "EXCEPTION", result, polarity="EXCLUDED")
    assert check(source, claim, obligation) == ["EXCEPTION_OMISSION"]


def test_round2_indented_bullets_qualified_in_conflict_mixed_literal_and_nonneg_trigger():
    # Indented optional bullets cannot bypass inventory validation.
    indented = "  - 维度甲：`col_a`。\n  - 维度乙：`col_b`。"
    bad_indented = replace(OPTIONAL, assertion=indented, scope="全局", conditions=())
    ob_indented = item(indented, "FILTER", "col_a", polarity="OPTIONAL")
    assert check(indented, bad_indented, ob_indented) == ["CONDITION_OMISSION"]
    # Qualified column overlap across = and IN is rejected.
    conflict = "- t.col_a = 1\n- t.col_a IN (2, 3)"
    conflict_claim = replace(
        OPTIONAL, assertion=conflict, conditions=("t.col_a = 1", "t.col_a IN (2, 3)")
    )
    ob_conflict = item(conflict, "FILTER", "t.col_a = 1", polarity="OPTIONAL")
    assert check(conflict, conflict_claim, ob_conflict) == ["CONDITION_OMISSION"]
    # Mixed-script literal ending in ASCII identifier respects identifier boundary.
    mixed = "- 维度甲：col_alpha\n- 维度乙：col_b"
    mixed_claim = replace(
        OPTIONAL, assertion=mixed, conditions=("维度甲：col_alpha", "维度乙：col_b")
    )
    ob_mixed = item(mixed, "FILTER", "维度甲：col_a", polarity="OPTIONAL")
    assert check(mixed, mixed_claim, ob_mixed) == ["CONDITION_OMISSION"]
    # Indented prefixed negative trigger still rejects reversed coordinated actions.
    indented_rule = "  1、 当甲不满足时，必须列出项甲并使用名称乙。"
    indented_exc = replace(
        EXCEPTION,
        assertion=indented_rule.lstrip(" 1、"),
        conditions=("当甲不满足时",),
        exceptions=ACTIONS[::-1],
        target="指标甲",
    )
    assert check(
        indented_rule,
        indented_exc,
        item(indented_rule, "EXCEPTION", RESULT, polarity="EXCLUDED"),
    ) == ["EXCEPTION_OMISSION"]
    # Verbatim non-negative trigger preserves base acceptance (no regression vs eb2a79f).
    nonneg = "当校验失败时，必须记录原因并停止处理。"
    nonneg_claim = Claim(
        "exception",
        nonneg,
        ("当校验失败时",),
        ("必须记录原因并停止处理",),
        scope="规则甲",
        target="指标甲",
    )
    ob_nonneg = item(nonneg, "EXCEPTION", "必须记录原因并停止处理", polarity="EXCLUDED")
    assert check(nonneg, nonneg_claim, ob_nonneg) == []
