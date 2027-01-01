"""Verified split qualifications must survive deterministic Stage 2 reduction."""

from types import SimpleNamespace

import pytest

from semantica_agent.modules.distillation import semantic_pipeline, semantic_reduce
from semantica_agent.modules.distillation.business_formula import (
    FormulaClass,
    analyze_business_formula,
)
from semantica_agent.modules.distillation.evidence_identity import (
    Narrative,
    Rule,
    semantic_fingerprint,
)

FORMULA = Rule(
    target="T",
    business_domain="D",
    object="O",
    applicable_scope="S",
    effective_from=None,
    effective_to=None,
    grain="G",
    precision="P",
    unit="U",
    statement_type="formula",
    formula="汇总 col_a",
    assertion="T汇总 col_a，保留甲类作为乙类，不执行丙项。",
    conditions=[],
    exceptions=[],
)
SIBLING = FORMULA.model_copy(
    update=dict(
        statement_type="definition",
        formula=None,
        assertion="保留甲类作为乙类，不执行丙项。",
        conditions=["甲类"],
        exceptions=["不执行丙项"],
    )
)


def reduce_sources(sources, *, defer=False, mentions=None):
    if mentions is None:
        mentions = {
            (source, semantic_fingerprint(rule)): "m1"
            for source, rules in sources.items()
            for rule in rules
        }
    run = SimpleNamespace(config={"reducer_revision": "reduce-tile-v4"})
    return semantic_reduce.reduce_rules_v2(
        sources,
        journal=SimpleNamespace(calls=SimpleNamespace(run=run)),
        defer_cross_target_refs=defer,
        verified_mentions=mentions,
    )


@pytest.mark.parametrize("defer", [False, True])
def test_verified_split_preserves_original_rules(defer):
    assert analyze_business_formula(FORMULA).kind == FormulaClass.INVALID
    representatives, blocked = reduce_sources({"s": [FORMULA, SIBLING]}, defer=defer)
    assert blocked == {}
    assert representatives[semantic_fingerprint(FORMULA)] is FORMULA
    assert analyze_business_formula(FORMULA).kind == FormulaClass.INVALID


def assert_blocked(sources, **kwargs):
    _, blocked = reduce_sources(sources, **kwargs)
    assert blocked["s"] == "UNRESOLVED_REFERENCE"


def test_requires_explicit_verified_evidence_and_single_source():
    sources = {"s": [FORMULA, SIBLING]}
    _, blocked = semantic_reduce.reduce_rules_v2(sources, journal=SimpleNamespace(calls=None))
    assert blocked == {"s": "UNRESOLVED_REFERENCE"}
    assert_blocked({"s": [FORMULA]})
    assert_blocked({"s": [FORMULA], "other": [SIBLING]})
    for duplicate in (SIBLING, FORMULA):
        assert_blocked({**sources, "other": [duplicate]})


@pytest.mark.parametrize("ids", [[], ["m2"], ["m1", "m2"], ["missing"], ["m1"]])
def test_pipeline_requires_one_matching_frozen_mention(ids):
    sources = [{"id": "s", "mentions": [{"mention_id": "m1"}, {"mention_id": "m2"}]}]
    metadata = {
        "s": {
            semantic_fingerprint(FORMULA): {"mention_ids": ["m1"]},
            semantic_fingerprint(SIBLING): {"mention_ids": ids},
        }
    }
    rules = {"s": [FORMULA, SIBLING]}
    run = SimpleNamespace(source="migration", frozen={"project_type": "warehouse"}, task_id="task")
    _, blocked = semantic_pipeline._reduce_verified_rules(
        rules, SimpleNamespace(calls=None), sources, metadata, {}, run
    )
    assert blocked == ({} if ids == ["m1"] else {"s": "UNRESOLVED_REFERENCE"})
    assert_blocked(
        rules, mentions=semantic_pipeline._verified_mentions(sources, metadata, {"s": "review"})
    )
    sources[0]["mentions"].append({"mention_id": "m1"})
    assert_blocked(rules, mentions=semantic_pipeline._verified_mentions(sources, metadata, {}))


@pytest.mark.parametrize(
    "changes",
    [
        {"target": "T2"},
        {"object": "O2"},
        {"business_domain": "D2"},
        {"applicable_scope": "S2"},
        {"effective_from": "2025-01-01"},
        {"effective_to": "2025-12-31"},
        {"grain": "G2"},
        {"unit": "V"},
        {"precision": "Q"},
        {"assertion": "保留丁类作为乙类，不执行丙项。"},
        {"assertion": "不保留甲类作为乙类，不执行丙项。"},
        {"assertion": "保留甲类作为乙类，执行丙项。"},
        {"conditions": ["丁类"]},
        {"conditions": ["保留"]},
        {"conditions": ["作为"]},
        {"conditions": ["类作"]},
        {"conditions": [], "exceptions": ["保留甲类作为乙类", "不执行丙项"]},
        {"conditions": []},
        {"exceptions": ["执行丙项"]},
        {"exceptions": []},
        {"conditions": ["不执行丙项"], "exceptions": ["保留甲类作为乙类"]},
        {"formula": "${dep}"},
    ],
)
def test_incompatible_or_incomplete_sibling_cannot_supply_proof(changes):
    assert_blocked({"s": [SIBLING.model_copy(update=changes), FORMULA]}, defer=True)


