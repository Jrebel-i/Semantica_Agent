"""Wave 23-B binding regressions with synthetic evidence."""

from dataclasses import replace

import pytest
from test_wave16_stage2_binding import decide
from test_wave22b_grounding_binding import check, item

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.grounding import structured_defects


def assert_binding(source, claim, obligation, *, valid=False, code=None):
    direct = check(source, claim, obligation, (obligation,))
    # Exercise evaluate_sources with the same polarity and owner in both inventories.
    stage2 = decide(source, claim, [(
        obligation.kind, obligation.polarity, obligation.value_or_operator, obligation.applies_to,
    )])
    assert (not direct) == valid, direct
    if code:
        assert direct == [code]
        assert code in stage2
    assert (not stage2) == valid, stage2


@pytest.mark.parametrize("owner", ["字段 col_b 的含义", "col_a, col_b", "col_x", "分类甲", "col_a"])
def test_general_meaning_needs_one_known_owner(owner):
    source = "| 分类甲 | col_a, col_b | 说明甲；`col_b` 仅代表含义乙 |"
    claim = Claim("definition", source, exceptions=("col_b 仅代表含义乙",), target="分类甲")
    valid = owner in {"分类甲", "col_a"}
    assert_binding(source, claim, item(source, "DEFINITION", "说明甲", owner), valid=valid)
    assert_binding(source, claim, item(source, "DEFINITION", "说明乙", owner))


def test_member_whitespace_preserves_the_complete_pair():
    source = "| 分类甲 | col_a, col_b | 说明甲；`col_b` 仅代表含义乙 |"
    claim = Claim("definition", source, exceptions=("col_b 仅代表含义乙",), target="分类甲")
    definition = item(source, "DEFINITION", "含义乙", "字段  col_b  的 含义")
    exclusion = item(source, "NEGATION", "说明甲", "`col_b`", "EXCLUDED")
    pair = (definition, exclusion)
    for obligation in pair:
        assert not check(source, claim, obligation, pair)
    assert not decide(source, claim, [
        (o.kind, o.polarity, o.value_or_operator, o.applies_to) for o in pair
    ])


def test_dropped_member_clause_still_requires_exception():
    source = "| 分类甲 | col_a, col_b | 说明甲；`col_b` 仅代表含义乙 |"
    claim = Claim("definition", "| 分类甲 | col_a, col_b | 说明甲；含义乙 |", target="分类甲")
    member = item(source, "DEFINITION", "含义乙", "字段 col_b 的含义")
    assert_binding(source, claim, member, code="EXCEPTION_OMISSION")
    assert check(source, claim, member) == ["EXCEPTION_OMISSION"]


@pytest.mark.parametrize("kind", ["CLASSIFICATION", "DEFINITION"])
@pytest.mark.parametrize("literal", ["分类甲", "说明甲"])
def test_general_row_keeps_the_sibling_restriction(kind, literal):
    source = "| 分类甲 | col_a, col_b | 说明甲；`col_b` 仅代表含义乙 |"
    claim = Claim("definition", source, exceptions=("`col_b` 仅代表含义乙",), target="分类甲")
    general = item(source, kind, literal, "分类甲")
    member = item(source, "DEFINITION", "含义乙", "col_b")
    exclusion = item(source, "NEGATION", "说明甲", "col_b", "EXCLUDED")
    same = (general, member, exclusion)
    for obligation in same:
        assert not check(source, claim, obligation, same)
    assert not check(source, claim, general, (general,))
    for exceptions in ((), ("col_a 仅代表含义乙",), (*claim.exceptions, "说明甲")):
        assert check(source, replace(claim, exceptions=exceptions), member, same) == [
            "EXCEPTION_OMISSION"
        ]
    for bad in (item(source, kind, "含义乙", "col_a"), item(source, kind, "说明甲", "col_b")):
        assert check(source, claim, bad, (bad,)) == ["EXCEPTION_OMISSION"]


