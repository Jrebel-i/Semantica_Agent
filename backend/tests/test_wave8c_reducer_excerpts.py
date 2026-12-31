"""Frozen reducer requests, receipt replay and three-model decisions."""

from contextlib import nullcontext
from hashlib import sha256
from itertools import combinations
from types import SimpleNamespace

import pytest
from test_wave_f_reduce_and_preview import Journal

from semantica_agent.modules.distillation import migration_verification as verification
from semantica_agent.modules.distillation import semantic_reduce as reducer
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_identity import (
    Rule,
    evidence_fingerprint,
    semantic_fingerprint,
    statement_data,
)
from semantica_agent.modules.distillation.semantic_verify import PROMPTS


def _rules(count=5):
    return {
        str(i): [
            Rule(
                target="Alpha",
                business_domain="Beta",
                object="Gamma",
                applicable_scope="Delta",
                effective_from=None,
                effective_to=None,
                statement_type="definition",
                assertion=f"Facet {i}",
                formula=None,
                unit="U",
                precision="P",
                grain="G",
                conditions=[],
                exceptions=[],
            )
        ]
        for i in range(count)
    }


class RecordingJournal(Journal):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.request_sizes = {}
        self.receipts = {}

    def run_call(self, **spec):
        self.request_sizes[spec["role"]] = len(spec["request_bytes"])
        result = super().run_call(**spec)
        assert spec["candidate_digest"] == records.digest(self.requests[-1][2])
        rows = result[0]["relations"]
        receipt = (
            spec["group_digest"],
            spec["candidate_digest"],
            tuple(spec["inputs"]),
            tuple((row["left_id"], row["right_id"]) for row in rows),
        )
        self.receipts.setdefault(receipt, {})[spec["role"]] = tuple(row["relation"] for row in rows)
        return result


def _replay(journal, by_source, texts=None):
    rules = {semantic_fingerprint(r): r for (r,) in by_source.values()}
    origins = {semantic_fingerprint(r): {key} for key, (r,) in by_source.items()}
    return verification._complete_reductions(
        journal.calls.run.config, rules, origins, journal.receipts, source_texts=texts
    )


def test_frozen_relation_prompt():
    assert sha256(PROMPTS[4].encode()).hexdigest() == (
        "634243c2bf51aba03d7297b1d6b914a5dfbc41a19487428e88ad791723e46f91"
    )


@pytest.mark.parametrize("explicit", [False, True])
def test_tile_origins_only(explicit):
    journal = RecordingJournal(output=904)
    rules = _rules()
    texts = {key: f"Excerpt {key} " + "λ" * 500 for key in rules} | {"other": "unrelated"}
    journal.source_texts = {"0": "wrong"} if explicit else texts
    kwargs = {"source_texts": texts} if explicit else {}
    reps, blocked = reducer.reduce_rules_v2(rules, journal=journal, **kwargs)
    assert len(reps) == 5 and not blocked
    assert len(journal.requests) > 3
    for _, _, payload in journal.requests:
        ids = set().union(*payload["source_ids"].values())
        assert ids < set(rules)
        assert payload["source_excerpts"] == {key: texts[key][:240] for key in ids}
        assert set(payload["relation_definitions"]) == {
            "COMPLEMENTARY",
            "EQUIVALENT",
            "DISTINCT_SCOPE",
            "DISTINCT_PERIOD",
            "CONTRADICTORY",
            "INSUFFICIENT_EVIDENCE",
        }


