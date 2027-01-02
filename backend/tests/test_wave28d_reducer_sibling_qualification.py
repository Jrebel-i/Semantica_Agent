"""Source-local qualification evidence must leave reducer identities intact."""

from types import SimpleNamespace

import pytest

from semantica_agent.modules.distillation import semantic_reduce
from semantica_agent.modules.distillation.business_formula import (
    FormulaClass,
    analyze_business_formula,
)
from semantica_agent.modules.distillation.evidence_identity import Rule, semantic_fingerprint

CLAUSE = "保留负值作为原值"
FORMULA = Rule(
    target="指标甲",
    object="指标甲",
    business_domain="域甲",
    applicable_scope="范围甲",
    effective_from=None,
    effective_to=None,
    grain="时间甲",
    unit="单位甲",
    precision="精度甲",
    statement_type="formula",
    formula="按 col_a 汇总",
    assertion=f"指标甲按 col_a 汇总，{CLAUSE}。",
    conditions=[],
    exceptions=[],
)
FACET = FORMULA.model_copy(
    update=dict(
        statement_type="definition", formula=None, object="指标甲负值处理", conditions=[CLAUSE]
    )
)


def reduce_pair(sibling, *, formula=FORMULA, source="s1", mention="m1", extra=()):
    sources = {"s1": [formula, *extra]}
    sources.setdefault(source, []).append(sibling)
    mentions = {
        (s, semantic_fingerprint(rule)): "m1" for s, rules in sources.items() for rule in rules
    }
    mentions[source, semantic_fingerprint(sibling)] = mention
    run = SimpleNamespace(config={"reducer_revision": "reduce-tile-v4"})
    return semantic_reduce.reduce_rules_v2(
        sources, journal=SimpleNamespace(calls=SimpleNamespace(run=run)), verified_mentions=mentions
    )


@pytest.mark.parametrize("facet", ["指标甲负值处理", "指标甲汇总口径"])
def test_verified_facet_proves_missing_affirmative_clause(facet):
    sibling = FACET.model_copy(update={"object": facet})
    assert analyze_business_formula(FORMULA).kind == FormulaClass.INVALID
    assert (
        analyze_business_formula(FORMULA, verified_siblings=(sibling,)).kind
        == FormulaClass.BUSINESS_COMPOSITION
    )
    reps, blocked = reduce_pair(sibling)
    assert blocked == {}
    for rule in (FORMULA, sibling):
        assert reps[semantic_fingerprint(rule)] is rule


@pytest.mark.parametrize(
    "changes",
    [
        {"target": "指标乙"},
        {"business_domain": "域乙"},
        {"applicable_scope": "范围乙"},
        {"effective_from": "2025-01-01"},
        {"effective_to": "2025-12-31"},
        {"grain": "时间乙"},
        {"unit": "单位乙"},
        {"precision": "精度乙"},
        {"object": "指标乙"},
        {"object": "指标甲与指标乙汇总口径"},
        {"object": "指标甲乙"},
        {"statement_type": "enum"},
        {"statement_type": "formula"},
        {"formula": "1 + 2"},
        {"assertion": CLAUSE},
        {"assertion": FORMULA.assertion.replace("col_a", "col_ a")},
        {"assertion": FORMULA.assertion.replace("col_a", "col_b")},
        {"assertion": FORMULA.assertion.replace(CLAUSE, "不" + CLAUSE)},
        {"conditions": ["不" + CLAUSE]},
        {"conditions": [], "exceptions": [CLAUSE]},
        {"conditions": []},
        {"conditions": ["保留"]},
        {"conditions": ["原值"]},
        {"conditions": [CLAUSE], "exceptions": ["不" + CLAUSE]},
    ],
)
def test_incompatible_or_incomplete_facet_cannot_supply_evidence(changes):
    _, blocked = reduce_pair(FACET.model_copy(update=changes))
    assert blocked == {"s1": "UNRESOLVED_REFERENCE"}


@pytest.mark.parametrize("binding", [{"source": "s2"}, {"mention": "m2"}, {"mention": ""}])
def test_requires_same_source_and_verified_mention(binding):
    assert reduce_pair(FACET, **binding)[1] == {"s1": "UNRESOLVED_REFERENCE"}