@pytest.mark.parametrize("dash", ["—", "-"])
@pytest.mark.parametrize("polarity", ["NEUTRAL", "EXCLUDED"])
@pytest.mark.parametrize("heading", ["", "## 标题甲\n"])
@pytest.mark.parametrize("whole", [True, False])
def test_unique_placeholder_requires_exact_anchor_and_empty_fields(dash, polarity, heading, whole):
    row = f"| col_t | ✅ | GROUP BY | {dash} |"
    table = heading + "| 维度 | 可拆 | 来源 | 限制 |\n|---|---|---|---|\n" + row
    source = table if whole else row
    obligation = item(source, "NEGATION", dash, "col_t", polarity)
    claim = Claim("definition", table, target="文档甲", scope="变体甲")
    assert not check(source, claim, obligation)
    for bad in (
        replace(claim, assertion=table.replace("✅", "❌")),
        replace(claim, assertion=table + "\n" + row),
        replace(claim, assertion=table.replace("col_t", "col_b")),
        replace(claim, target="GROUP BY"),
        replace(claim, scope="不限"),
        replace(claim, scope="无限制"),
        replace(claim, target="全部适用"),
        replace(claim, exceptions=(f"限制: {dash}",)),
        replace(claim, conditions=("条件甲",)),
        replace(claim, formula="F(col_a)"),
        replace(claim, filters=("col_a = 1",)),
    ):
        assert check(source, bad, obligation) == ["EXCEPTION_OMISSION"]


UNIVERSAL = ["全体", "全范围", "全场景", "任一场景", "不限", "无限制", "全部适用"]


@pytest.mark.parametrize(
    "label", [*UNIVERSAL, "col_t > 10", "SUM(col_x)", "x+y", "共12项", "对象甲可用时",
              "共十项", "对象甲大于乙", "对象甲必须执行"]
)
def test_unproved_labels_cannot_extend_table_or_exception(label):
    row = "| x | — |"
    table = "| 名称 | 限制 |\n|---|---|\n" + row
    claim = Claim("definition", table, target="x")
    dash = item(row, "NEGATION", "—", "x", "NEUTRAL")
    for bad in (replace(claim, target=label), replace(claim, scope=label),
                replace(claim, assertion=f"## {label}\n{table}")):
        assert_binding(row, bad, dash)
    trigger = "当对象甲不可用时"
    source = trigger + "，必须执行甲。"
    exception = Claim("exception", source, conditions=(trigger,), scope=label)
    assert_binding(source, exception, item(source, "CONDITION", trigger))


@pytest.mark.parametrize("target,scope,valid", [
    ("x", "章节甲", True), ("文档甲", "章节甲", True), ("x 和 y", "章节甲", False),
    ("x", "y 的限制", False), ("全局", "章节甲", False), ("y", "章节甲", False),
])
def test_placeholder_belongs_to_one_row(target, scope, valid):
    source = "| 名称 | 限制 |\n|---|---|\n| x | — |\n| y | 值乙 |"
    claim = Claim("definition", source, target=target, scope=scope)
    assert_binding(source, claim, item(source, "NEGATION", "—", "x", "NEUTRAL"), valid=valid)
    assert_binding(source, claim, item(source, "NEGATION", "—", "限制", "NEUTRAL"))


LINK = "[场景甲](../../x/a.md)"


@pytest.mark.parametrize("source,subject", [
    (f"| 目标甲 | {LINK} |", "目标乙"), (f"目标甲仅当条件甲时使用{LINK}", "目标甲"),
    (f"目标甲使用{LINK}仅限条件甲", "目标甲"), (f"仅当条件甲时，目标甲使用{LINK}", "目标甲"),
])
def test_reference_frame_needs_evidence_subject_and_conditions(source, subject):
    claim = Claim("reference", f"{subject}使用场景甲文档", target=subject)
    assert_binding(source, claim, item(source, "REFERENCE", LINK, subject))


def test_reference_with_explicit_owner_and_no_restriction():
    source = f"| 目标甲 | {LINK} |"
    claim = Claim("reference", "目标甲使用场景甲文档", target="目标甲")
    assert_binding(source, claim, item(source, "REFERENCE", LINK, "目标甲"), valid=True)


def test_neutral_quantity_is_not_a_reference():
    source = f"目标甲使用{LINK}，共 12 项"
    claim = Claim("reference", source, target="目标甲")
    assert_binding(source, claim, item(source, "FACT", "12", "目标甲", "NEUTRAL"),
                   code="MISSING_OBLIGATION")


