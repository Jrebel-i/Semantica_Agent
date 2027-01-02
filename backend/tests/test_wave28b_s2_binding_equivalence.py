"""Synthetic Stage 2 binding regressions for Wave 28-B."""

from dataclasses import replace

import pytest
from test_wave22b_grounding_binding import check, item
from test_wave27b_binding_and_grounding import bind

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim

DEFAULT = "项甲默认指对象甲"
OVERRIDE = "明确指定对象乙时才使用对象乙"
RULE = f"{DEFAULT}；{OVERRIDE}。"


@pytest.mark.parametrize("conditions", [(OVERRIDE,), (DEFAULT, OVERRIDE)])
@pytest.mark.parametrize("kind", ["BOUNDARY", "DEFINITION", "CONDITION"])
def test_complete_override_requires_both_copies_and_the_ordered_assertion(conditions, kind):
    claim = Claim("boundary", RULE, conditions, (OVERRIDE,), scope="标题甲", target="指标甲")
    obligation = item(RULE, kind, DEFAULT)
    assert not bind(obligation, claim)
    for bad in (
        replace(claim, conditions=(OVERRIDE, DEFAULT)),
        replace(claim, conditions=(OVERRIDE.replace("指定", "要求"),)),
        replace(claim, exceptions=(OVERRIDE.replace("使用对象乙", "使用对象甲"),)),
        replace(claim, exceptions=()),
        replace(claim, assertion=DEFAULT),
        replace(claim, assertion=f"{OVERRIDE}；{DEFAULT}。"),
        replace(claim, scope="仅限项甲"),
        replace(claim, formula="项甲"),
        replace(claim, filters=("项甲",)),
    ):
        assert bind(obligation, bad), bad
    peer = Claim("definition", DEFAULT, scope="标题甲", target="指标乙")
    assert bind(obligation, peer, claim)


@pytest.mark.parametrize("padded", [OVERRIDE, " " + OVERRIDE, OVERRIDE + " "])
def test_override_obligation_cannot_borrow_an_exception_across_contexts(padded):
    claim = Claim("definition", RULE, (padded,), (OVERRIDE,), scope="标题甲", target="指标甲")
    obligation = item(RULE, "CONDITION", OVERRIDE)
    assert not bind(obligation, claim)
    assert bind(obligation, replace(claim, exceptions=()))
    assert bind(obligation, claim, replace(claim, scope="标题乙"))
    assert bind(obligation, claim, replace(claim, target="指标乙"))
    assert not bind(obligation, replace(claim, exceptions=(padded,)))
    changed = OVERRIDE.replace("使用对象乙", "使用对象甲")
    for assertion in (RULE.replace(OVERRIDE, changed), f"{OVERRIDE}；{DEFAULT}。"):
        for exceptions in ((), (OVERRIDE,)):
            assert bind(obligation, replace(claim, assertion=assertion, exceptions=exceptions))
    assert bind(obligation, replace(claim, conditions=(changed,)))
    assert bind(obligation, replace(claim, exceptions=(changed,)))
    assert bind(obligation, claim, replace(claim, exceptions=()))


ROW = "| 项甲、项乙、项丙 | 动作甲 |"
TABLE = "| 标签头 | 动作头 |\n| --- | --- |\n" + ROW
LABELS = ("标签头：项甲", "标签头：项乙", "标签头：项丙")


@pytest.mark.parametrize("source", [ROW, TABLE])
@pytest.mark.parametrize("kind", ["CONDITION", "CLASSIFICATION"])
@pytest.mark.parametrize(
    "conditions",
    [
        LABELS,
        ("标签头：项甲、项乙、项丙",),
        ("标签头：项甲或项乙或项丙",),
        ("项甲", "项乙", "项丙"),
    ],
)
def test_ordered_table_alternatives(source, kind, conditions):
    claim = Claim("definition", ROW, conditions, scope="标签头")
    assert not check(source, claim, item(source, kind, "动作甲"))