@pytest.mark.parametrize(
    "revision", [None, "reduce-tile-v1", "reduce-tile-v2", "reduce-tile-v3", "reduce-tile-v4"]
)
def test_request_bytes_and_receipt_reconstruction(revision):
    journal = RecordingJournal()
    config = journal.calls.run.config
    assert config["reducer_revision"] == "reduce-tile-v4"
    config["reducer_revision"] = revision
    by_source = _rules(2)
    texts = {key: f"Excerpt {key}" for key in by_source}
    journal.source_texts = texts
    rules = {semantic_fingerprint(r): r for (r,) in by_source.values()}
    origins = {semantic_fingerprint(r): {k} for k, (r,) in by_source.items()}
    keys = sorted(rules)
    pairs = list(combinations(keys, 2))
    expected = dict(
        dimension="core_definitions",
        rules={k: statement_data(rules[k]) for k in keys},
        source_ids={k: sorted(origins[k]) for k in keys},
        pairs=pairs,
    )
    assert reducer.reduce_rules_v2(by_source, journal=journal) == (rules, {})
    if revision == "reduce-tile-v3":
        expected.update(
            relation_definitions=reducer._V3_RELATION_DEFINITIONS, source_excerpts=texts
        )
    elif revision == "reduce-tile-v4":
        expected.update(
            relation_definitions=reducer._RELATION_DEFINITIONS,
            comparison_context=reducer._comparison_context(keys, pairs, rules, origins),
            source_excerpts=texts,
        )
    assert len(journal.requests) == 3
    for _, group, payload in journal.requests:
        assert group == records.digest(keys)
        assert records.encoded(payload) == records.encoded(expected)
    receipt = (records.digest(keys), records.digest(expected), tuple(keys), tuple(pairs))
    receipts = journal.receipts
    assert verification._complete_reductions(config, rules, origins, receipts, source_texts=texts)
    if revision in ("reduce-tile-v3", "reduce-tile-v4"):
        assert not verification._complete_reductions(
            config, rules, origins, receipts, source_texts={"0": "changed"}
        )
        expected.pop("source_excerpts")
        omitted = (receipt[0], records.digest(expected), *receipt[2:])
        assert not verification._complete_reductions(
            config, rules, origins, {omitted: receipts[receipt]}, source_texts=texts
        )
        expected.pop("relation_definitions")
        expected.pop("comparison_context", None)
        downgraded = (receipt[0], records.digest(expected), *receipt[2:])
        assert not verification._complete_reductions(
            config, rules, origins, {downgraded: receipts[receipt]}, source_texts=texts
        )


@pytest.mark.parametrize("revision", ["reduce-tile-v1", "reduce-tile-v2"])
def test_historical_tile_checkpoint_is_bound_to_original_revision(revision):
    journal = RecordingJournal(output=904)
    journal.calls.run.config["reducer_revision"] = revision
    journal.verdict = lambda *args: "EQUIVALENT"
    rules = _rules(6)
    reducer.reduce_rules_v2(rules, journal=journal, source_texts=dict.fromkeys(rules, "text"))
    leaves = [p for role, _, p in journal.requests if role == "primary"]
    survivors = [min(p["rules"]) for p in leaves[:2]]
    assert journal.requests[-1][1] == records.digest(
        [revision, "core_definitions", "root", survivors, [survivors]]
    )
    assert all(set(p) == {"dimension", "rules", "source_ids", "pairs"} for p in leaves)


@pytest.mark.parametrize("revision", ["reduce-tile-v2", "reduce-tile-v3"])
def test_formula_normalization_preserved_for_execution_and_receipts(revision):
    journal = RecordingJournal()
    config = journal.calls.run.config
    config["reducer_revision"] = revision
    rules = {}
    for i, text in enumerate(("SUM(a)", "SUM((a))")):
        rules[str(i)] = [
            _rules(1)["0"][0].model_copy(
                update={"statement_type": "formula", "formula": text, "assertion": text}
            )
        ]
    reps, blocked = reducer.reduce_rules_v2(rules, journal=journal)
    assert not blocked and len(reps) == 2
    assert len(set(map(semantic_fingerprint, reps.values()))) == 1
    assert not journal.requests
    originals = {semantic_fingerprint(r): r for (r,) in rules.values()}
    origins = {semantic_fingerprint(r): {key} for key, (r,) in rules.items()}
    assert verification._complete_reductions(config, originals, origins, {})