@pytest.mark.parametrize("kind", ["filter", "boundary", "exception"])
def test_surviving_rules_can_own_an_exact_operand(kind):
    sibling = FACET.model_copy(
        update={"statement_type": kind, "conditions": ["负值"], "unit": "不适用"}
    )
    assert reduce_pair(sibling)[1] == {}


def test_same_target_sibling_can_supply_a_formula_facet():
    formula = FORMULA.model_copy(update={"object": "指标甲汇总口径"})
    sibling = FACET.model_copy(update={"object": "指标甲"})
    assert reduce_pair(sibling, formula=formula)[1] == {}
    competing = formula.model_copy(update={"object": "指标乙"})
    assert reduce_pair(sibling, formula=competing)[1] == {"s1": "UNRESOLVED_REFERENCE"}


def test_only_exact_context_can_supply_negative_clause():
    assertion = FORMULA.assertion[:-1] + "，不执行甲项。"
    formula = FORMULA.model_copy(update={"assertion": assertion})
    facet = FACET.model_copy(update={"assertion": assertion, "exceptions": ["不执行甲项"]})
    assert reduce_pair(facet, formula=formula)[1] == {"s1": "UNRESOLVED_REFERENCE"}
    exact = facet.model_copy(update={"object": "指标甲", "conditions": []})
    assert reduce_pair(facet, formula=formula, extra=[exact])[1] == {}


@pytest.mark.parametrize(
    "assertion, condition",
    [
        (f"指标乙按 col_a 汇总，{CLAUSE}。", CLAUSE),
        (f"指标甲按 col_a 汇总，指标乙{CLAUSE}。", "指标乙" + CLAUSE),
        (f"指标甲按 col_a 汇总，不{CLAUSE}。", "不" + CLAUSE),
    ],
)
def test_identical_assertions_do_not_override_subject_or_polarity(assertion, condition):
    formula = FORMULA.model_copy(update={"assertion": assertion})
    sibling = FACET.model_copy(update={"assertion": assertion, "conditions": [condition]})
    assert reduce_pair(sibling, formula=formula)[1] == {"s1": "UNRESOLVED_REFERENCE"}


def test_revision_and_object_specific_representatives_are_preserved():
    assert semantic_reduce.REDUCER_REVISION == "reduce-tile-v4"
    exact = FACET.model_copy(update={"object": "指标甲"})
    reps, blocked = reduce_pair(FACET, extra=[exact])
    assert blocked == {}
    for rule in (exact, FACET):
        assert reps[semantic_fingerprint(rule)] is rule


def test_formula_conflicts_are_isolated_by_object():
    first = FORMULA.model_copy(update={"formula": "SUM(col_a)", "assertion": "SUM(col_a)"})
    second = first.model_copy(update={"formula": "SUM(col_b)", "assertion": "SUM(col_b)"})
    assert reduce_pair(second, formula=first)[1] == {"s1": "规则存在冲突，需回读双方原文"}
    other = second.model_copy(update={"object": FACET.object})
    assert reduce_pair(other, formula=first)[1] == {}


def qualification_pair(clause, *, condition=None):
    assertion = f"指标甲按 col_a 汇总，{clause}。"
    return FORMULA.model_copy(update={"assertion": assertion}), FACET.model_copy(
        update={"assertion": assertion, "conditions": [condition or clause]}
    )


@pytest.mark.parametrize(
    "clause",
    [
        "负值由指标乙保留",
        "对指标乙保留负值作为原值",
        "保留负值仅适用于指标乙",
        "保留负值作为原值且指标乙按零值处理",
        "指标甲与指标乙保留负值",
    ],
)
def test_facet_requires_one_owner_throughout_clause(clause):
    formula, facet = qualification_pair(clause)
    assert reduce_pair(facet, formula=formula)[1] == {"s1": "UNRESOLVED_REFERENCE"}


@pytest.mark.parametrize(
    "clause",
    [
        "负值切忌计入",
        "负值禁用",
        "负值禁 止计入",
        "负值严禁计入",
        "负值不可计入",
        "负值不得计入",
        "负值不予计入",
    ],
)
def test_prohibition_cannot_be_an_affirmative_facet(clause):
    formula, facet = qualification_pair(clause)
    assert reduce_pair(facet, formula=formula)[1] == {"s1": "UNRESOLVED_REFERENCE"}


