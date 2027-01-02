"""Synthetic regressions for Wave 27-B."""

from dataclasses import replace

import pytest
from test_wave22b_grounding_binding import check, item

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.grounding import structured_defects
from semantica_agent.semantic_audit.wire import ResolvedEvidence


@pytest.mark.parametrize(
    "source,literal,old,new",
    [
        ("本表是对象甲（alias_x）维度的快照表。", "对象甲（alias_x）", "（alias_x）", ""),
        ("本表是对象甲（alias_x）维度的快照表。", "对象甲（alias_x）", "alias_x", "alias_y"),
        ("本表是对象甲（alias_x）维度的快照表。", "对象甲（alias_x）", "对象甲", "对象乙"),
        ("## 标题甲（条款甲，消歧③规则乙）", "标题甲（条款甲，消歧③规则乙）", "③", "④"),
        ("## 标题甲（条款甲，消歧③规则乙）", "标题甲（条款甲，消歧③规则乙）", "③", "3"),
        ("取 fn(col_a)。", "fn(col_a)", "col_a", "col_b"),
        ("取 fn(col_a)。", "fn(col_a)", "fn(col_a)", "col_a"),
    ],
)
def test_contiguous_literal_keeps_owner_and_raw_arguments(source, literal, old, new):
    obligation = item(source, "FACT", literal)
    claim = Claim("definition", source, scope="标题甲")
    assert not structured_defects(literal, claim.text, raw_source=source, claims=[claim])
    assert not check(source, claim, obligation)
    bad = replace(claim, assertion=source.replace(old, new))
    assert structured_defects(literal, bad.text, raw_source=source, claims=[bad])
    assert check(source, bad, obligation)


CALL = "fn('<time>', '%Y-%m-%d')"
PREDICATE = f"col_t <= {CALL}"
NOTE = "标签甲(值仅示例)"
ROW = f"| {PREDICATE} | {NOTE} |"
FILTER = Claim("filter", ROW, (PREDICATE,), scope="WHERE 过滤条件", target="指标甲")
FORMULA = Claim("formula", ROW, formula=CALL)


@pytest.mark.parametrize("typed", [True, False])
@pytest.mark.parametrize("reverse", [True, False])
def test_split_row_preserves_both_copies_and_only_the_bound_call(typed, reverse):
    def defects(formula=FORMULA, predicate=FILTER, extra=""):
        pair = [predicate, formula] if reverse else [formula, predicate]
        return structured_defects(
            ROW,
            "\n".join(c.text for c in pair) + extra,
            raw_source=ROW,
            claims=pair if typed else None,
            allow_subset=True,
        )

    assert not defects()
    assert defects(replace(FORMULA, formula=CALL.replace("%m", "%d")))
    assert defects(predicate=replace(FILTER, conditions=(PREDICATE.replace("<=", "<"),)))
    assert defects(predicate=replace(FILTER, assertion=ROW.replace("标签甲", "标签乙")))
    assert defects(extra="\nother(col_z)")


@pytest.mark.parametrize(
    "scope",
    [
        "WHERE 过滤条件",
        "WHERE 条件",
        "过滤条件",
        "筛选条件",
        "可选筛选条件",
        "口径变体：指标甲",
        "指标：指标甲",
        "主题：指标甲",
    ],
)
def test_filter_note_belongs_to_the_exact_predicate_and_target(scope):
    claim = replace(FILTER, scope=scope)
    for owner in ("指标甲的时间筛选条件", "指标甲的筛选上界", "针对指标甲的筛选上界"):
        obligation = item(ROW, "FACT", NOTE, owner)
        assert not check(ROW, claim, obligation)
        assert not structured_defects(NOTE, claim.text, raw_source=ROW, claims=[claim])
        opposite = item(ROW, "FACT", NOTE, owner, "EXCLUDED")
        assert check(ROW, claim, obligation, companion=(opposite,))
        for bad in (
            replace(claim, conditions=(PREDICATE, "col_z = 2")),
            replace(claim, assertion=ROW.replace("<=", ">")),
            replace(claim, target="指标乙"),
            replace(claim, scope="指标：指标乙", target="指标乙"),
        ):
            assert check(ROW, bad, obligation)


