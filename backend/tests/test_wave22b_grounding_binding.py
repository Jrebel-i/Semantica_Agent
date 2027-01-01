"""Wave 22-B regression cases at the shared and Stage 2 audit boundaries."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.grounding import plain_structured_defects, structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence


def rule(kind, assertion, conditions=(), exceptions=(), formula="", scope="全局"):
    return Claim.from_rule(
        SimpleNamespace(
            statement_type=kind, assertion=assertion, target="指标甲", applicable_scope=scope,
            conditions=conditions, exceptions=exceptions, formula=formula,
            unit="不适用", grain="不适用", precision="不适用",
        ),
        defaulted_fields=("unit", "grain", "precision"),
    )


def item(source, kind, literal, owner="指标甲", polarity="REQUIRED"):
    return ObligationItem(
        id=kind, kind=kind, source_span=source, value_or_operator=literal,
        applies_to=owner, polarity=polarity,
    )


def check(source, claim, obligation, same=(), companion=()):
    return [
        d.code for d in validate_semantic_binding(
            obligation, [claim], ResolvedEvidence("s", "", 1, 1, None, None, source),
            same_claim=same, companion=companion,
        )
    ]


@pytest.mark.parametrize("op", ["<=", ">="])
@pytest.mark.parametrize("call", ["STR_TO_TIME('<t>', '%Y-%m-%d %H:%M:%S')", "COALESCE(col_a, 0)"])
def test_predicate_call_and_annotation_have_distinct_proofs(op, call):
    predicate = f"col_t {op} {call}"
    source = f"| {predicate} | 条件甲(值仅示例) |"
    claim = rule("filter", source, (predicate, "值仅示例"), formula=call)
    obligation = item(source, "FORMULA", call)
    assert check(source, claim, item(source, "FORMULA", "G(col_b)"))
    for assertion in (source, predicate + "，条件甲，值仅示例", "条件甲"):
        candidate = replace(claim, assertion=assertion)
        assert not check(source, candidate, obligation)
        assert not check(source, candidate, item(source, "FORMULA", None))
        assert not check(source, candidate, item(source, "FILTER", predicate))
        assert not check(source, candidate, item(source, "CONDITION", "值仅示例"))
    for bad in (
        replace(claim, formula=call.replace("%Y", "%y").replace("col_a", "col_b")),
        replace(claim, formula=call + " + 1"),
        replace(claim, formula="F" + call),
        replace(claim, conditions=("值仅示例",)),
        replace(claim, conditions=(predicate.replace(op, "="), "值仅示例")),
        replace(claim, conditions=(predicate.replace("col_t", "col_b"),)),
        replace(claim, assertion=source.replace(op, "=")),
        replace(claim, assertion=source.replace("条件甲", "条件乙")),
        replace(claim, assertion=predicate, conditions=(predicate,)),
        replace(claim, conditions=(predicate, "值非示例")),
    ):
        assert check(source, bad, obligation)


@pytest.mark.parametrize("compare", [plain_structured_defects, structured_defects])
@pytest.mark.parametrize("subset", [True, False])
@pytest.mark.parametrize("inside,rendered", [
    ("col_a", "即 col_a"), ("如 T1", "，如 T1"), ("A→B", "，即 A→B"),
    ("值仅示例", "，值仅示例"), ("DATE", "即 DATE"),
])
def test_owned_gloss_is_ordered_and_case_sensitive(compare, subset, inside, rendered):
    source = f"仅对象乙（{inside}），单位为甲"
    candidate = f"仅对象乙{rendered}，单位为甲"
    assert not compare(source, candidate, allow_subset=subset)
    for bad in (
        candidate.replace("仅对象乙", "对象乙"), candidate.replace("对象乙", "对象丙"),
        candidate.replace("单位为甲", "单位为乙"), candidate.replace(inside, "B→A"),
        candidate.replace(inside, inside.swapcase() if inside.isascii() else "如 T2"),
    ):
        assert compare(source, bad, allow_subset=subset)


@pytest.mark.parametrize("source,changed", [
    ("SUM(col_a)", "SUM(col_b)"), ("F(对象乙(col_a))", "F(对象乙即 col_a)"),
    ("对象乙(col_a + col_b)", "对象乙即 col_a + col_b"),
    ("对象乙(col_a) * 2", "对象乙即 col_a * 2"),
])
def test_expressions_are_not_glosses(source, changed):
    assert structured_defects(source, changed)


@pytest.mark.parametrize("compare", [plain_structured_defects, structured_defects])
@pytest.mark.parametrize("outer", [True, False])
@pytest.mark.parametrize("subset", [False, True])
def test_prose_cell_cannot_hide_a_predicate_change(compare, outer, subset):
    source = "| col_t <= F('A', col_a) | 条件甲（值仅示例） |"
    rendered = "| col_t <= F('A', col_a) | 条件甲，值仅示例 |"
    if not outer:
        rendered = rendered.strip("| ")
    assert not compare(source, rendered, allow_subset=subset)
    for before, after in (("'A'", "'a'"), ("col_t", "col_b"), ("<=", ">="), ("仅", "非")):
        assert compare(source, rendered.replace(before, after), allow_subset=subset)


@pytest.mark.parametrize("verb", ["使用", "参考", "详见"])
def test_link_identity_precedes_repeated_prose(verb):
    source = "| 已约定的对象乙 | [对象乙](./b.md) |"
    claim = rule("reference", f"指标甲{verb}文档 对象乙。")
    assert not check(source, claim, item(source, "REFERENCE", "对象乙"))
    assert not check(source, claim, item(source, "REFERENCE", "[对象乙](./b.md)"))
    for bad in ("指标丙使用文档 对象乙。", "指标甲使用文档 对象乙增加。", "[对象乙](./c.md)",
                "[对象丙](./b.md)", "指标甲使用文档 对象"):
        assert check(source, replace(claim, assertion=bad), item(source, "REFERENCE", "对象乙"))
    linked = replace(claim, assertion=f"指标甲{verb}文档 [对象乙](./b.md)。")
    assert not check(source, linked, item(source, "REFERENCE", "对象乙"))
    for dest in ("b", "c"):
        conflict = source + f" [对象乙](./{dest}.md)"
        assert check(conflict, claim, item(conflict, "REFERENCE", "对象乙"))
    fact = "共 12 项，见[对象乙](./b.md)"
    assert check(fact, rule("reference", fact), item(fact, "FACT", "12")) == ["MISSING_OBLIGATION"]


@pytest.mark.parametrize("kind", ["definition", "filter", "boundary", "rule", "enum"])
@pytest.mark.parametrize("markup", ["[col_a  说明](./a.md)", "**col_a  说明**"])
def test_only_mask_spaces_are_removed(markup, kind):
    source = f"按 {markup} 限定对象乙，保留 'a  b' 和 col_t >= 1"
    condition = source.replace(markup, "col_a  说明")
    obligation = item(source, "FILTER", "限定对象乙")
    assert not check(source, rule(kind, source, (condition,)), obligation)
    for bad in (condition.replace("a  b", "a b"), condition.replace(">=", "<="),
                condition.replace("a  说明", "a 说明"), condition.replace(" 和", "和"),
                source.replace("a.md", "c.md") if "a.md" in source else "不" + condition):
        assert check(source, rule(kind, source, (bad,)), obligation)


def test_exception_preserves_the_visible_trigger_spacing():
    source = "当[对象  乙](./b.md)不可用时，记录乙。"
    trigger = "当对象  乙不可用时"
    claim = rule("exception", source, (trigger,), ("记录乙",))
    obligation = item(source, "CONDITION", "当[对象  乙](./b.md)不可用时")
    assert not check(source, claim, obligation)
    assert check(source, replace(claim, conditions=(trigger.replace("  ", " "),)), obligation)


@pytest.mark.parametrize("kind", ["filter", "boundary", "definition"])
def test_authored_spacing_without_markup(kind):
    source = "按对象乙限定，保留 'a  b'"
    changed = source.replace("  ", " ")
    claim = rule(kind, source, (source,))
    obligation = item(source, "FILTER", "限定")
    assert not check(source, claim, obligation)
    assert check(source, replace(claim, conditions=(changed,)), obligation)
    assert check(source, replace(claim, assertion=changed), obligation)


def test_formula_obligation_cannot_bind_to_a_sibling():
    source = "col_t >= COALESCE(SUM(col_a), AVG(col_b))"
    claim = rule("filter", source, (source,), formula="SUM(col_a)")
    obligation = item(source, "FORMULA", claim.formula)
    assert not check(source, claim, obligation)
    assert check(source, replace(claim, formula="AVG(col_b)"), obligation)


@pytest.mark.parametrize("quote", ["'", '"'])
@pytest.mark.parametrize("before,after", [("大于1", ">1"), ("＝", "="), ("＞", ">"), ("＜", "<")])
def test_comparator_normalization_preserves_quoted_arguments(quote, before, after):
    call = f"F({quote}{before}{quote})"
    source = f"col_t >= {call}"
    obligation = item(source, "FORMULA", call)
    assert not check(source, rule("filter", source, (source,), formula=call), obligation)
    changed = source.replace(before, after)
    bad = rule("filter", changed, (changed,), formula=call.replace(before, after))
    assert check(source, bad, obligation)


@pytest.mark.parametrize(
    "call", ["COALESCE(col_a, '(')", "COALESCE(col_a, ')')", "COALESCE(col_a, 0)"]
)
def test_parenthesized_predicates_require_the_structured_call(call):
    source = f"(col_t >= {call})"
    obligation = item(source, "FORMULA", call)
    claim = rule("filter", source, (source,), formula=call)
    assert not check(source, claim, obligation)
    assert check(source, replace(claim, conditions=()), obligation)
    bad = replace(claim, conditions=(), formula=call.replace("col_a", "col_b"))
    assert check(source, bad, obligation)


@pytest.mark.parametrize("label", ["**对象乙**", " 对象乙 "])
def test_competing_visible_link_labels_are_ambiguous(label):
    source = f"[对象乙](./b.md) [{label}](./c.md)"
    claim = rule("reference", "指标甲使用文档 对象乙。")
    for literal in ("对象乙", "[对象乙](./b.md)"):
        assert check(source, claim, item(source, "REFERENCE", literal))


def test_reference_cannot_borrow_another_subjects_fact():
    source = "对象甲增加，对象乙见[对象乙](./b.md)"
    assert check(source, rule("reference", "对象乙增加"), item(source, "REFERENCE", "对象乙"))


@pytest.mark.parametrize("separator", ["，", "并且", "且"])
def test_conjunctions_preserve_complete_action_words(separator):
    trigger = "当对象乙不可用时"
    result = f"合并{separator}记录乙"
    source = f"{trigger}，{result}。"
    claim = rule("exception", source, (trigger,), ("合并", "记录乙"))
    for obligation in (
        item(source, "CONDITION", trigger), item(source, "FACT", "记录乙"),
        item(source, "EXCEPTION", result, polarity="EXCLUDED"),
    ):
        assert not check(source, claim, obligation)
        assert check(source, replace(claim, exceptions=("合", "记录乙")), obligation)


def test_nested_call_must_be_an_exact_node_of_the_predicate():
    call = "SUM(CASE WHEN col_a = 'X' THEN col_b ELSE 0 END)"
    predicate = f"col_t >= COALESCE({call}, 0)"
    source = f"| {predicate} | 对象乙（col_a） |"
    claim = rule("filter", predicate + "，对象乙即 col_a", (predicate,), formula=call)
    obligation = item(source, "FORMULA", call)
    assert not check(source, claim, obligation)
    for old, new in (("'X'", "'x'"), ("0", "'0'"), ("col_b", "col_a"), ("SUM", "AVG")):
        assert check(source, replace(claim, formula=call.replace(old, new)), obligation)


def test_standalone_gloss_with_defaulted_rule_fields():
    source = "对象乙（col_a）"
    claim = rule("definition", "对象乙即 col_a")
    obligation = item(source, "DEFINITION", "col_a")
    assert not check(source, claim, obligation)
    assert check(source, replace(claim, assertion="对象乙即 col_b"), obligation)
    assert check(source, replace(claim, scope="不适用于对象乙"), obligation)


def test_repeated_label_equal_to_filename_still_requires_grounded_framing():
    source = "| 已约定的指标甲 | [指标甲](./指标甲.md) |"
    obligation = item(source, "REFERENCE", "指标甲")
    assert not check(source, rule("reference", "参见指标甲"), obligation)
    for bad in ("指标甲等于对象乙", "[指标甲](./指标甲.md)等于对象乙"):
        assert check(source, rule("reference", bad), obligation)


def test_exclusive_member_needs_both_local_inventory_items():
    source = "| 组甲 | col_a, col_p | 类别甲；col_p 仅代表类别乙 |"
    claim = rule("definition", source, exceptions=("col_p 仅代表类别乙",))
    definition = item(source, "DEFINITION", "类别乙", "指标甲的字段 col_p")
    exclusion = item(source, "NEGATION", "col_p 不属于类别甲", "`col_p`", "EXCLUDED")
    same = (definition, exclusion)
    for obligation in same:
        assert not check(source, claim, obligation, same)
    for literal in ("类别乙", "col_p 不属于类别乙"):
        conflict = item(source, "NEGATION", literal, "col_p", "EXCLUDED")
        for obligation in same:
            assert check(source, claim, obligation, same, (conflict,))
    for bad in (
        definition.model_copy(update={"applies_to": "col_a"}),
        definition.model_copy(update={"value_or_operator": "类别丙"}),
    ):
        assert check(source, claim, exclusion, (bad, exclusion))
    assert check(source, claim, exclusion, (exclusion,), (definition,))
    assert check(source, replace(claim, exceptions=("col_a 仅代表类别乙",)), exclusion, same)
    assert check(source, claim, exclusion, same, (item(source, "FACT", "类别甲", "col_p"),))


@pytest.mark.parametrize("trigger", ["当对象乙不可用时", "当对象乙缺失时"])
def test_negative_trigger_keeps_every_action(trigger):
    result = "必须执行甲，记录乙"
    source = f"{trigger}，{result}。"
    claim = rule("exception", source, (trigger,), ("必须执行甲", "记录乙"))
    for obligation in (
        item(source, "CONDITION", trigger), item(source, "FACT", "记录乙"),
        item(source, "EXCEPTION", result, polarity="EXCLUDED"),
    ):
        assert not check(source, claim, obligation)
        assert not check(source, replace(claim, assertion=result, exceptions=(result,)), obligation)
        for bad in (
            replace(claim, conditions=("对象乙可用",)), replace(claim, exceptions=("必须执行甲",)),
            replace(claim, exceptions=("记录乙", "必须执行甲")), replace(claim, exceptions=()),
            replace(claim, assertion=source.replace("必须", "不得")),
            replace(claim, assertion=source.replace("，记录乙", "")),
        ):
            assert check(source, bad, obligation)


def test_paired_conditions_preserve_result_ownership():
    first, second = "条件甲时采用对象乙", "仅条件丙时采用对象丁"
    source = first + "；" + second + "。"
    claim = rule("boundary", source, (first, second), (second,))
    for obligation in (item(source, "SCOPE", second), item(source, "CONDITION", "仅条件丙时"),
                       item(source, "EXCEPTION", second, polarity="EXCLUDED")):
        assert not check(source, claim, obligation)
        assert not check(source, replace(claim, conditions=("条件甲时", second)), obligation)
        for bad in (
            replace(claim, conditions=(second,)), replace(claim, scope="不适用于条件甲"),
            replace(claim, scope="不适用于条件丙"),
            replace(claim, conditions=(first,)), replace(claim, assertion=second),
            replace(claim, conditions=(first.replace("乙", "丁"), second.replace("丁", "乙"))),
            replace(claim, exceptions=()), replace(claim, exceptions=(first,)),
            replace(claim, exceptions=(second, first)),
        ):
            assert check(source, bad, obligation)


def test_stage1_filter_mention_without_formula_attribute_does_not_crash():
    from types import SimpleNamespace

    from semantica_agent.semantic_audit.grounding import plain_structured_defects

    source = "| col_t >= F('A', col_a) | 条件甲（值仅示例） |"
    ok = SimpleNamespace(
        statement_type="filter",
        summary_claim="col_t >= F('A', col_a) | 条件甲，值仅示例",
        conditions=[],
        exceptions=[],
    )
    bad = SimpleNamespace(
        statement_type="filter",
        summary_claim="col_t <= F('a', col_a) | 条件甲，值仅示例",
        conditions=[],
        exceptions=[],
    )
    assert not plain_structured_defects(source, ok.summary_claim, claims=[ok], raw_source=source)
    assert plain_structured_defects(source, bad.summary_claim, claims=[bad], raw_source=source)