@pytest.mark.parametrize("kind", ["CONDITION", "CLASSIFICATION"])
def test_table_label_cannot_change_the_row_or_its_scope(kind):
    claim = Claim("definition", ROW, LABELS)
    obligation = item(TABLE, kind, "动作甲")
    for conditions in (
        LABELS[::-1],
        LABELS[:-1],
        (*LABELS, "标签头：项丁"),
        (*LABELS[:-1], "标题乙：项丙"),
        ("标题乙：项甲、项乙、项丙",),
        ("标签头：项甲且项乙且项丙",),
    ):
        assert check(TABLE, replace(claim, conditions=conditions), obligation)
    for bad in (
        replace(claim, scope="仅限项甲"),
        replace(claim, assertion=ROW.replace("动作甲", "动作乙")),
        replace(claim, formula="项甲"),
        replace(claim, filters=("项甲",)),
        replace(claim, exceptions=("项乙",)),
    ):
        assert check(TABLE, bad, obligation)
    plain = replace(claim, conditions=("项甲", "项乙", "项丙"))
    assert check(ROW, replace(plain, scope="仅限项甲"), item(ROW, kind, "动作甲"))
    assert check(TABLE, replace(plain, formula="项甲"), obligation)
    restricted = replace(claim, conditions=("只限项甲：项甲、项乙、项丙",))
    assert check(ROW, restricted, item(ROW, kind, "动作甲"))


@pytest.mark.parametrize("separator", ["、", "/", "或", "或者", ",", "，"])
@pytest.mark.parametrize("kind", ["CLASSIFICATION", "CONDITION"])
@pytest.mark.parametrize("literal", ["项甲", "动作甲"])
def test_table_inventory_authenticates_each_literal(separator, kind, literal):
    source = TABLE.replace("、", separator)
    row = ROW.replace("、", separator)
    claim = Claim("definition", row, LABELS, scope="标签头")
    obligation = item(source, kind, literal)
    assert not bind(obligation, claim)
    plain = replace(claim, conditions=("项甲", "项乙", "项丙"))
    assert not bind(obligation, plain)
    for bad in (
        replace(plain, conditions=plain.conditions[::-1]),
        replace(plain, conditions=plain.conditions[:-1]),
        replace(plain, scope="仅限项甲"),
        replace(plain, assertion=row.replace("动作甲", "动作乙")),
        replace(claim, conditions=LABELS[::-1]),
        replace(claim, conditions=LABELS[:-1]),
        replace(claim, scope="仅限项甲"),
        replace(claim, assertion=row.replace("动作甲", "动作乙")),
        replace(claim, conditions=tuple(v.replace("标签头", "标题乙") for v in LABELS)),
    ):
        assert bind(obligation, bad), bad
    for invalid in (
        source.replace("标签头", "标题乙"),
        source.replace("---", "--"),
        source.replace("项乙", "项甲"),
        source + "\n" + row,
    ):
        assert bind(
            item(invalid, kind, literal), replace(claim, assertion=invalid.splitlines()[-1])
        )


@pytest.mark.parametrize("rendering", ["| 项甲 | 标题甲 |", "项甲 | 标题甲"])
def test_pipe_rendering_keeps_the_single_link_and_applicability(rendering):
    source = "| 项甲 | [标题甲](./doc_a.md) |"
    claim = Claim("reference", rendering, target="对象甲")
    obligation = item(source, "REFERENCE", "标题甲", "对象甲")
    assert not check(source, claim, obligation)
    assert not check(source, claim, item(source, "REFERENCE", "[标题甲](./doc_a.md)", "对象甲"))
    for bad in (
        replace(claim, assertion="标题甲"),
        replace(claim, assertion="项乙 | 标题甲"),
        replace(claim, assertion="项甲 | 标题乙"),
        replace(claim, assertion=source.replace("doc_a", "doc_b")),
        replace(claim, assertion="项甲 | 标题甲标题甲"),
        replace(claim, scope="对象乙"),
        replace(claim, target="对象乙"),
        replace(claim, object_name="对象乙"),
        replace(claim, conditions=("项乙",)),
    ):
        assert check(source, bad, obligation), bad
    for other in (
        source.replace("项甲", "不含项乙时的项甲"),
        source.replace("项甲", "[标题甲](./doc_b.md)"),
        source.replace(" |", "，不得执行动作甲 |", 1),
    ):
        assert check(other, claim, item(other, "REFERENCE", "标题甲", "对象甲"))