def test_all_clauses_can_be_distributed_across_surviving_rules():
    first = SIBLING.model_copy(update={"conditions": ["保留甲类作为乙类"], "exceptions": []})
    second = SIBLING.model_copy(update={"statement_type": "exception", "conditions": []})
    _, blocked = reduce_sources({"s": [first, FORMULA, second]})
    assert blocked == {}
    local = FORMULA.model_copy(update={"exceptions": ["不执行丙项"]})
    assert reduce_sources({"s": [first, local]})[1] == {}
    # Local clauses must still preserve polarity when sibling recovery is needed.
    flipped_exc = FORMULA.model_copy(update={"exceptions": ["保留甲类作为乙类"]})
    peer_no_cond = SIBLING.model_copy(update={"conditions": []})
    assert_blocked({"s": [peer_no_cond, flipped_exc]}, defer=False)
    assert_blocked({"s": [peer_no_cond, flipped_exc]}, defer=True)
    flipped_cond = FORMULA.model_copy(update={"conditions": ["不执行丙项"]})
    peer_no_exc = SIBLING.model_copy(update={"exceptions": []})
    assert_blocked({"s": [peer_no_exc, flipped_cond]}, defer=False)
    assert_blocked({"s": [peer_no_exc, flipped_cond]}, defer=True)


@pytest.mark.parametrize(
    "text, prefix",
    [
        ("汇总 col_b", "汇总 col_a"),
        ("汇总 col_a", "不汇总 col_a"),
        ("汇总 col_a", "汇总 col_ab"),
        ("汇总 col_a", "汇总 col_a.b"),
        ("汇总 col_a", "汇总 col_a + x"),
        ("汇总 col_a + * x", None),
        ("汇总 `col_a", None),
        ("SAVEPOINT sp_1", None),
        ("SELECT col_a FROM t", None),
        ("${dep}", None),
        ("a.col_b", None),
    ],
)
def test_proof_never_repairs_syntax_grounding_or_dependencies(text, prefix):
    rule = FORMULA.model_copy(
        update={"formula": text, "assertion": f"{prefix or text}，{SIBLING.assertion}"}
    )
    assert_blocked({"s": [rule, SIBLING]})


@pytest.mark.parametrize(
    "prefix", ["禁止", "不再", "不得", "严禁", "不能", "不要", "避免", "免于", "不得再进行"]
)
def test_sibling_cannot_reverse_prohibition(prefix):
    rule = FORMULA.model_copy(update={"assertion": f"T{prefix}汇总 col_a，{SIBLING.assertion}"})
    assert_blocked({"s": [rule, SIBLING]})


@pytest.mark.parametrize(
    "suffix",
    [
        "SELECT col_b FROM t", "ＦＲＯＭ t", "WHERE x", "+ * x", "x％y", "x<>y",
        "${dep", "＄｛dep｝", "dep}", "a．b", "a.b", "x != y", "ＳＥＬＥＣＴ x",
    ],
)
def test_repeating_unsafe_qualification_cannot_ground_it(suffix):
    assertion = f"保留甲类作为乙类，{suffix}"
    rule = FORMULA.model_copy(update={"assertion": f"T汇总 col_a，{assertion}"})
    sibling = SIBLING.model_copy(
        update={"assertion": assertion, "conditions": ["甲类", suffix], "exceptions": []}
    )
    assert_blocked({"s": [rule, sibling]})


@pytest.mark.parametrize("kind", ["reference", "skip", "scenario", "process"])
def test_narrative_cannot_supply_structured_qualifications(kind):
    narrative = Narrative(target="T", assertion=SIBLING.assertion, statement_type=kind)
    analysis = analyze_business_formula(FORMULA, verified_siblings=(narrative,))
    assert analysis.kind == FormulaClass.INVALID
    forged = SIBLING.model_copy(update={"statement_type": kind})
    analysis = analyze_business_formula(FORMULA, verified_siblings=(forged,))
    assert analysis.kind == FormulaClass.INVALID