@pytest.mark.parametrize("owner", ["exact", "formula"])
@pytest.mark.parametrize("negative", ["不保留负值作为原值", "不得保留负值"])
def test_satisfied_exception_still_contradicts_facet(owner, negative):
    formula, facet = qualification_pair(f"{CLAUSE}，{negative}", condition=CLAUSE)
    exact = facet.model_copy(
        update={"object": "指标甲", "conditions": [], "exceptions": [negative]}
    )
    if owner == "formula":
        formula = formula.model_copy(update={"exceptions": [negative]})
    extra = [exact] if owner == "exact" else []
    assert reduce_pair(facet, formula=formula, extra=extra)[1] == {"s1": "UNRESOLVED_REFERENCE"}


@pytest.mark.parametrize(
    "suffix", ["且空值按零值处理", "并将空值设为零值", "或改为零值", "且仅在期末生效"]
)
def test_operand_cannot_prove_compound_qualification(suffix):
    formula, facet = qualification_pair(CLAUSE + suffix, condition="负值")
    assert reduce_pair(facet, formula=formula)[1] == {"s1": "UNRESOLVED_REFERENCE"}


@pytest.mark.parametrize(
    "field,first,second", [("unit", "单位甲", "单位乙"), ("precision", "精度甲", "精度乙")]
)
@pytest.mark.parametrize("owner", ["指标甲负值处理", "指标甲"])
def test_only_jointly_compatible_contributors_can_complete_proof(field, first, second, owner):
    clause = "空值按零值处理"
    formula, facet = qualification_pair(f"{CLAUSE}，{clause}", condition=CLAUSE)
    formula = formula.model_copy(update={field: "不适用"})
    facet = facet.model_copy(update={"object": owner, field: first})
    other = facet.model_copy(
        update={"object": "指标甲空值处理", "conditions": [clause], field: second}
    )
    assert reduce_pair(other, formula=formula, extra=[facet])[1] == {"s1": "UNRESOLVED_REFERENCE"}
    compatible = other.model_copy(update={"object": "指标甲取值规则", field: first})
    assert reduce_pair(compatible, formula=formula, extra=[facet, other])[1] == {}


@pytest.mark.parametrize(
    "label", ["指标甲正负值处理", "指标甲正负号处理", "指标甲正负值口径", "指标甲符号处理"]
)
def test_signed_value_labels_can_prove_retention(label):
    formula, facet = qualification_pair("正负值均保留")
    assert reduce_pair(facet.model_copy(update={"object": label}), formula=formula)[1] == {}


@pytest.mark.parametrize(
    "assertion", [FORMULA.assertion + " ", FORMULA.assertion.replace("，", "， ")]
)
def test_assertion_spacing_preserves_facet_proof(assertion):
    assert reduce_pair(FACET.model_copy(update={"assertion": assertion}))[1] == {}


def test_complete_condition_can_prove_two_target_owned_predicates():
    formula, facet = qualification_pair(CLAUSE + "且空值按零值处理")
    assert reduce_pair(facet, formula=formula)[1] == {}


def test_signed_value_retention_conflicts_with_negative_value_exception():
    formula, facet = qualification_pair("正负值均保留，负值不保留", condition="正负值均保留")
    exact = facet.model_copy(
        update={"object": "指标甲", "conditions": [], "exceptions": ["负值不保留"]}
    )
    assert reduce_pair(facet, formula=formula, extra=[exact])[1] == {"s1": "UNRESOLVED_REFERENCE"}


def test_partial_measurements_can_jointly_supply_one_unit_and_precision():
    clause = "空值按零值处理"
    formula, facet = qualification_pair(f"{CLAUSE}，{clause}", condition=CLAUSE)
    formula = formula.model_copy(update={"unit": None, "precision": "不适用"})
    first = facet.model_copy(update={"precision": None})
    second = facet.model_copy(
        update={"unit": "不适用", "object": "指标甲空值处理", "conditions": [clause]}
    )
    assert reduce_pair(second, formula=formula, extra=[first])[1] == {}