@pytest.mark.parametrize("target", ["对象甲", "对象乙"])
def test_reference_requires_consistent_destination_and_complete_first_cell(target):
    source = "| 项甲 | [doc_b.md](./doc_a.md) |"
    claim = Claim("reference", "项甲 | doc_b.md", target=target)
    assert bind(item(source, "REFERENCE", "doc_b.md", "对象甲"), claim)
    consistent = source.replace("doc_a.md", "doc_b.md")
    assert bool(bind(item(consistent, "REFERENCE", "doc_b.md", "对象甲"), claim)) == (
        target != "对象甲"
    )
    link = "[标题甲](./doc_a.md)"
    source = f"| 项甲，禁止执行动作乙 | {link} |"
    obligation = item(source, "REFERENCE", "标题甲", "对象甲")
    assert bind(obligation, replace(claim, assertion=link))
    for assertion in (source, "项甲，禁止执行动作乙 | 标题甲"):
        assert bool(bind(obligation, replace(claim, assertion=assertion))) == (target != "对象甲")


TRIGGER = "当未提供项甲或缺少项乙时"


@pytest.mark.parametrize(
    "statement,owner", [("boundary", "降级动作说明"), ("definition", "回退处理规则")]
)
@pytest.mark.parametrize("modal", ["", "必须"])
@pytest.mark.parametrize("kind,literal", [("CONDITION", TRIGGER), ("BOUNDARY", "执行动作乙")])
def test_negative_trigger_keeps_both_actions_and_owner(statement, owner, modal, kind, literal):
    source = f"{TRIGGER}，{modal}执行动作甲并执行动作乙。"
    claim = Claim(statement, source, (TRIGGER,), target="指标甲", scope="标题甲")
    obligation = item(source, kind, literal, owner)
    assert not check(source, claim, obligation)
    assert not check(source, replace(claim, scope=""), obligation)
    assert check(source, claim, item(source, "EXCEPTION", "执行动作乙", owner, "EXCLUDED"))
    for bad in (
        replace(claim, assertion=source.replace("并执行动作乙", "")),
        replace(claim, assertion=source.replace("未提供", "提供")),
        replace(claim, conditions=(TRIGGER.replace("或", "且"),)),
        replace(claim, conditions=()),
        replace(claim, scope="仅限项甲"),
    ):
        assert check(source, bad, obligation), bad
    assert check(source, claim, item(source, kind, literal, "指标乙的结果"))


@pytest.mark.parametrize("joiner", ["并", "并且", "且"])
@pytest.mark.parametrize("kind,literal", [("CONDITION", TRIGGER), ("BOUNDARY", "执行动作乙")])
def test_coordinated_actions_require_one_explicit_owner(joiner, kind, literal):
    for modal in ("", "必须"):
        source = f"{TRIGGER}，{modal}执行动作甲{joiner}执行动作乙。"
        claim = Claim("boundary", source, (TRIGGER,), scope="标题甲", object_name="指标甲")
        obligation = item(source, kind, literal, "降级动作说明")
        targeted = replace(claim, target="指标甲", object_name="")
        assert not bind(obligation, targeted)
        assert not bind(obligation, claim)
        assert bind(item(source, kind, literal, "指标乙的结果"), claim)
        assert bind(obligation, replace(claim, target="指标乙"))
        assert bind(obligation, targeted, replace(claim, object_name="指标乙"))
        assert bind(obligation, replace(claim, assertion=source.replace(joiner + "执行动作乙", "")))