def bind(obligation, *claims, related=()):
    evidence = ResolvedEvidence("s", "", 1, 1, None, None, obligation.source_span)
    return validate_semantic_binding(obligation, claims, evidence, related_claims=related)


def test_exact_literal_inside_contiguous_prose():
    literal = "对象甲（alias_x）"
    source = f"本表是{literal}维度的快照表。"
    claim = Claim("definition", literal)
    assert not structured_defects(literal, literal, raw_source=source, claims=[claim])
    assert not structured_defects(literal, literal, raw_source=source)
    assert not bind(item(source, "FACT", literal), claim)
    for bad in ("对象乙（alias_x）", "对象甲（alias_y）", "对象乙" + literal):
        assert bind(item(source, "FACT", literal), replace(claim, assertion=bad))


def test_sql_calls_cannot_be_flattened_or_added_to_a_prose_literal():
    assert structured_defects("fn(col_a)", "col_a")
    literal = "对象甲（alias_x）"
    source = f"此处是{literal}的说明。"
    assert structured_defects(literal, source + "\nfn(col_a)", raw_source=source)


def test_split_formula_and_note_are_grounded_in_the_same_row():
    obligation = item(ROW, "FORMULA", CALL)
    assert not bind(obligation, FORMULA, related=(FILTER,))
    assert bind(obligation, FORMULA, related=(replace(FILTER, conditions=("col_z = 2",)),))
    for literal in (NOTE, "值仅示例", PREDICATE, CALL):
        candidate = FORMULA.text + "\n" + FILTER.text
        assert not structured_defects(literal, candidate, raw_source=ROW, claims=[FORMULA, FILTER])
        assert structured_defects(literal, candidate + "\ng(col_z)", raw_source=ROW)


def test_single_placeholder_is_a_standalone_cell_in_an_exact_row():
    row = "| col_a | ✅ | GROUP BY | — |"
    claim = Claim("definition", row, target="文档甲")
    obligation = item(row, "NEGATION", "—", "col_a", "EXCLUDED")
    assert not bind(obligation, claim)
    for bad in (
        replace(claim, assertion=row.replace("✅", "❌")),
        replace(claim, formula="fn(col_a)"),
        replace(claim, conditions=("项甲",)),
        replace(claim, exceptions=("项甲",)),
    ):
        assert bind(obligation, bad)
    for source in (row.replace("—", "项—"), row.replace("✅", "不含"), row.replace("✅", "排除")):
        neutral = item(source, "NEGATION", "—", "col_a", "NEUTRAL")
        assert bind(neutral, replace(claim, assertion=source))


@pytest.mark.parametrize("owner", ["降级结果名称", "缺失组件披露"])
@pytest.mark.parametrize("scope", ["AI 使用规则", "AI 识别规则", "WHERE 过滤条件"])
def test_coordinated_trigger_distinguishes_properties_from_targets(owner, scope):
    trigger = "任一组件不可用时"
    result = "必须列出项甲并使用名称乙"
    source = f"{trigger}，{result}。"
    claim = Claim(
        "exception",
        source,
        (trigger,),
        ("必须列出项甲", "必须使用名称乙"),
        target="指标甲",
        scope=scope,
    )
    obligation = item(source, "EXCEPTION", result, owner, "EXCLUDED")
    assert not bind(obligation, claim)
    assert bind(obligation, claim, replace(claim, target="指标乙"))
    assert bind(item(source, "EXCEPTION", result, "指标乙", "EXCLUDED"), claim)
    assert not bind(
        item(source, "EXCEPTION", result, "实体甲的结果名称", "EXCLUDED"),
        replace(claim, target="实体甲"),
    )
    assert bind(
        item(source, "EXCEPTION", result, "实体乙的结果名称", "EXCLUDED"),
        replace(claim, target="实体甲"),
    )
    for bad in (
        "只统计甲",
        "限定甲",
        "AI 只统计甲",
        "AI 限定甲",
        "全局",
        "AI  识别规则",
        "AI 仅限甲",
        "AI 排除甲",
        "AI 大于甲",
        "AI 符合甲",
        "AI 使用规则。甲",
        "AI " + "甲" * 32,
    ):
        assert bind(obligation, replace(claim, scope=bad))


