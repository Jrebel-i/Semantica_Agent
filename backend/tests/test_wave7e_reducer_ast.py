"""Wave 7E regression cases for SQL formula grouping and relation review."""

import pytest
from test_wave_f_reduce_and_preview import Journal, rule, run

from semantica_agent.modules.distillation import migration_verification as verification
from semantica_agent.modules.distillation import semantic_reduce as reducer
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_identity import semantic_fingerprint


def formula(text, **changes):
    return rule(statement_type="formula", formula=text, **changes)


@pytest.mark.parametrize(
    "left,right",
    [
        ("SUM(a)", "SUM((a))"),
        ("SUM(a)", "sum( a )"),
        ("SUM(a)", "((SUM(+(a))))"),
        ("COUNT(DISTINCT (x))", "count(distinct x)"),
        ("SUM(t.a + b)", "SUM(((b) + (t.a)))"),
        ("SUM((a - b) - c)", "SUM(a - b - c)"),
        ("SUM(a / (b * c))", "SUM((a) / ((b * c)))"),
        ("SUM(CASE WHEN (a > 0) THEN (b) ELSE 0 END)", "SUM(CASE WHEN a>0 THEN b ELSE 0 END)"),
        ("(a + b)", "a + b"),
    ],
)
def test_redundant_syntax_shares_one_original_without_review(left, right):
    journal = Journal()
    originals = [formula(left), formula(right)]
    reps, blocked = run(journal, originals)
    assert not journal.requests and not blocked
    expected = min(originals, key=semantic_fingerprint)
    assert reps == dict.fromkeys(map(semantic_fingerprint, originals), expected)


@pytest.mark.parametrize(
    "left,right",
    [
        ("(a + b) * c", "a + b * c"),
        ("(a - b) - c", "a - (b - c)"),
        ("(a / b) / c", "a / (b / c)"),
        ("(a OR b) AND c", "a OR (b AND c)"),
        ("COUNT(DISTINCT x)", "COUNT(x)"),
        ("SUM(a) FILTER(WHERE b>0)", "SUM(a) FILTER(WHERE b<0)"),
        ("SUM(a / 2)", "SUM(a / 2.0)"),
        ("SUM(a * 1.00)", "SUM(a * 1.0)"),
        ("SUM(t1.a)", "SUM(t2.a)"),
    ],
)
def test_normalization_retains_sql_semantics(left, right):
    trees = [reducer._normalized_formula_ast(text) for text in (left, right)]
    assert all(trees) and trees[0] != trees[1]


@pytest.mark.parametrize(
    "left,right",
    [
        ("SUM(a+b)", "SUM(b-a)"),
        ("SUM((a+b)+c)", "SUM((a+b)+d)"),
        ("SUM((a+b)+c)", "SUM((x+y)+z)"),
        ("SUM((a+b)+c)", "SUM((a+b)-c)"),
        ("SUM((a*b)*c)", "SUM(a*(b*d))"),
        ("SUM(a)", "SUM(DISTINCT a)"),
        ("AVG(a)", "AVG(DISTINCT a)"),
        ("SUM(a)", "AVG((a))"),
        ("SUM(a)", "SUM(b)"),
        ("SUM(t1.a)", "SUM(t2.a)"),
        ("SUM(a - b)", "SUM(b - a)"),
        ("SUM(a / b)", "SUM(b / a)"),
        ("SUM(a) / SUM(b)", "SUM(b) / SUM(a)"),
        ("SUM(a) / 2", "SUM(a) / 2.0"),
        ("SUM(a * 0.10)", "SUM(a * 0.11)"),
        ("COUNT(x)", "COUNT(DISTINCT (x))"),
        ("SUM(CASE WHEN a>0 THEN b ELSE 0 END)", "SUM(CASE WHEN a>=0 THEN b ELSE 0 END)"),
        ("SUM(CASE WHEN a=1 THEN b ELSE 0 END)", "SUM(CASE WHEN a=2 THEN b ELSE 0 END)"),
        ("a - b", "b - a"),
        ("a / b", "b / a"),
        ("a / 2", "a / 2.0"),
        ("SUM(a) FILTER(WHERE b>0)", "SUM(a) FILTER(WHERE b<0)"),
    ],
)
def test_incompatible_operands_block_both_origins_without_review(left, right):
    journal = Journal()
    _, blocked = run(journal, [formula(left), formula(right)])
    assert blocked == dict.fromkeys("01", reducer._CONFLICT)
    assert not journal.requests


@pytest.mark.parametrize(
    "left,right",
    [
        ("MIN(a)", "MIN(DISTINCT a)"),
        ("MAX(a)", "MAX(DISTINCT a)"),
        ("SUM((a+b)*c)", "SUM(a+b*c)"),
        ("SUM(a * (1 + 4))", "SUM(a * (2 + 3))"),
        ("2 ^ 3 ^ 2", "(2 ^ 3) ^ 2"),
        ("(a + b) * c", "a + b * c"),
        ("(a - b) - c", "a - (b - c)"),
        ("(a / b) / c", "a / (b / c)"),
        *[
            tuple(f"SUM(CASE WHEN {p} THEN b ELSE 0 END)" for p in predicates)
            for predicates in [
                ("a IN (1,2)", "a IN (2,1)"),
                ("a=1 AND b=1", "b=1 AND a=1"),
                ("a=1 OR b=1", "b=1 OR a=1"),
            ]
        ],
        ("SUM(a)", "SUM(a) + 0"),
        ("SUM(t.a)", "SUM(a)"),
        ("SUM((a + b) + c)", "SUM(a + (b + c))"),
        ("SUM(a * (b * c))", "SUM((a * b) * c)"),
        ("SUM(a)", "SUM(COALESCE(a, 0))"),
        ("SUM(a + b)", "SUM(a) + SUM(b)"),
        ("SUM(a * 1.0)", "SUM(a * 1.00)"),
        ("SUM(a)", "SUM(a) * 1"),
        ("SUM(CASE WHEN a=b THEN x ELSE 0 END)", "SUM(CASE WHEN b=a THEN x ELSE 0 END)"),
    ],
)
def test_uncertain_rewrites_require_three_independent_votes(left, right):
    journal = Journal()
    reps, blocked = run(journal, [formula(left), formula(right)])
    assert not blocked and len(reps) == 2
    roles = sorted(role for role, _, _ in journal.requests)
    assert roles == ["primary", "verifier_1", "verifier_2"]
    assert all(payload["pairs"] == [sorted(reps)] for _, _, payload in journal.requests)