@pytest.mark.parametrize("expression", ["`col_a`\n> col_b", "量甲\n> 量乙", "a[0]\n> col_b"])
def test_wrapped_comparison_cannot_be_dropped(expression):
    claim = Claim("definition", expression.replace(">", ""))
    assert_binding(expression, Claim("definition", expression), item(expression, "FACT", None),
                   valid=True)
    assert_binding(expression, claim, item(expression, "FACT", None))


@pytest.mark.parametrize("prefix", ["## Title\n> ", ">  ", "<!-- generated a > b -->\n> "])
def test_metadata_has_no_comparison(prefix):
    text = "属性甲：值甲 · 数量：10"
    source = prefix + text
    assert_binding(source, Claim("definition", text), item(source, "FACT", None), valid=True)


@pytest.mark.parametrize("changes", [
    {"grain": "粒度乙"}, {"precision": "精度乙"}, {"unit": "U"}, {"formula": "col_x + col_z"},
    {"assertion": "对象甲采用方式甲，另有粒度单项。"},
])
def test_local_fact_cannot_change_sibling_measurement(changes):
    source = "对象甲采用方式甲，另有粒度组合。"
    claim = Claim("definition", source, target="文档甲", object_name="文档甲")
    assert_binding(source, replace(claim, **changes), item(source, "FACT", "方式甲", "对象甲"))


@pytest.mark.parametrize("field", ["conditions", "exceptions"])
@pytest.mark.parametrize(
    "trigger", ["条件未成立时或条件成立时", "条件未成立时，另加 7 项时", "条件成立时"]
)
def test_case_note_cannot_add_branches_or_quantities(field, trigger):
    sql = "SUM(CASE WHEN col_a = 1 THEN col_b ELSE 0 END)"
    note = trigger + "，每行以 0 参与求和（ELSE 0）。"
    claim = Claim("formula", sql, formula=sql, **{field: (note,)})
    assert_binding(sql, claim, item(sql, "FORMULA", "0"))
    assert structured_defects(sql, sql + "\n" + note, claims=[claim])


@pytest.mark.parametrize("verb", ["使用", "参考", "详见"])
@pytest.mark.parametrize("label", ["场景甲", "「场景甲」", "『场景甲』", '"场景甲"', LINK])
def test_document_frame_requires_exact_label_and_subject(verb, label):
    source = f"| 目标甲 | {LINK} |"
    claim = Claim("reference", f"目标甲{verb}{label}文档。", target="目标甲")
    obligation = item(source, "REFERENCE", LINK)
    assert not check(source, claim, obligation)
    assert not check(source, replace(claim, target="文档甲"), obligation)
    for bad in ("目标乙使用场景甲文档", "目标甲使用「场景甲』文档", "目标甲参考[场景甲](b.md)文档"):
        assert check(source, replace(claim, assertion=bad), obligation)
    conflict = source + " [场景甲](b.md)"
    assert check(conflict, claim, item(conflict, "REFERENCE", LINK))


@pytest.mark.parametrize("space", ["", " "])
def test_local_reference_preserves_order_polarity_and_quantities(space):
    source = f"| 目标甲 | 按 {LINK}限定范围甲，再使用指标甲 12 项 |"
    claim = Claim("reference", f"按{space}场景甲{space}限定范围甲", target="目标甲")
    obligation = item(source, "REFERENCE", "场景甲")
    assert not check(source, claim, obligation)
    for bad in (
        "限定范围甲按场景甲", "按场景甲限定范围乙",
        "按场景甲不限定范围甲", "按场景甲限定范围甲 13 项",
    ):
        assert check(source, replace(claim, assertion=bad), obligation)
    inverted = source.replace("按", "不按")
    assert check(inverted, claim, item(inverted, "REFERENCE", LINK))
    assert check(source, claim, item(source, "FACT", "12")) == ["MISSING_OBLIGATION"]


@pytest.mark.parametrize("wrapper", ["`{}`", "```sql\n{}\n```"])
def test_comment_delimiters_inside_code_preserve_comparisons(wrapper):
    source = wrapper.format("<!-- col_a > col_b -->")
    claim = Claim("definition", source.replace(" > ", " = "))
    assert_binding(source, claim, item(source, "FACT", None))