@pytest.mark.parametrize("literal", ["项甲、项乙", "动作甲"])
def test_label_can_only_introduce_the_complete_first_cell(literal):
    source = "| 项甲、项乙 | 动作甲 |"
    claim = Claim("definition", source, ("标签头：项甲、项乙",))
    obligation = item(source, "CONDITION", literal)
    assert not bind(obligation, claim)
    for condition in (
        "标签头：项乙、项甲",
        "排除：项甲、项乙",
        "仅限甲：项甲、项乙",
        "全局：项甲、项乙",
    ):
        assert bind(obligation, replace(claim, conditions=(condition,)))
    assert bind(obligation, replace(claim, assertion=source.replace("动作甲", "动作乙")))


@pytest.mark.parametrize("join", ["并", "，并", "且", "，且"])
def test_coordinated_consequence_requires_the_antecedent_and_whole_row(join):
    source = f"| 项甲、项乙 | 动作甲{join}动作乙 |"
    claim = Claim("definition", source, ("项甲、项乙",))
    obligation = item(source, "CONDITION", "动作甲")
    assert not bind(obligation, claim)
    assert bind(obligation, replace(claim, conditions=()))
    assert bind(obligation, replace(claim, assertion=source.replace("动作乙", "动作丙")))
    assert bind(item(source, "CONDITION", "动作丙"), claim)


@pytest.mark.parametrize("kind", ["exception", "boundary"])
def test_reference_needs_an_exact_negative_peer(kind):
    clause = "不另行定义项甲"
    source = f"参见[标题甲](path.md)，{clause}。"
    claim = Claim("reference", source, target="对象甲")
    peer = Claim(kind, clause, exceptions=(clause,), target="对象甲")
    obligation = item(source, "REFERENCE", "标题甲", "对象甲")
    assert not bind(obligation, claim, related=(peer,))
    empty = replace(claim, target="")
    assert not bind(obligation, empty, related=(peer,))
    wrong = replace(peer, target="对象乙")
    assert bind(obligation, empty, related=(wrong,))
    assert bind(obligation, replace(claim, target="对象乙"), related=(wrong,))
    for bad in (replace(peer, scope="仅限指标乙"), replace(peer, interval=("2024-01-01", None))):
        assert bind(obligation, claim, related=(bad,))
    assert bind(obligation, claim)
    assert bind(obligation, claim, related=(replace(peer, target="对象乙"),))
    assert bind(obligation, claim, related=(Claim(kind, "不另行定义项乙"),))
    bad = replace(claim, assertion=source.replace("标题甲", "标题乙"))
    assert bind(obligation, bad, related=(peer,))


@pytest.mark.parametrize("frame", ["使用文档：标题甲", "标题甲（使用文档）"])
def test_reference_frame_keeps_both_cells(frame):
    source = "| 项甲 | [标题甲](path.md) |"
    claim = Claim("reference", f"项甲{frame}")
    obligation = item(source, "REFERENCE", "标题甲")
    assert not bind(obligation, claim)
    caption = source.replace("项甲", "使用文档")
    assert not bind(item(caption, "REFERENCE", "标题甲"), Claim("reference", frame))
    for row, assertion in ((source, claim.assertion), (caption, frame)):
        owned = item(row, "REFERENCE", "标题甲", "对象甲")
        assert not bind(owned, Claim("reference", assertion, target="对象甲"))
        assert bind(owned, Claim("reference", assertion, target="对象乙"))
    for old, new in (("标题甲", "标题乙"), ("项甲", "项乙")):
        assert bind(obligation, replace(claim, assertion=claim.assertion.replace(old, new)))