@pytest.mark.parametrize("phrase", ["粒度组合", "粒度一致", "单位一致", "按相同粒度组合"])
@pytest.mark.parametrize("kind", ["FACT", "DEFINITION", "SCOPE"])
def test_prose_without_a_declared_value_needs_no_measurement_owner(phrase, kind):
    source = f"执行动作甲，检查{phrase}，再执行动作乙。"
    claim = Claim("definition", source, target="指标甲")
    assert not check(source, claim, item(source, kind, phrase, "动作说明"))


def test_grain_prose_cannot_introduce_a_structured_value_or_change_the_compound():
    source = "对象甲检查粒度组合。"
    claim = Claim("definition", source, target="对象甲")
    obligation = item(source, "FACT", "粒度组合", "对象甲")
    assert not check(source, claim, obligation)
    assert check(source, replace(claim, grain="项乙"), obligation)
    assert check(source, replace(claim, assertion="对象甲检查粒度一致。"), obligation)
    assert check(source, replace(claim, target="对象乙"), obligation)


def test_prose_is_local_to_the_fact():
    source = "检查粒度组合。对象乙执行动作乙。"
    claim = Claim("definition", "对象乙执行动作乙。", target="对象乙")
    assert not bind(item(source, "FACT", "执行动作乙", "对象乙"), claim)


@pytest.mark.parametrize("field", ["conditions", "exceptions", "scope", "filters"])
def test_measurement_conflicts_in_every_substituted_field(field):
    source = "指标甲单位为项甲。"
    claim = Claim("definition", source, target="指标甲", unit="项甲")
    conflict = "单位为项乙"
    bad = replace(claim, **{field: conflict if field == "scope" else (conflict,)})
    assert bind(item(source, "FACT", "项甲"), bad)


@pytest.mark.parametrize(
    "declaration,field,value,changed",
    [
        ("粒度为项甲", "grain", "项甲", "项乙"),
        ("按项甲粒度", "grain", "项甲", "项乙"),
        ("保留2位小数", "precision", "2位小数", "3位小数"),
        ("单位为项甲", "unit", "项甲", "项乙"),
        ("单位为“项甲”", "unit", "项甲", "项乙"),
        ("单位为%", "unit", "%", "‰"),
        ("按“项甲”粒度", "grain", "项甲", "项乙"),
    ],
)
def test_declared_measurements_cannot_change_or_disappear(declaration, field, value, changed):
    source = f"指标甲{declaration}。"
    obligation = item(source, "FACT", value)
    claim = Claim("definition", source, target="指标甲", **{field: value})
    assert not check(source, claim, obligation)
    rewritten = source.replace(value, changed)
    assert check(source, replace(claim, assertion=rewritten), obligation)
    contradictory = replace(claim, **{field: changed})
    assert check(source, contradictory, obligation)
    assert bind(obligation, claim, contradictory)
    assert bind(obligation, contradictory, claim)
    assert check(source, Claim("definition", "指标甲。", target="指标甲"), obligation)


def test_peer_measurement_owners_do_not_conflict():
    source = "指标甲单位为项甲。指标乙单位为项乙。"
    claim = Claim("definition", "指标甲单位为项甲。", target="指标甲", unit="项甲")
    assert not bind(item(source, "FACT", "项甲", "指标甲"), claim)
    assert bind(item(source, "FACT", "项甲", "指标甲"), replace(claim, unit="项乙"))
    same_owner_conflict = "指标甲单位为项甲。指标甲单位为项乙。"
    assert bind(item(same_owner_conflict, "FACT", "项甲", "指标甲"), claim)
    unnamed_conflict = "指标甲单位为项甲。单位为项乙。"
    assert bind(item(unnamed_conflict, "FACT", "项甲", "指标甲"), claim)