def test_unrepresentable_exponent_preserves_reference_check_after_voting():
    journal = Journal()
    _, blocked = run(journal, [formula("a / 1e9999999999999999999999"), formula("a / 1")])
    assert blocked == {"0": "UNRESOLVED_REFERENCE"}
    assert len(journal.requests) == 3


@pytest.mark.parametrize("count", [788, 789])
@pytest.mark.parametrize("other", ["SUM(a)+0", "SUM(t.a)", "SUM(b)"])
def test_large_group_verdict_and_unique_tree_comparisons(count, other, monkeypatch):
    journal = Journal()
    compare = reducer._incompatible_ast
    comparisons = []

    def counted(left, right):
        comparisons.append((left, right))
        return compare(left, right)

    monkeypatch.setattr(reducer, "_incompatible_ast", counted)
    rules = [formula(other if i % 2 else "SUM(a)", assertion=str(i)) for i in range(count)]
    _, blocked = run(journal, rules)
    reason = reducer._CONFLICT if other == "SUM(b)" else reducer._LIMIT
    assert blocked == dict.fromkeys(map(str, range(count)), reason)
    assert not journal.requests
    assert len(comparisons) == 1


@pytest.mark.parametrize("revision", [None, "reduce-tile-v1"])
@pytest.mark.parametrize(
    "left,right",
    [("SUM(t1.a)", "SUM(t2.a)"), ("a ^ b ^ c", "(a ^ b) ^ c"), ("a / 2", "a / 2.0")],
)
def test_frozen_pair_receipt_replays(revision, left, right):
    journal = Journal(legacy=revision is None)
    config = journal.calls.run.config
    if revision:
        config["reducer_revision"] = revision
    originals = [formula(left), formula(right)]
    rules = {semantic_fingerprint(r): r for r in originals}
    origins = {key: {str(i)} for i, key in enumerate(rules)}
    keys = sorted(rules)
    payload = reducer._payload("formulas_and_grains", keys, [tuple(keys)], rules, origins)
    relations = ((*keys, "COMPLEMENTARY"),)
    receipt = (records.digest(keys), records.digest(payload), tuple(keys), relations)
    receipts = {receipt: set(verification._ROLES)}
    assert verification._complete_reductions(config, rules, origins, receipts)
    reps, blocked = run(journal, originals)
    assert reps == rules and not blocked
    assert len(journal.requests) == 3
    assert all(d == receipt[0] and records.digest(p) == receipt[1] for _, d, p in journal.requests)


def test_frozen_tile_checkpoint_uses_original_revision():
    journal = Journal(output=904)
    assert journal.calls.run.config["reducer_revision"] == "reduce-tile-v4"
    assert {"reduce-tile-v1", "reduce-tile-v2", "reduce-tile-v3"} <= set(reducer.TILED_REVISIONS)
    assert {"reduce-tile-v2", "reduce-tile-v3"} <= set(reducer.AST_V2_REVISIONS)
    assert "reduce-tile-v1" not in reducer.AST_V2_REVISIONS
    journal.calls.run.config["reducer_revision"] = "reduce-tile-v1"
    journal.verdict = lambda *args: "EQUIVALENT"
    run(journal, [rule(i) for i in range(6)])
    leaves = [p for role, _, p in journal.requests if role == "primary"]
    survivors = [min(p["rules"]) for p in leaves[:2]]
    assert journal.requests[-1][1] == records.digest(
        ["reduce-tile-v1", "core_definitions", "root", survivors, [survivors]]
    )


def test_formula_only_assertions_share_a_cluster_but_prose_requires_review():
    journal = Journal()
    rules = [formula(text, assertion=text) for text in ("SUM(a)", "SUM((a))")]
    rules.append(formula("SUM(a)", assertion="a > 0"))
    reps, blocked = run(journal, rules)
    assert not blocked and len(journal.requests) == 3
    assert reps[semantic_fingerprint(rules[0])] == reps[semantic_fingerprint(rules[1])]
    assert all(len(payload["pairs"]) == 1 for _, _, payload in journal.requests)


def test_mixed_group_only_skips_the_proven_pair():
    journal = Journal()
    rules = [formula(text) for text in ("SUM(a)", "AVG(a)", "SUM(a) + 0")]
    _, blocked = run(journal, rules)
    assert blocked == dict.fromkeys("01", reducer._CONFLICT)
    expected = {tuple(sorted(map(semantic_fingerprint, [r, rules[2]]))) for r in rules[:2]}
    assert len(journal.requests) == 3
    for _, _, payload in journal.requests:
        assert set(map(tuple, payload["pairs"])) == expected