def test_metadata_delimiters_are_not_operators():
    source = "<!-- tool_a -->\n# 标题甲\n> 属性甲：值甲 · 数量：10"
    claim = Claim("definition", "属性甲：值甲 · 数量：10")
    assert not check(source, claim, item(source, "FACT", None))
    assert check(source, replace(claim, assertion="数量：11"), item(source, "FACT", None))


@pytest.mark.parametrize("op", ["<", ">", "<=", ">=", "<>"])
@pytest.mark.parametrize("wrapper", ["{}", "`{}`", "```sql\n{}\n```", "<!-- a -->\n> {}"])
def test_real_operators_remain_bound(op, wrapper):
    source = wrapper.format(f"col_a {op} col_b")
    obligation = item(source, "FACT", None)
    assert not check(source, Claim("definition", source), obligation)
    assert check(source, Claim("definition", "col_a = col_b"), obligation)


@pytest.mark.parametrize(
    "wrapper", ["```sql\ncol_a\n> col_b\n```", "`col_a\n> col_b`", "col_a\n> col_b"]
)
def test_code_continuation_is_not_a_quote(wrapper):
    obligation = item(wrapper, "FACT", None)
    assert check(wrapper, Claim("definition", "col_a = col_b"), obligation)


@pytest.mark.parametrize("trigger", ["当对象甲不可用时", "当对象甲缺失时"])
def test_section_exception_requires_verbatim_action_and_trigger(trigger):
    source = trigger + "，必须执行甲。"
    claim = Claim("exception", source, conditions=(trigger,), scope="章节甲")
    for obligation in (
        item(source, "CONDITION", trigger), item(source, "FACT", "执行甲"),
        item(source, "EXCEPTION", "必须执行甲", polarity="EXCLUDED"),
    ):
        assert not check(source, claim, obligation)
        for bad in (
            replace(claim, assertion="必须执行甲。"), replace(claim, conditions=()),
            replace(claim, assertion=source.replace("必须", "不得")),
            replace(claim, conditions=("当对象甲可用时",)), replace(claim, scope="全部适用"),
            replace(claim, scope="不限"), replace(claim, scope="全局"),
        ):
            assert check(source, bad, obligation)


@pytest.mark.parametrize("separator", ["，另有", "与"])
@pytest.mark.parametrize("kind", ["FACT", "DEFINITION", "SCOPE"])
def test_local_fact_does_not_own_sibling_grain(kind, separator):
    source = f"对象甲采用方式甲{separator}粒度组合。"
    claim = Claim("definition", source, target="文档甲")
    assert not check(source, claim, item(source, kind, "方式甲", "对象甲"))
    assert check(source, claim, item(source, kind, "组合", "对象甲"))
    assert check(source, claim, item(source, kind, "粒度组合", "对象甲"))


def test_case_component_preserves_the_typed_annotation():
    sql = "SUM(CASE WHEN col_a = 1 THEN col_b ELSE 0 END)"
    obligation = item(sql, "FORMULA", "0")
    claim = Claim("formula", sql, formula=sql, exceptions=("参与求和（ELSE 0）",))
    assert not check(sql, claim, obligation)
    for bad in ("参与求和（ELSE 1）", "参与求和（ELSE '0'）", "参与求和（ELSE 0）+ 1"):
        assert check(sql, replace(claim, exceptions=(bad,)), obligation)


@pytest.mark.parametrize("separator", [" ", "\n"])
@pytest.mark.parametrize("kind,literal", [("FORMULA", None), ("FORMULA", "0"), ("UNIT", "U")])
def test_assigned_case_note_keeps_typed_fallback_and_unit(kind, literal, separator):
    sql = "SUM(CASE WHEN col_a = 1 THEN col_b ELSE 0 END)"
    source = f"指标甲 U{separator}= " + sql
    note = "条件未成立时，每行以 0 参与求和（ELSE 0）。"
    claim = Claim("formula", source, formula=sql, unit="U", exceptions=(note,), target="指标甲",
                  object_name="指标甲 U")
    obligation = item(source, kind, literal)
    assert not check(source, claim, obligation)
    for bad in (
        replace(claim, unit="V"), replace(claim, formula=sql.replace("col_b", "col_c")),
        replace(claim, exceptions=(note.replace("ELSE 0", "ELSE '0'"),)),
        replace(claim, assertion=source + " + 1"),
    ):
        assert check(source, bad, obligation)