def test_facet_cannot_resolve_an_object_specific_dependency():
    formula = FORMULA.model_copy(
        update={"target": "指标乙", "formula": "${指标甲}", "assertion": "${指标甲}"}
    )
    definition = FACET.model_copy(update={"conditions": []})
    assert reduce_pair(definition, formula=formula)[1] == {"s1": "UNRESOLVED_REFERENCE"}
    exact = definition.model_copy(update={"object": formula.object})
    assert reduce_pair(exact, formula=formula)[1] == {}


def test_shared_fingerprint_cannot_lend_a_facet_to_one_origin():
    _, blocked = reduce_pair(FACET, source="s2", extra=[FACET])
    assert blocked == {"s1": "UNRESOLVED_REFERENCE"}


@pytest.mark.parametrize("vote", ["INSUFFICIENT_EVIDENCE", "EQUIVALENT", "CONTRADICTORY"])
def test_reviewed_or_consolidated_facet_cannot_supply_a_proof(monkeypatch, vote):
    def relations(journal, dimension, part, pairs, *args):
        return dict.fromkeys(pairs, vote)

    monkeypatch.setattr(semantic_reduce, "_tiled_relations", relations)
    other = FACET.model_copy(update={"assertion": CLAUSE})
    _, blocked = reduce_pair(FACET, extra=[other])
    if vote == "CONTRADICTORY":
        assert blocked == {"s1": semantic_reduce._CONFLICT}
    else:
        assert blocked == {"s1": "UNRESOLVED_REFERENCE"}


def test_identifier_prose_without_summary_uses_the_same_proof():
    assertion = f"指标甲汇总 col_a，{CLAUSE}。"
    formula = FORMULA.model_copy(update={"formula": "汇总 col_a", "assertion": assertion})
    sibling = FACET.model_copy(update={"assertion": assertion})
    assert reduce_pair(sibling, formula=formula)[1] == {}


def test_cross_sentence_competing_subject_blocks_facet_proof():
    competing = f"指标甲按 col_a 汇总。指标乙按日统计，{CLAUSE}。"
    formula = FORMULA.model_copy(update={"assertion": competing})
    exact = FACET.model_copy(
        update={"object": "指标甲", "assertion": competing, "conditions": ["指标乙按日统计"]}
    )
    facet = FACET.model_copy(update={"assertion": competing, "conditions": [CLAUSE]})
    assert reduce_pair(facet, formula=formula, extra=[exact])[1] == {"s1": "UNRESOLVED_REFERENCE"}
    same_owner = f"指标甲按 col_a 汇总。指标甲按日统计，{CLAUSE}。"
    formula_ok = FORMULA.model_copy(update={"assertion": same_owner})
    exact_ok = FACET.model_copy(
        update={"object": "指标甲", "assertion": same_owner, "conditions": ["指标甲按日统计"]}
    )
    facet_ok = FACET.model_copy(update={"assertion": same_owner, "conditions": [CLAUSE]})
    assert reduce_pair(facet_ok, formula=formula_ok, extra=[exact_ok])[1] == {}


def test_signed_symbol_contradiction_blocks_facet_proof():
    formula, facet = qualification_pair("正负号均保留，负号不保留", condition="正负号均保留")
    exact = facet.model_copy(
        update={"object": "指标甲", "conditions": [], "exceptions": ["负号不保留"]}
    )
    assert reduce_pair(facet, formula=formula, extra=[exact])[1] == {"s1": "UNRESOLVED_REFERENCE"}


def test_negative_number_role_and_nested_facet_label_recover():
    assertion = "指标甲按时间甲汇总 col_a，保留负数作为项甲扣减，不再次翻转符号。"
    formula = FORMULA.model_copy(
        update={
            "formula": "按时间甲汇总 col_a",
            "assertion": assertion,
            "exceptions": ["不再次翻转符号"],
        }
    )
    facet = FACET.model_copy(
        update={
            "object": "指标甲负数的项甲处理",
            "assertion": assertion,
            "conditions": ["负数"],
        }
    )
    assert reduce_pair(facet, formula=formula)[1] == {}