def test_match_receipts_keeps_role_votes_and_loads_only_comparison_origins(monkeypatch):
    rules = _rules(3)
    rules["2"] = [rules["2"][0].model_copy(update={"target": "Other"})]
    rules["3"] = [rules["0"][0].model_copy(update={"display_label": "完整名称"})]
    texts = {key: f"Facet {key}" for key in rules}
    texts["1"] = "Uses rawColumn"
    journal = RecordingJournal()
    journal.verdict = lambda a, b, role: "COMPLEMENTARY" if role == "primary" else "DISTINCT_SCOPE"
    journal.factory = SimpleNamespace(begin=lambda: nullcontext(None))
    monkeypatch.setattr(reducer, "_excerpt_restrictions", lambda db, run: {"rawcolumn"})
    reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    assert journal.requests[0][2]["source_excerpts"] == {k: texts[k] for k in "03"}
    assert len(journal.requests[0][2]["rules"]) == 2

    rows = []
    ids = list(rules)
    batch = verification.BatchSemanticExtractV2(
        core_definitions=[
            dict(id=k, source_id=k, quote=texts[k], rule=r) for k, (r,) in rules.items()
        ],
        formulas_and_grains=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
        source_coverage=[dict(source_id=k, rule_ids=[k]) for k in ids],
    )

    def add(stage, role, result, inputs=ids, group=None, candidate=None):
        rows.append(
            SimpleNamespace(
                stage=stage,
                role=role,
                protocol_version=verification.PROTOCOL_V3,
                result=result,
                inputs=inputs,
                checksum=records.digest(result),
                repair_round=0,
                group_digest=group or records.digest(inputs),
                candidate_digest=candidate,
            )
        )

    add("extract", "primary", batch.model_dump())
    for i, role in enumerate(verification._ROLES[1:], 1):
        add(f"inv_{i}", role, dict(inventories=[dict(source_id=k, obligations=[]) for k in ids]))
        add(
            f"audit_{i}",
            role,
            dict(verdicts=[dict(source_id=k, verdict="PASS") for k in ids]),
            candidate=records.digest(batch.subset(ids)),
        )
    for (group, candidate, inputs, pairs), votes in journal.receipts.items():
        for stage, role in verification._REDUCTION_ROLES.items():
            result = dict(
                relations=[
                    dict(left_id=a, right_id=b, relation=v)
                    for (a, b), v in zip(pairs, votes[role], strict=True)
                ]
            )
            add(stage, role, result, list(inputs), group, candidate)

    def load(db, run, keys):
        assert keys == set("013")
        return {k: texts[k] for k in keys}

    monkeypatch.setattr(verification, "_reduction_sources", load)
    monkeypatch.setattr(verification, "verified_request_ids", lambda *args: ())
    verified = {k: {(semantic_fingerprint(r), ())} for k, (r,) in rules.items()}
    models = dict(zip(verification._ROLES, "abc", strict=True))

    def matches(receipts):
        return verification._match_receipts(
            None, journal.calls.run, receipts, verified, models, dispatched=set()
        )

    assert matches(rows)
    assert not matches(rows[:-1])
    assert not matches([*rows, rows[-1]])


def test_receipt_sources_come_from_checked_frozen_spans(monkeypatch):
    anchor = dict(
        project_id="p",
        doc_id="d",
        version_id="v",
        parser_version="1",
        section_id="s",
        start_line=1,
        end_line=1,
        start_offset=1,
        end_offset=5,
    )
    key = evidence_fingerprint(anchor, "text")
    run = SimpleNamespace(project_id="p", run_id="r", frozen={"a_snapshot_ref": "snapshot"})
    db = SimpleNamespace(execute=lambda query: [(key, anchor)])
    data = dict(
        parser_version="1",
        content_sha256="hash",
        lines=[dict(line_no=1, section_id="s", text="[text]")],
    )
    monkeypatch.setattr(verification, "snapshot_catalog", lambda *args: {"d": ("v", "checksum")})
    monkeypatch.setattr(verification, "verified_payload", lambda *args: data)
    assert verification._reduction_sources(db, run, {key}) == {key: "text"}
    data["lines"][0]["text"] = "[edit]"
    with pytest.raises(ValueError):
        verification._reduction_sources(db, run, {key})


