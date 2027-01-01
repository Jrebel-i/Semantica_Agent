"""Synthetic evidence and adversarial mutations for Wave 15A binding."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from semantica_agent.semantic_audit.binding import SemanticClaimView as Claim
from semantica_agent.semantic_audit.binding import validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.wire import ResolvedEvidence

DRIFT = ["FORMULA_OR_UNIT_DRIFT"]
INVERTED = ["NEGATION_INVERSION"]


def bind(source, literal, claim, kind="UNIT", subject=None, siblings=(), polarity="REQUIRED"):
    item = ObligationItem(
        id="o", kind=kind, polarity=polarity, source_span=source,
        value_or_operator=literal, applies_to=subject,
    )
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, source)
    return [d.code for d in validate_semantic_binding(
        item, [claim], evidence, related_claims=(claim, *siblings)
    )]


def measured(source, **fields):
    return Claim("boundary", source, target="甲体", object_name="甲体", **fields)


@pytest.mark.parametrize("source,subject", [
    ("| 名称 | 甲体 QZ |", "甲体名称中标示的单位"),
    ("甲体 (QZ)", "甲体的计量单位"),
    ("甲体单位为 QZ", "甲体的单位"),
    ("| 甲体单位 | QZ |", "甲体的单位"),
    ("2. 先统一再合并；默认组合单位为 QZ。", "甲体的默认组合单位"),
    ("| 单位与方向 | QZ；保留方向 |", "甲体单位"),
])
def test_descriptive_measurement_owner(source, subject):
    claim = measured(source, unit="QZ")
    assert bind(source, "QZ", claim, subject=subject) == []
    assert bind(source, "QZ", replace(claim, unit="QR"), subject=subject) == DRIFT
    assert bind(source, "QR", replace(claim, unit="QR"), subject=subject) == DRIFT
    assert bind(source, "QZ", replace(claim, object_name="乙体"), subject=subject) == DRIFT


@pytest.mark.parametrize("source,peer,subject", [
    ("甲体 (QZ)；乙体 (QR)", "乙体", "甲体与乙体的单位"),
    ("甲体 (QR)；乙体 (QZ)", "乙体", "甲体的单位"),
    ("甲体 (QZ)", "甲", "甲体的单位"),
    ("甲体 (QR)；另见 QZ", "乙体", "甲体的单位"),
    ("甲体；备注提及 QZ", "乙体", "甲体的单位"),
    ("甲体 (QZ)", "乙体", "乙体的单位"),
])
def test_ambiguous_or_unrelated_measure(source, peer, subject):
    other = Claim("definition", peer, object_name=peer, target="甲体", unit="QR")
    claim = measured(source, unit="QZ")
    assert bind(source, "QZ", claim, subject=subject, siblings=(other,)) == DRIFT


@pytest.mark.parametrize("source", [
    "甲体 (QR)；甲体 (QZ)", "甲体单位为 QR；甲体备注为 QZ",
    "甲体备注为 QZ", "甲体单位为 QR；甲体单位为 QZ",
    "| 甲体单位 | QZ |\n| 乙体单位 | QR |",
    "| 乙体单位 | QZ |", "甲体单位为 QZ；乙体单位为 QR",
])
@pytest.mark.parametrize("with_peer", [True, False])
def test_source_alone_must_establish_unique_unit(source, with_peer):
    peer = Claim("definition", "乙体", object_name="乙体", unit="QR")
    assert bind(source, "QZ", measured(source, unit="QZ"), subject="甲体的单位",
                siblings=(peer,) if with_peer else ()) == DRIFT


@pytest.mark.parametrize("operand,value", [
    ("以 `key_x` 为粒度", "key_x"), ("`key_x`", "key_x"), ("key_x", "key_x"),
    ("按 key_x 分组", "key_x"),
    ('按 "key_x" 分组', "key_x"), ("per key_x", "per key_x"), ("1 day", "1 day"),
    ("per item", "per item"), ("“key_x”", "key_x"),
])
@pytest.mark.parametrize("subject", ["甲体", "甲体的业务粒度"])
def test_grain_operand(operand, value, subject):
    source = f"- 粒度：{operand}；重复时必须标记。"
    for literal in (value, operand):
        assert bind(source, literal, measured(source, grain=value), "DEFINITION", subject) == []
        for wrong in ("以", "key_y"):
            bad = measured(source, grain=wrong)
            assert bind(source, literal, bad, "DEFINITION", subject) == DRIFT


@pytest.mark.parametrize("source", [
    "粒度：以 `key_x` 或 `key_y` 为粒度", "粒度：`key_x` / `key_y`",
    "粒度：`key_x`，`key_y`", "粒度：key_x，key_y", "粒度：key_x、key_y",
    "粒度：key_x, key_y or key_z", "粒度：key_x，key_y / key_z",
    "粒度：key_x 或 key_y", "粒度：key_x/ key_y",
    "粒度：以 `key_x`，或 `key_y` 为粒度", "甲体；乙体，粒度：以 `key_x` 为业务粒度。",
    "grain: key_x or key_y", "甲体 grain: key_y；乙体 grain: key_x",
    "甲体；乙体 grain: key_x", "乙体 grain: `key_x`",
])
@pytest.mark.parametrize("subject", ["甲体", "甲体的业务粒度"])
def test_ambiguous_or_wrong_grain(source, subject):
    assert bind(source, "key_x", measured(source, grain="key_x"), "DEFINITION", subject) == DRIFT


@pytest.mark.parametrize("prefix", ["", "甲体"])
@pytest.mark.parametrize(
    "operand", ["以 `key_x` 为粒度", "key_x", "按 key_x 分组", '按 "key_x" 分组']
)
@pytest.mark.parametrize("constraint", ["重复时必须标记", "存在重复时必须先确定唯一规则"])
def test_grain_does_not_discharge_other_constraints(prefix, operand, constraint):
    source = f"{prefix}粒度：{operand}；{constraint}。"
    claim = measured(source, grain="key_x", conditions=(constraint,))
    assert not bind(source, "key_x", claim, "DEFINITION", "甲体的粒度")
    for bad in (replace(claim, assertion=source.replace("必须", "不得")),
                replace(claim, conditions=("重复时必须跳过",)),
                replace(claim, conditions=(constraint.split("时")[1],))):
        assert bind(source, "key_x", bad, "DEFINITION", "甲体的粒度")


def test_grain_preserves_both_deduplication_clauses():
    source = "- 粒度：以 `key_x` 为业务粒度；汇总前检查是否重复，存在重复时必须先确定唯一规则。"
    check = "汇总前检查是否重复"
    claim = measured(source, grain="key_x", conditions=(check, "存在重复时必须先确定唯一规则"))
    assert bind(source, "key_x", claim, "DEFINITION", "甲体的业务粒度") == []
    bad = replace(claim, conditions=(check, "必须先确定唯一规则"))
    assert bind(source, "key_x", bad, "DEFINITION", "甲体的业务粒度") == DRIFT


def test_precision_cannot_supply_grain():
    assert bind("甲体 precision 2 decimals", "2 decimals", measured("甲体", grain="2 decimals"),
                "FACT", "甲体") == DRIFT


def sibling(assertion, *, default=True, unit="不适用", kind="definition"):
    rule = SimpleNamespace(statement_type=kind, assertion=assertion, applicable_scope="", unit=unit)
    return Claim.from_rule(rule, defaulted_fields=("unit",) if default else ())


def numeric(source, other, literal="仅在本地时"):
    local = "仅在本地时，直接采用原值，无需重算"
    claim = Claim("exception", local, ("仅在本地时",), ("无需重算",))
    return bind(source + "。" + local, literal, claim, "CONDITION", siblings=(other,))


@pytest.mark.parametrize("literal", ["仅查询总额时", "直接使用本文口径"])
def test_l29_definition_reference_and_local_exception(literal):
    source = (
        "内部 14 项构成、各项金额和占比见[订单结构](./订单结构.md)。"
        "仅查询总额时，直接使用本文口径，无需重算内部细项。"
    )
    visible = "内部 14 项构成、各项金额和占比见订单结构。"

    def recorded(kind, assertion, conditions=(), exceptions=()):
        rule = SimpleNamespace(statement_type=kind, assertion=assertion, applicable_scope="",
                               conditions=conditions, exceptions=exceptions,
                               unit="不适用", precision="不适用", grain="不适用")
        return Claim.from_rule(rule, defaulted_fields=("unit", "precision", "grain"))

    local = recorded("exception", "仅查询总额时，直接使用本文口径，无需重算内部细项。",
                     ("仅查询总额时",), ("无需重算内部细项",))
    definition, reference = recorded("definition", visible), recorded("reference", visible)
    assert bind(source, literal, local, "CONDITION", siblings=(definition, reference)) == []
    assert bind(source, literal, local, "CONDITION", siblings=(reference,)) == DRIFT


def test_numeric_sibling_explicit_identity_must_agree():
    other = replace(sibling("甲体 14 见乙"), target="甲体", object_name="甲体")
    assert numeric("甲体 14 见[乙](p)", other) == []
    assert numeric("甲体 14 见[乙](p)", replace(other, object_name="乙体")) == DRIFT


@pytest.mark.parametrize("label", ["坐标", "区间端点"])
def test_numeric_sequence_preserves_token_boundaries_and_order(label):
    source = f"{label} 10 20"
    assert numeric(source, sibling(source)) == []
    for changed in ("1020", "20 10", "10 21"):
        assert numeric(source, sibling(f"{label} {changed}")) == DRIFT
    assert numeric(source, sibling(source, kind="reference")) == DRIFT
    assert numeric(source, replace(sibling(source), object_name="乙体")) == DRIFT


@pytest.mark.parametrize("literal", ["仅在本地时", "直接采用原值"])
def test_default_provenance_and_projected_label(literal):
    source = "内部 14 项构成、各项说明见[目标名](./目标名.md)"
    visible = "内部 14 项构成、各项说明见目标名"
    assert numeric(source, sibling(visible), literal) == []
    assert numeric(source, sibling(visible, default=False, unit=""), literal) == []
    assert numeric(visible, sibling(visible), literal) == []
    assert numeric(visible, sibling(visible, default=False), literal) == DRIFT
    assert numeric(source, sibling(visible, default=False, unit="QZ"), literal) == DRIFT


@pytest.mark.parametrize("source,assertion", [
    ("甲 14", "甲 15"), ("甲 14%", "甲 14"), ("甲 14", "乙 14"),
    ("甲 14；乙 14", "甲 14"), ("甲 >= 14", "甲 < 14"),
    ("此前甲 14", "目前甲 14"), ("a b 14", "ab 14"), ("a[b](p) 14", "ab 14"),
    ("甲 1 4", "甲 14"), ("甲 14 见 乙", "甲 14 见乙"), ("甲 14 见 [乙](p)", "甲 14 见乙"),
])
def test_sibling_must_preserve_the_same_fact(source, assertion):
    assert numeric(source, sibling(assertion)) == DRIFT


@pytest.mark.parametrize("kind", ["reference", "scenario", "process", "skip", "exception"])
def test_narrative_cannot_own_quantity(kind):
    assert numeric("甲 14", sibling("甲 14", kind=kind)) == DRIFT


@pytest.mark.parametrize("literal,kind", [
    ("某节点不支持操作时", "CONDITION"), ("须标明未应用约束", "FACT"), ("标明未应用约束", "FACT"),
])
def test_embedded_negative_content(literal, kind):
    first = "某节点不支持操作时，不得执行"
    second = "如另行展示，须标明未应用约束"
    source = "保留原值。" + first + "。" + second
    condition = kind == "CONDITION"
    clause = first if condition else second
    claim = Claim("exception", clause, (clause.split("，")[0],), (clause.split("，")[1],))
    assert bind(source, literal, claim, kind) == []
    wrong = clause.replace("不支持", "支持").replace("未应用", "已应用")
    assert bind(source, literal, replace(claim, assertion=wrong), kind) == INVERTED
    assert bind(source, literal, replace(claim, assertion="不得" + clause), kind) == INVERTED
    if condition:
        bad = replace(claim, conditions=("某节点支持操作时",))
        assert bind(source, literal, bad, kind) == INVERTED


FIRST = "条件甲时采用X"
SECOND = "仅条件乙时默认采用Y"
SOURCE = f"- {FIRST}；{SECOND}。"
ALT = Claim("boundary", SOURCE, ("条件甲时", "仅条件乙时"), (SECOND,))


def test_conditional_alternative_both_inventories():
    assert bind(SOURCE, SECOND, ALT, "SCOPE") == []
    secondary = replace(ALT, conditions=("仅条件乙时",))
    assert bind(SOURCE, SECOND, secondary, "SCOPE") == []
    assert bind(SOURCE, SECOND, ALT, "EXCEPTION", polarity="EXCLUDED") == []
    assert bind(SOURCE, SECOND, replace(ALT, exceptions=()), "EXCEPTION", polarity="EXCLUDED")


@pytest.mark.parametrize("bad", [
    replace(ALT, assertion=SOURCE.replace("X", "Y").replace("采用Y。", "采用X。")),
    replace(ALT, assertion=SECOND), replace(ALT, assertion=FIRST),
    replace(ALT, conditions=("条件甲时",)), replace(ALT, exceptions=("另有条件，" + SECOND,)),
    replace(ALT, exceptions=(SECOND + " >= 14",)), replace(ALT, exceptions=(SECOND, "阈值 >= 14")),
    replace(ALT, exceptions=(SECOND.replace("采用", "不得采用"),)),
    replace(ALT, assertion=SOURCE.replace("采用X", "不得采用X")),
])
def test_alternative_cannot_change_scope_or_content(bad):
    assert bind(SOURCE, SECOND, bad, "SCOPE")


def test_unconditional_affirmation_stays_positive():
    source = "必须展示结果"
    for claim in (
        Claim("boundary", "不得展示结果"),
        Claim("boundary", source, exceptions=(source,)),
        Claim("exception", source),
    ):
        assert bind(source, source, claim, "FACT") == INVERTED


@pytest.mark.parametrize("subject", ["甲体的单位", "甲体的粒度"])
def test_neighbour_cannot_supply_implicit_measurement(subject):
    if subject.endswith("单位"):
        source = "备注为 QZ"
        assert bind(source, "QZ", measured(source, unit="QZ"), subject=subject) == DRIFT
    else:
        source = "乙体 grain: key_x"
        assert bind(source, "key_x", measured(source, grain="key_x"), "FACT", subject) == DRIFT


def test_explicit_object_can_own_its_measurement_under_a_different_target():
    source = "甲体 (QZ)"
    claim = replace(measured(source, unit="QZ"), target="乙体")
    assert not bind(source, "QZ", claim, subject="甲体的单位")
    assert bind(source, "QZ", claim, subject="乙体的单位") == DRIFT


@pytest.mark.parametrize("extra", ["；数量 >= 14", "；自 2025-03-02 生效", "；必须保留"])
def test_described_owner_preserves_other_checks(extra):
    source = "甲体 (QZ)" + extra
    bad = measured("甲体 (QZ)" + ("；不得保留" if "必须" in extra else ""), unit="QZ")
    assert bind(source, "QZ", bad, subject="甲体的单位")


@pytest.mark.parametrize("value", ["per node_id", "node_id", "1 day"])
def test_plain_grain_field(value):
    source = f"grain: {value}"
    assert not bind(source, value, measured(source, grain=value), "DEFINITION", "甲体的粒度")


@pytest.mark.parametrize("kind", ["exception", "boundary"])
def test_standalone_disclosure_cannot_flip_embedded_polarity(kind):
    source = "须标明未应用约束"
    assert not bind(source, source, Claim(kind, source), "FACT")
    assert bind(source, source, Claim(kind, "须标明已应用约束"), "FACT") == INVERTED


def test_repetition_within_one_numeric_clause_is_ambiguous():
    owner = "甲 14，乙 14"
    assert numeric(owner, sibling(owner)) == DRIFT


@pytest.mark.parametrize("source", ["甲体 grain: `key_x`", "甲体粒度：以 `key_x` 为业务粒度"])
def test_quoted_field_can_be_structured_without_repeating_markup(source):
    assert not bind(source, "key_x", measured("甲体", grain="key_x"), "DEFINITION", "甲体")


def test_unrelated_table_cell_and_conflicting_measure_are_not_owners():
    source = "| 备注 | QZ |"
    assert bind(source, "QZ", measured(source, unit="QZ"), subject="甲体单位") == DRIFT
    source = "甲体 (QZ)"
    claim = measured(source, unit="QZ")
    peer = replace(claim, unit="QR")
    assert bind(source, "QZ", claim, subject="甲体单位", siblings=(peer,)) == DRIFT
    anonymous = Claim("boundary", source, unit="QZ")
    assert bind(source, "QZ", anonymous, subject="甲体单位") == DRIFT


@pytest.mark.parametrize("left,right", [("“", "”"), ('"', '"'), ("'", "'"), ("「", "」")])
@pytest.mark.parametrize("modal", ["必须", ""])
def test_trigger_in_quotes_does_not_define_an_alternative(left, right, modal):
    first = f"{modal}展示{left}甲时{right}标签"
    trigger = f"{modal}展示{left}乙时"
    second = f"{trigger}{right}说明"
    source = f"{first}；{second}"
    claim = Claim("boundary", source, (trigger,), (second,))
    assert bind(source, second, claim, "FACT") == INVERTED


@pytest.mark.parametrize(
    "word", "准时 按时 及时 随时 同时 暂时 临时 实时 定时 历时 耗时 平时".split()
)
def test_lexical_time_is_not_a_condition(word):
    for modal in ("必须", ""):
        second = f"{modal}{word}结算"
        first = "按时" if word == "准时" else "准时"
        source = f"{modal}{first}交付；{second}"
        claim = Claim("boundary", source, (modal + word,), (second,))
        assert bind(source, second, claim, "FACT") == INVERTED


@pytest.mark.parametrize("conditions,exceptions", [
    ((), ("须标明未应用约束",)), (("某节点不支持操作时",), ("须标明未应用约束",)),
    (("如另行展示",), ("不得执行",)),
])
def test_disclosure_requires_its_own_antecedent_and_exception(conditions, exceptions):
    source = "保留原值。某节点不支持操作时，不得执行。如另行展示，须标明未应用约束"
    claim = Claim("exception", "如另行展示，须标明未应用约束", conditions, exceptions)
    assert bind(source, "须标明未应用约束", claim, "FACT") == INVERTED


def test_contrast_with_quoted_content_and_top_level_triggers():
    first = "明确询问“甲时”或其他来源时"
    second = "仅说“乙时”时"
    branch = second + "默认使用Y"
    source = f"- {first}使用X；{branch}。"
    claim = Claim("boundary", source, (first, second), (branch,))
    assert bind(source, branch, claim, "SCOPE") == []


@pytest.mark.parametrize("trigger", ["必须交付时", "应当展示时", "按时", "准时"])
def test_comma_cannot_turn_modal_or_lexical_time_into_condition(trigger):
    branch = trigger + "，结算"
    source = f"当甲时，交付；{branch}"
    claim = Claim("boundary", source, (trigger,), (branch,))
    assert bind(source, branch, claim, "FACT") == INVERTED


def test_excluded_branch_can_be_represented_separately():
    branch = Claim("exception", SECOND, ("仅条件乙时",), (SECOND,))
    assert bind(SOURCE, SECOND, branch, "EXCEPTION", polarity="EXCLUDED") == []


def test_r2_closing_gaps_and_precision_before_grain():
    # B1: Preceding different entity subject in same sentence cannot supply unit.
    src_b1 = "订单金额，单位为 QZ"
    c_b1 = Claim("boundary", src_b1, target="退款金额", object_name="退款金额", unit="QZ")
    assert bind(src_b1, "QZ", c_b1, subject="退款金额的单位") == DRIFT
    # B2: CJK alternative after quoted grain operand rejected.
    src_b2 = "粒度：按 `key_x` 或用户编号分组"
    c_b2 = Claim("boundary", src_b2, target="甲体", object_name="甲体", grain="key_x")
    assert bind(src_b2, "key_x", c_b2, "DEFINITION", "甲体的业务粒度") == DRIFT
    # B3: Complete comma-bearing condition accepted; consequence-only rejected.
    src_b3 = "甲体粒度：按 key_x 分组；存在重复时，必须先确定唯一规则。"
    ok_b3 = measured(src_b3, grain="key_x", conditions=("存在重复时，必须先确定唯一规则",))
    bad_b3 = measured(src_b3, grain="key_x", conditions=("必须先确定唯一规则",))
    assert bind(src_b3, "key_x", ok_b3, "DEFINITION", "甲体的粒度") == []
    assert bind(src_b3, "key_x", bad_b3, "DEFINITION", "甲体的粒度") == DRIFT
    # B4: Real L29 with full identity fields (object=甲体) accepted.
    src_l29 = (
        "内部 14 项构成、各项说明见[目标名](./目标名.md)。"
        "仅查询总额时，直接使用本文口径，无需重算内部细项。"
    )
    def_l29 = Claim.from_rule(
        SimpleNamespace(
            statement_type="definition",
            assertion="内部 14 项构成、各项说明见目标名。",
            applicable_scope="明细",
            unit="不适用",
            precision="不适用",
            grain="不适用",
            target="甲体",
            object="甲体",
        ),
        defaulted_fields=("unit", "precision", "grain"),
    )
    exc_l29 = Claim.from_rule(
        SimpleNamespace(
            statement_type="exception",
            assertion="仅查询总额时，直接使用本文口径，无需重算内部细项。",
            conditions=["仅查询总额时"],
            exceptions=["无需重算内部细项"],
            applicable_scope="明细",
            unit="不适用",
            precision="不适用",
            grain="不适用",
            target="甲体",
            object="甲体",
        ),
        defaulted_fields=("unit", "precision", "grain"),
    )
    assert bind(src_l29, "仅查询总额时", exc_l29, "CONDITION", siblings=(def_l29,)) == []
    # Regression: precision preceding grain on same entity passes.
    src_m = "Mass (kg), precision 2 decimals, grain per day"
    c_m = Claim(
        "boundary",
        src_m,
        target="Mass",
        object_name="Mass",
        unit="kg",
        precision="2 decimals",
        grain="per day",
    )
    assert bind(src_m, "per day", c_m, "DEFINITION", "Mass") == []