def test_default_and_override_keep_the_ordered_trigger_and_polarity():
    default = "“项甲”默认指对象甲"
    trigger = "明确指定对象乙时"
    override = trigger + "才使用对象乙"
    source = f"{default}；{override}。"
    definition = Claim("definition", default, scope="AI 识别规则")
    boundary = Claim("boundary", source, (trigger,), (override,), scope=definition.scope)
    obligation = item(source, "DEFINITION", default)
    assert not bind(obligation, definition, boundary)
    assert not bind(obligation, boundary)
    separate = replace(boundary, assertion=override)
    assert not bind(obligation, definition, separate)
    assert bind(obligation, definition, replace(separate, target="对象乙"))
    for form in (boundary, separate):
        owned = replace(definition, target="指标甲")
        matching = replace(form, target="指标甲")
        assert not bind(obligation, owned, matching)
        for bad in (
            replace(matching, target="指标乙"),
            replace(matching, scope="AI 使用规则"),
            replace(matching, interval=("2024-01-01", None)),
        ):
            assert bind(obligation, owned, bad)
    for bad in (
        replace(boundary, exceptions=()),
        replace(boundary, exceptions=(default,)),
        replace(boundary, conditions=("明确指定对象甲时",)),
        replace(boundary, assertion=f"{override}；{default}。"),
        replace(boundary, scope="AI 仅限甲"),
    ):
        assert bind(obligation, definition, bad)


def test_default_with_two_triggers_keeps_their_order():
    first, second = "当出现项甲时", "明确指定对象乙时"
    default, override = first + "，默认指对象甲", second + "才使用对象乙"
    source = f"{default}；{override}。"
    boundary = Claim("boundary", source, (first, second), (override,), scope="AI 识别规则")
    obligation = item(source, "BOUNDARY", default)
    assert not bind(obligation, boundary)
    assert bind(obligation, replace(boundary, conditions=(second, first)))
    assert bind(obligation, replace(boundary, exceptions=()))


def split_errors(formula, filt, source=ROW, typed=True):
    pair = [formula, filt]
    return structured_defects(
        source,
        "\n".join(c.text for c in pair),
        raw_source=source,
        claims=pair if typed else None,
        allow_subset=True,
    )


@pytest.mark.parametrize(
    "scope",
    [
        "全局",
        "全部",
        "不适用",
        "排除对象乙",
        "仅限对象乙",
        "阈值为50",
        "kg",
        "AI 只统计甲",
        "AI 限定甲",
    ],
)
@pytest.mark.parametrize("role", ["filter", "formula"])
def test_split_refuses_unsupported_scopes_on_either_claim(scope, role):
    formula = replace(FORMULA, scope=scope) if role == "formula" else FORMULA
    filt = replace(FILTER, scope=scope) if role == "filter" else FILTER
    assert split_errors(formula, filt, typed=False)
    assert split_errors(formula, filt)
    assert bind(item(ROW, "FORMULA", CALL), formula, related=(filt,))


def test_split_reconciles_explicit_targets():
    formula = replace(FORMULA, target="指标甲", scope="AI 使用规则")
    assert not split_errors(formula, FILTER)
    assert not split_errors(formula, FILTER, typed=False)
    other = replace(FILTER, target="指标乙")
    assert split_errors(formula, other)
    assert bind(item(ROW, "FORMULA", CALL), formula, related=(other,))


@pytest.mark.parametrize(
    "extra",
    [
        "排除对象乙",
        "全局",
        "kg",
        "过滤条件",
        FILTER.scope,
        "fn(col_z)",
        CALL,
        PREDICATE,
        NOTE,
        "值仅示例",
    ],
)
def test_flattened_split_accounts_for_every_line(extra):
    candidate = FORMULA.text + "\n" + FILTER.text + "\n" + extra
    assert structured_defects(ROW, candidate, raw_source=ROW, allow_subset=True)


@pytest.mark.parametrize("op", ["≤", "<="])
def test_split_percentage_keeps_verbatim_comparator_and_threshold(op):
    call = "fn(30)"
    predicate = f"col_t <= {call}"
    source = f"| {predicate} | 标签甲({op}30%) |"
    formula = replace(FORMULA, assertion=source, formula=call)
    filt = replace(FILTER, assertion=source, conditions=(predicate,))
    obligation = item(source, "FORMULA", call)
    assert not split_errors(formula, filt, source)
    assert not bind(obligation, formula, related=(filt,))
    for changed in (
        source.replace("30%", "40%"),
        source.replace(op + "30%", "<30%"),
        source.replace("<= fn", "< fn"),
        source.replace("fn(30)", "fn(40)"),
        source.replace("col_t", "col_a"),
    ):
        bad = replace(filt, assertion=changed)
        assert split_errors(formula, bad, source)
        assert bind(obligation, formula, related=(bad,))