@pytest.mark.parametrize("constraint", ["payload", "audit"])
def test_excerpts_tile_cleanly_under_tight_windows_and_replay_deterministically(constraint):
    rules = {records.digest(k): v for k, v in _rules(5).items()}
    texts = dict.fromkeys(rules, "仅在审批通过后计入本月有效申请总数。跨月以审批日期为准。" * 4)
    base = RecordingJournal(payload=64000)
    reducer.reduce_rules_v2(rules, journal=base)
    full = RecordingJournal(payload=64000)
    reducer.reduce_rules_v2(rules, journal=full, source_texts=texts)
    assert "source_excerpts" in full.requests[0][2]
    base_bytes = len(records.encoded(base.requests[0][2]))
    full_bytes = len(records.encoded(full.requests[0][2]))
    tight = (
        RecordingJournal(payload=(base_bytes + full_bytes) // 2)
        if constraint == "payload"
        else RecordingJournal(
            audit_target_input=(base.request_sizes["verifier_1"] + full.request_sizes["verifier_1"])
            // 2
        )
    )
    _, blocked = reducer.reduce_rules_v2(rules, journal=tight, source_texts=texts)
    assert not blocked
    assert len(tight.requests) > 3  # tiled into smaller groups that keep excerpts
    assert all("source_excerpts" in req[2] for req in tight.requests)
    assert _replay(tight, rules, texts)
    # Forged excerpt-free receipt cannot pass replay when deterministic excerpts fit.
    assert not _replay(base, rules, texts)


def test_deterministic_tile_excerpt_cap_omits_and_replays_cleanly():
    rules = {records.digest(k): v for k, v in _rules(18).items()}
    texts = dict.fromkeys(rules, "A" * 240)
    journal = RecordingJournal(payload=64000)
    _, blocked = reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    assert not blocked
    assert "source_excerpts" not in journal.requests[0][2]
    assert _replay(journal, rules, texts)


def test_incomplete_cross_leaf_equivalence_rejected_by_both_reducer_and_replay():
    rules = _rules(6)
    journal = RecordingJournal(output=904)
    journal.verdict = lambda a, b, role: "EQUIVALENT"
    _, blocked = reducer.reduce_rules_v2(rules, journal=journal)
    assert len(blocked) == 6
    assert not _replay(journal, rules)


@pytest.mark.parametrize("revision", ["reduce-tile-v1", "reduce-tile-v2", "reduce-tile-v3"])
@pytest.mark.parametrize("count,output", [(3, 32000), (3, 624), (6, 904), (5, 904)])
def test_replay_compatible_votes_and_tiled_checkpoints(revision, count, output):
    journal = RecordingJournal(output=output)
    journal.calls.run.config["reducer_revision"] = revision
    rules = _rules(count)
    leaf_pairs = set()
    if count == 6:
        keys = sorted(semantic_fingerprint(r) for (r,) in rules.values())
        for tile in (keys[:3], keys[3:]):
            leaf_pairs.update(combinations(tile, 2))

    def verdict(a, b, role):
        if (a, b) in leaf_pairs:
            return "EQUIVALENT"
        return "COMPLEMENTARY" if role == "verifier_2" else "DISTINCT_SCOPE"

    journal.verdict = verdict
    assert not reducer.reduce_rules_v2(rules, journal=journal)[1]
    assert _replay(journal, rules)
    receipt, votes = journal.receipts.popitem()
    assert not _replay(journal, rules)
    journal.receipts[("invalid", *receipt[1:])] = votes
    assert not _replay(journal, rules)
    if leaf_pairs:
        journal.receipts.popitem()
        journal.receipts[receipt] = votes
        leaf = next(iter(journal.receipts.values()))
        leaf["verifier_1"] = ("COMPLEMENTARY",) * 3
        assert not _replay(journal, rules)


@pytest.mark.parametrize(
    "value",
    [
        'password = "s3cr3t"',
        "token: 'abc123'",
        'api_key="..."',
        '"pwd": "abc"',
        'client_secret: "short"',
        "Bearer abc",
        "a_zone/private",
        r"zone-a\private",
        "zone_a%2Fprivate",
        "raw_column",
        "按 raw_column 汇总",
        "doc_secret",
        "sda_sa_abc",
    ],
)
def test_omit_unsafe_span_without_changing_business_text(value):
    texts = {"0": value, "1": "Approved requests count once"}
    journal = RecordingJournal()
    rules = _rules(2)
    reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    assert journal.requests[0][2]["source_excerpts"] == {"1": texts["1"]}
    assert _replay(journal, rules, texts)


@pytest.mark.parametrize(
    "output,intervals",
    [
        (624, [(1, 13), (2, 4), (4, 6), (11, 11)]),
        (
            1744,
            [
                (1, 13),
                (1, 2),
                (2, 4),
                (2, 3),
                (3, 9),
                (6, 8),
                (7, 13),
                (7, 12),
                (8, 12),
                (8, 13),
                (9, 13),
                (11, 11),
            ],
        ),
    ],
)
def test_matrix_replay_with_partial_period_overlap(output, intervals):
    rules = _rules(len(intervals))
    for i, (start, stop) in enumerate(intervals):
        rule = rules[str(i)][0]
        rules[str(i)] = [
            rule.model_copy(
                update={
                    "effective_from": f"2025-01-{start:02}",
                    "effective_to": f"2025-01-{stop:02}",
                }
            )
        ]
    journal = RecordingJournal(output=output)
    assert not reducer.reduce_rules_v2(rules, journal=journal)[1]
    assert len(journal.receipts) >= 3
    assert _replay(journal, rules)
    # Keep the checkpoint but drop one comparison and recompute the payload hash.
    for _, group, payload in journal.requests:
        if len(payload["pairs"]) > 1 and len(payload["rules"]) > 2:
            receipt = next(key for key in journal.receipts if key[0] == group)
            _, _, inputs, edges = receipt
            votes = journal.receipts.pop(receipt)
            shorter = dict(payload, pairs=edges[:-1])
            fake = (group, records.digest(shorter), inputs, edges[:-1])
            journal.receipts[fake] = {role: values[:-1] for role, values in votes.items()}
            assert not _replay(journal, rules)
            del journal.receipts[fake]
            journal.receipts[receipt] = votes
            break
    else:
        pytest.fail("Expected a multi-pair checkpoint")
    (_, checksum, keys, pairs), votes = journal.receipts.popitem()
    invalid = records.digest(
        [reducer.REDUCER_REVISION, "core_definitions", "cross", 0, 99, keys, pairs]
    )
    journal.receipts[invalid, checksum, keys, pairs] = votes
    assert not _replay(journal, rules)


def test_reject_sensitive_text_before_truncation():
    journal = RecordingJournal()
    texts = {
        "0": "x" * 237 + " password=" + "x" * 16,
        "1": "SELECT a.b FROM a",
        "2": "safe",
        "3": "Bearer " + "z" * 24,
        "4": "sk-" + "x" * 32,
    }
    reducer.reduce_rules_v2(_rules(), journal=journal, source_texts=texts)
    assert journal.requests[0][2]["source_excerpts"] == {"2": "safe"}


@pytest.mark.parametrize("revision", [None, "reduce-tile-v1", "reduce-tile-v2"])
def test_historical_disagreement_still_blocks_for_review(revision):
    journal = RecordingJournal()
    journal.calls.run.config["reducer_revision"] = revision
    journal.verdict = lambda a, b, voter: "CONTRADICTORY" if voter == "verifier_2" else "EQUIVALENT"
    assert reducer.reduce_rules_v2(_rules(2), journal=journal)[1] == dict.fromkeys(
        "01", reducer._REVIEW
    )


@pytest.mark.parametrize("role", ["verifier_1", "verifier_2"])
@pytest.mark.parametrize(
    "majority,vote,reason",
    [
        ("COMPLEMENTARY", "COMPLEMENTARY", None),
        ("DISTINCT_PERIOD", "EQUIVALENT", None),
        ("CONTRADICTORY", "CONTRADICTORY", reducer._CONFLICT),
        ("COMPLEMENTARY", "CONTRADICTORY", reducer._REVIEW),
        ("CONTRADICTORY", "INSUFFICIENT_EVIDENCE", reducer._REVIEW),
        ("COMPLEMENTARY", "INSUFFICIENT_EVIDENCE", reducer._REVIEW),
    ],
)
def test_five_distinct_facets(role, majority, vote, reason):
    journal = RecordingJournal()
    journal.verdict = lambda a, b, voter: vote if role == voter else majority
    rules = _rules()
    reps, blocked = reducer.reduce_rules_v2(rules, journal=journal)
    assert len(reps) == 5 and len(journal.requests) == 3
    assert all(len(p["pairs"]) == 10 for _, _, p in journal.requests)
    assert blocked == (dict.fromkeys(rules, reason) if reason else {})
    assert _replay(journal, rules) == (reason is None)