@pytest.mark.parametrize("field", ["unit", "precision"])
@pytest.mark.parametrize("value", [None, "不适用"])
def test_unspecified_measurements_are_compatible(field, value):
    for rule in (FORMULA, SIBLING):
        other = SIBLING if rule is FORMULA else FORMULA
        assert reduce_sources({"s": [rule.model_copy(update={field: value}), other]})[1] == {}


def vote_for_all(monkeypatch, vote):
    def relations(journal, dimension, part, pairs, *args):
        return dict.fromkeys(pairs, vote)

    monkeypatch.setattr(semantic_reduce, "_tiled_relations", relations)


@pytest.mark.parametrize("defer", [False, True])
@pytest.mark.parametrize("name", ["T", "dep"])
def test_only_unique_surviving_nonself_dependency_can_support_formula(monkeypatch, defer, name):
    sibling = SIBLING.model_copy(update={"statement_type": "filter", "formula": f"${{{name}}}"})
    first = SIBLING.model_copy(update={"target": name, "assertion": "甲"})
    second = first.model_copy(update={"assertion": "乙"})
    sources = {"s": [FORMULA, sibling], "a": [first]}
    assert bool(reduce_sources(sources, defer=defer)[1]) == (name == "T")
    sources["b"] = [second]
    vote_for_all(monkeypatch, "COMPLEMENTARY")
    assert_blocked(sources, defer=defer)
    vote_for_all(monkeypatch, "CONTRADICTORY")
    _, blocked = reduce_sources(sources, defer=defer)
    assert blocked["a"] == blocked["b"] == semantic_reduce._CONFLICT
    assert blocked["s"] == "UNRESOLVED_REFERENCE"


def test_shared_split_formula_cannot_replace_self_contained_original(monkeypatch):
    vote_for_all(monkeypatch, "EQUIVALENT")
    complete = FORMULA.model_copy(
        update={"conditions": ["保留甲类作为乙类"], "exceptions": ["不执行丙项"]}
    )
    split = FORMULA
    assert semantic_fingerprint(split) < semantic_fingerprint(complete)
    unresolved = FORMULA.model_copy(update={"target": "X", "formula": "${missing}"})
    for extra in ([], [unresolved]):
        reps, blocked = reduce_sources({"s": [split, SIBLING, *extra], "other": [complete]})
        assert blocked == {"s": "UNRESOLVED_REFERENCE"}
        assert reps[semantic_fingerprint(complete)] is complete


@pytest.mark.parametrize("source", ["s", "other"])
def test_winning_sibling_cannot_absorb_another_mention(monkeypatch, source):
    vote_for_all(monkeypatch, "EQUIVALENT")
    other = SIBLING.model_copy(update={"assertion": FORMULA.assertion})
    winner, loser = sorted([SIBLING, other], key=semantic_fingerprint)
    sources = {"s": [FORMULA, winner]}
    sources.setdefault(source, []).append(loser)
    mentions = {
        ("s", semantic_fingerprint(FORMULA)): "m1",
        ("s", semantic_fingerprint(winner)): "m1",
        (source, semantic_fingerprint(loser)): "m2",
    }
    assert_blocked(sources, mentions=mentions)


@pytest.mark.parametrize("vote", ["EQUIVALENT", "INSUFFICIENT_EVIDENCE", "CONTRADICTORY"])
def test_reviewed_or_superseded_sibling_is_ineligible(monkeypatch, vote):
    vote_for_all(monkeypatch, vote)
    # EQUIVALENT selects the smallest fingerprint. Only the other rule has
    # a verified binding to the formula's source.
    other = SIBLING.model_copy(update={"assertion": FORMULA.assertion})
    winner, loser = sorted([SIBLING, other], key=semantic_fingerprint)
    reps, blocked = reduce_sources({"s": [FORMULA, loser], "other": [winner]})
    if vote == "EQUIVALENT":
        assert reps[semantic_fingerprint(loser)] is winner
    if vote == "CONTRADICTORY":
        assert blocked["s"] == blocked["other"] == semantic_reduce._CONFLICT
    else:
        assert blocked["s"] == "UNRESOLVED_REFERENCE"


def test_full_assertion_still_requires_structural_evidence():
    sibling = SIBLING.model_copy(update={"assertion": FORMULA.assertion})
    assert reduce_sources({"s": [FORMULA, sibling]})[1] == {}
    assert_blocked({"s": [FORMULA, sibling.model_copy(update={"exceptions": []})]})


def test_backtick_dotted_identifier_is_still_verbatim_prose():
    rule = FORMULA.model_copy(
        update={"formula": "汇总 `a.col_b`", "assertion": f"汇总 `a.col_b`，{SIBLING.assertion}"}
    )
    assert reduce_sources({"s": [rule, SIBLING]})[1] == {}
    assert_blocked({"s": [rule.model_copy(update={"formula": "汇总 `a.col_c`"}), SIBLING]})