@pytest.mark.parametrize("literal", ["项甲、项乙", "动作甲"])
def test_qualified_condition_checks_header_and_scope(literal):
    row = "| 项甲、项乙 | 动作甲 |"
    table = "| 标签头 | 动作头 |\n| --- | --- |\n" + row
    claim = Claim("definition", row, ("标签头：项甲、项乙",))
    for source in (row, table):
        obligation = item(source, "CONDITION", literal)
        assert not bind(obligation, claim)
        assert bind(obligation, replace(claim, scope="排除甲"))
    assert bind(obligation, replace(claim, conditions=("标题甲：项甲、项乙",)))


@pytest.mark.parametrize(
    "result,literal",
    [
        ("合并处理", "合"),
        ("项甲并入项乙", "项甲"),
        ("甲且动作乙", "甲"),
        ("动作甲并乙", "动作甲"),
        ("项甲合并处理", "项甲合"),
    ],
)
def test_conjunction_requires_two_complete_segments(result, literal):
    source = f"| 项甲、项乙 | {result} |"
    claim = Claim("definition", source, ("项甲、项乙",))
    assert bind(item(source, "CONDITION", literal), claim)


@pytest.mark.parametrize("status", ["❌", "✗", "禁用", "不支持", "不可", "否"])
def test_placeholder_cannot_hide_status_or_omit_middle_cell(status):
    def errors(row):
        return bind(item(row, "NEGATION", "—", "col_a", "EXCLUDED"), Claim("definition", row))

    assert not errors("| col_a | db_a.tbl_a | — |")
    assert errors(f"| col_a | {status} | GROUP BY | — |")
    assert errors("| col_a | — |")
    assert errors("| col_a | — | 项甲 |")


def test_split_formula_checks_obligation_owner_and_default_unit():
    owner_mismatch = item(ROW, "FORMULA", CALL, "指标乙")
    formula_a = replace(FORMULA, target="指标甲")
    assert bind(owner_mismatch, formula_a, related=(FILTER,))
    assert bind(owner_mismatch, formula_a, FILTER)
    for bad_unit in ("千克", "元", "kg"):
        bad = replace(FORMULA, unit=bad_unit)
        assert split_errors(bad, FILTER, typed=True)
        assert split_errors(bad, FILTER, typed=False)
    default_f = replace(FORMULA, unit="不适用", scope="WHERE 过滤条件")
    default_filt = replace(FILTER, unit="不适用")
    assert not split_errors(default_f, default_filt, typed=True)
    assert not split_errors(default_f, default_filt, typed=False)


@pytest.mark.parametrize("literal", ["项甲、项乙", "动作甲"])
def test_qualified_condition_rejects_restrictive_scope(literal):
    row = "| 项甲、项乙 | 动作甲 |"
    table = "| 标签头 | 动作头 |\n| --- | --- |\n" + row
    claim = Claim("definition", row, ("标签头：项甲、项乙",), scope="仅限项丙")
    for source in (row, table):
        assert bind(item(source, "CONDITION", literal), claim)


def test_default_override_multi_claim_still_requires_same_context():
    default = "“项甲”默认指对象甲"
    trigger = "明确指定对象乙时"
    override = trigger + "才使用对象乙"
    source = f"{default}；{override}。"
    obligation = item(source, "DEFINITION", default)
    def_a = Claim("definition", default, target="指标甲", scope="AI 识别规则")
    def_b = Claim("definition", default, target="指标乙", scope="AI 识别规则")
    bnd_b = Claim(
        "boundary",
        source,
        conditions=(trigger,),
        exceptions=(override,),
        target="指标乙",
        scope="AI 识别规则",
    )
    assert bind(obligation, def_a, def_b, bnd_b)
    bnd_a = replace(bnd_b, target="指标甲")
    assert not bind(obligation, def_a, bnd_a)
