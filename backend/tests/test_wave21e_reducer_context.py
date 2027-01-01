"""Wave 21-E. Closed structural evidence and frozen v4 receipt replay."""

import json
from contextlib import nullcontext
from hashlib import sha256
from itertools import combinations
from types import SimpleNamespace

import pytest
from test_wave8c_reducer_excerpts import RecordingJournal, _replay, _rules

from semantica_agent.modules.distillation import migration_verification as verification
from semantica_agent.modules.distillation import semantic_reduce as reducer
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation.evidence_identity import Rule, evidence_fingerprint


def _filter(assertion, *conditions, target="Alpha"):
    fields = _rules(1)["0"][0].model_dump()
    fields.update(
        target=target, statement_type="filter", assertion=assertion, conditions=list(conditions)
    )
    return Rule(**fields)


@pytest.fixture
def evidence(monkeypatch):
    # Keep the historical five-rule payload exactly 5,237 bytes.
    lines = [""] * 15 + ["| predicate | scope |", "| --- | --- |"]
    rules, anchors = {}, {}
    for n, operand in enumerate(("a", "a", "b", "b", None), 18):
        if operand:
            op = "<=" if n % 2 == 0 else ">="
            predicate = f"private_table.{operand}_field {op} synthetic_scalar_expression(17)"
            text = f"| {predicate} | example only |"
            rule = _filter(predicate, predicate, "example only")
        else:
            n = 39
            lines.extend([""] * 17)
            prose = "inherits outer constraints"
            text = f"- {prose}"
            rule = _filter(prose, prose)
        lines.append(text)
        anchor = dict(
            project_id="p",
            doc_id="private.md",
            version_id="v",
            parser_version="1",
            section_id="sec_4" if operand else "sec_8",
            start_line=n,
            end_line=n,
            start_offset=None,
            end_offset=None,
        )
        key = evidence_fingerprint(anchor, text)
        anchors[key] = anchor
        rules[key] = [rule]
    data = dict(
        parser_version="1",
        content_sha256="hash",
        lines=[
            dict(line_no=i, section_id="sec_4" if i < 39 else "sec_8", text=t)
            for i, t in enumerate(lines, 1)
        ],
    )
    monkeypatch.setattr(verification, "snapshot_catalog", lambda *a: {"private.md": ("v", "hash")})
    monkeypatch.setattr(verification, "verified_payload", lambda *a: data)
    manifest = json.dumps(
        {
            "documents": {
                "private.md": dict(version_id="v", snapshot_sha256="hash", file_path="example.md")
            }
        }
    )
    db = SimpleNamespace(
        execute=lambda query: anchors.items(),
        scalars=lambda query: [],
        scalar=lambda query: manifest,
    )
    frozen = dict(
        a_snapshot_ref="snapshot",
        release_id="release",
        manifest_digest=sha256(manifest.encode()).hexdigest(),
    )
    run = SimpleNamespace(project_id="p", run_id="r", frozen=frozen)
    texts = verification._reduction_sources(db, run, set(rules), structural=True)
    return rules, texts, db, run


def test_closed_context_and_replay(evidence, monkeypatch):
    rules, texts, db, run = evidence
    journal = RecordingJournal()
    journal.factory = SimpleNamespace(begin=lambda: nullcontext(db))
    vars(journal.calls.run).update(vars(run))
    monkeypatch.setattr(reducer, "_excerpt_restrictions", lambda *args: set())
    assert not reducer.reduce_rules_v2(rules, journal=journal, source_texts=dict(texts))[1]
    assert len(journal.requests) == 3
    payload = journal.requests[0][2]
    assert payload["comparison_context"] == {
        "roles": "RRRRR",
        "row_indices": [0, 1, 3, 4],
        "same_table_groups": [[0, 1, 3, 4]],
        "same_operand_pairs": [[0, 3], [1, 4]],
        "opposite_bound_pairs": [[0, 3], [1, 4]],
        "inherited_constraint_indices": [2],
        "distinct_facet_pairs": [[0, 1], [0, 4], [1, 3], [3, 4]],
        "same_op_pairs": [[0, 1], [3, 4]],
    }
    prose = list(rules)[-1]
    assert payload["source_excerpts"] == {prose: texts[prose]}
    assert len(records.encoded(payload)) == 5515
    for token in (b"private_table", b"a_field", b"b_field", b"synthetic_scalar", b"private.md"):
        assert token not in records.encoded(payload["comparison_context"])
    assert _replay(journal, rules, texts)
    assert not _replay(journal, rules, dict(texts))  # No verified table coordinates.
    (group, _, keys, edges), votes = journal.receipts.popitem()
    payload["comparison_context"]["opposite_bound_pairs"].pop()
    journal.receipts[group, records.digest(payload), keys, edges] = votes
    assert not _replay(journal, rules, texts)


def test_resume_and_replay_original_v4_without_capability(evidence, monkeypatch):
    rules, texts, _, _ = evidence
    journal = RecordingJournal()
    journal.calls.run.run_id = "old"
    keys = sorted(reducer.semantic_fingerprint(r) for (r,) in rules.values())
    db = SimpleNamespace(scalars=lambda query: [records.digest(keys)])
    journal.factory = SimpleNamespace(begin=lambda: nullcontext(db))
    monkeypatch.setattr(reducer, "_excerpt_restrictions", lambda *args: set())
    assert journal.calls.run.config["reducer_revision"] == "reduce-tile-v4"
    assert not reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)[1]
    assert len(journal.requests) == 3
    for _, group, payload in journal.requests:
        assert group == records.digest(keys)
        assert payload["comparison_context"] == {"roles": "RRRRR"}
        # Captured on 55fdac7 before enabling structural comparisons.
        assert len(records.encoded(payload)) == 5237
        assert (
            records.digest(payload)
            == "c233749b1c81e25b41ff2ab382ec679abe3b8255469334eb80fe0205f35431aa"
        )
    assert _replay(journal, rules, texts)


@pytest.mark.parametrize("output", [32000, 904])
def test_all_pairs_still_require_three_votes(evidence, output):
    rules, texts, _, _ = evidence
    journal = RecordingJournal(output=output)
    keys = sorted(reducer.semantic_fingerprint(r) for (r,) in rules.values())
    edge = (keys[0], keys[3])
    journal.verdict = lambda a, b, role: (
        "INSUFFICIENT_EVIDENCE" if role == "verifier_2" and (a, b) == edge else "COMPLEMENTARY"
    )
    _, blocked = reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    for role in ("primary", "verifier_1", "verifier_2"):
        pairs = [tuple(pair) for r, _, p in journal.requests if r == role for pair in p["pairs"]]
        assert sorted(pairs) == list(combinations(keys, 2))
    source = {reducer.semantic_fingerprint(r): s for s, (r,) in rules.items()}
    assert blocked == {source[k]: reducer._REVIEW for k in edge}
    assert not _replay(journal, rules, texts)


def test_tiled_replay_rejects_changed_capability(evidence):
    rules, texts, _, _ = evidence
    journal = RecordingJournal(output=904)
    assert not reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)[1]
    assert len(journal.receipts) > 1
    assert _replay(journal, rules, texts)
    legacy = _legacy_receipts(journal, rules)
    original = journal.receipts.copy()
    journal.receipts = legacy
    assert _replay(journal, rules, texts)
    journal.receipts = original
    journal.receipts.popitem()
    key, votes = legacy.popitem()
    journal.receipts[key] = votes
    assert not _replay(journal, rules, texts)


@pytest.mark.parametrize(
    "text,expected",
    [
        ("inherited outer constraint", True),
        ("继承上级约束", True),
        ("不继承外层条件", False),
        ("不应继承外层条件", False),
        ("禁止自动继承上级条件", False),
        ("是否继承外层条件", False),
        ("取消继承外层条件", False),
        ("doesn't inherit outer constraints", False),
        ("doesn’t inherit outer constraints", False),
        ("not inherit outer constraints", False),
        ("inherit outer?", False),
        ("inherit outer constraints？", False),
        ("may inherit outer constraints", False),
        ("inherited outer constraint x <= 1", False),
        ("| x <= 1 | inherited outer constraint |", False),
    ],
)
def test_only_affirmative_prose_filters_show_inheritance(text, expected):
    other = "independent clause"
    rules = {"a": [_filter(text, text)], "b": [_filter(other, other)]}
    journal = RecordingJournal()
    reducer.reduce_rules_v2(rules, journal=journal, source_texts={"a": text, "b": other})
    ctx = journal.requests[0][2]["comparison_context"]
    assert ("inherited_constraint_indices" in ctx) is expected


def test_single_grounded_condition_with_note():
    rule = _filter("x >= 2", "illustration", "x >= 2")
    assert reducer._facet_signature(rule) == ("x", ">=")
    rule = _filter("scope", "x >= 2", "example only")
    assert reducer._facet_signature(rule, ["| x >= 2 | note | "]) == ("x", ">=")


@pytest.mark.parametrize(
    "assertion,conditions",
    [
        ("x > 1", ["x > 1", "y < 2"]),
        ("x > 1", ["x > 1", "x <= 1"]),
        ("x > 1 OR y < 2", ["x > 1 OR y < 2", "example only"]),
        ("x > 1 OR y < 2", ["x > 1", "example only"]),
        ("x > 10", ["x > 1", "example only"]),
        ("x > f(2", ["x > f(2", "example only"]),
        ("x > 1", ["| x > 1 | y 非空 |", "example only"]),
        ("x > 1", ["| x > 1 | another clause |", "example only"]),
        ("x > 1", ["x > 1", "y IS NULL"]),
        ("x > 1", ["x > 1", "unrelated clause"]),
    ],
)
def test_ambiguous_or_ungrounded_facets_are_unknown(assertion, conditions):
    assert reducer._facet_signature(_filter(assertion, *conditions)) is None


@pytest.mark.parametrize(
    "secondary", ["z REGEXP q", "a ＝ 1", "a ＜ 1", "a ＞ 1", "a ≤ 1", "a ≥ 1", "a ≠ 1", "y 非空"]
)
def test_secondary_source_predicates_preclude_facets(secondary):
    rule = _filter("x > y", "x > y", "example only")
    assert reducer._facet_signature(rule, [f"| x > y | {secondary} | "]) is None
    assert reducer._facet_signature(rule, [secondary]) is None


@pytest.mark.parametrize("path", ["example.pdf", "example.docx", None])
def test_only_frozen_markdown_has_table_coordinates(evidence, path):
    rules, texts, db, run = evidence
    manifest = db.scalar(None).replace('"example.md"', json.dumps(path))
    db.scalar = lambda query: manifest
    run.frozen["manifest_digest"] = sha256(manifest.encode()).hexdigest()
    restored = verification._reduction_sources(db, run, set(rules), structural=True)
    assert restored == texts and texts.tables and not restored.tables


def _legacy_receipts(journal, rules):
    originals = {reducer.semantic_fingerprint(r): r for (r,) in rules.values()}
    legacy = {}
    for (group, _, keys, edges), votes in journal.receipts.items():
        payload = next(p for _, g, p in journal.requests if g == group)
        origins = {k: set(ids) for k, ids in payload["source_ids"].items()}
        context = reducer._comparison_context(keys, edges, originals, origins)
        checksum = records.digest(dict(payload, comparison_context=context))
        legacy[reducer._restore_checkpoint(group), checksum, keys, edges] = votes
    return legacy


def test_resume_and_replay_choose_one_capability_across_groups():
    rules = {
        f"{target}{n}": [_filter(f"x > {n}", f"x > {n}", "example only", target=target)]
        for target in ("Alpha", "Beta")
        for n in (1, 2)
    }
    journal = RecordingJournal()
    reducer.reduce_rules_v2(rules, journal=journal)
    assert len(journal.receipts) == 2 and _replay(journal, rules)
    legacy = _legacy_receipts(journal, rules)
    first = next(iter(legacy))
    resumed = RecordingJournal()
    resumed.calls.run.run_id = "old"
    db = SimpleNamespace(scalars=lambda query: [first[0]])
    resumed.factory = SimpleNamespace(begin=lambda: nullcontext(db))
    reducer.reduce_rules_v2(rules, journal=resumed)
    assert resumed.receipts == legacy and _replay(resumed, rules)
    del journal.receipts[next(iter(journal.receipts))]
    journal.receipts[first] = legacy[first]
    assert not _replay(journal, rules)


def test_five_rule_budget_keeps_dissent_on_nonrepresentative(evidence):
    rules, texts, _, _ = evidence
    sources = {reducer.semantic_fingerprint(r): s for s, (r,) in rules.items()}
    keys = sorted(sources)
    journal = RecordingJournal(payload=5237)

    def verdict(a, b, role):
        if (a, b) == (keys[0], keys[1]):
            return "EQUIVALENT"
        if (a, b) == (keys[1], keys[4]) and role == "verifier_2":
            return "INSUFFICIENT_EVIDENCE"
        return "COMPLEMENTARY"

    journal.verdict = verdict
    _, blocked = reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    assert len(journal.receipts) > 1
    for role in verification._ROLES:
        edges = [tuple(e) for r, _, p in journal.requests if role == r for e in p["pairs"]]
        assert sorted(edges) == list(combinations(keys, 2))
    assert blocked == {sources[keys[i]]: reducer._REVIEW for i in (0, 1, 4)}
    assert not _replay(journal, rules, texts)

    # Rebuild the old survivor-only root with valid checksums and unanimous votes.
    journal.verdict = lambda a, b, role: verdict(a, b, "primary")
    journal.receipts.clear()
    reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    assert _replay(journal, rules, texts)
    (_, _, inputs, pairs), votes = journal.receipts.popitem()
    assert list(inputs) == keys and (keys[1], keys[4]) in pairs
    survivors = [k for k in keys if k != keys[1]]
    edges = [edge for edge in pairs if keys[1] not in edge]
    originals = {reducer.semantic_fingerprint(r): r for (r,) in rules.values()}
    origins = {k: {s} for k, s in sources.items()}
    dimension = journal.requests[0][2]["dimension"]
    revision = reducer.REDUCER_REVISION
    payload = reducer._payload(
        dimension,
        survivors,
        edges,
        originals,
        origins,
        revision=revision,
        excerpts=reducer._source_excerpts(texts, texts),
        sources=texts,
    )
    group = records.digest([revision, dimension, "root", survivors, edges])
    receipt = (
        reducer._context_checkpoint(group),
        records.digest(payload),
        tuple(survivors),
        tuple(edges),
    )
    journal.receipts[receipt] = dict.fromkeys(votes, ("COMPLEMENTARY",) * len(edges))
    assert not _replay(journal, rules, texts)


def test_matrix_keeps_cross_edges_for_equivalent_leaf_members(evidence):
    rules, texts, _, _ = evidence
    journal = RecordingJournal(output=904)
    keys = sorted(reducer.semantic_fingerprint(r) for (r,) in rules.values())
    journal.verdict = lambda a, b, role: (
        "EQUIVALENT" if (a, b) == tuple(keys[:2]) else "COMPLEMENTARY"
    )
    assert not reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)[1]
    edges = [edge for *_, pairs in journal.receipts for edge in pairs]
    assert sorted(edges) == list(combinations(keys, 2))
    assert _replay(journal, rules, texts)


def test_incomplete_context_budget_blocks_group(evidence, monkeypatch):
    rules, texts, _, _ = evidence
    monkeypatch.setattr(reducer, "MAX_REDUCE_TILES", 1)
    journal = RecordingJournal(payload=5237)
    _, blocked = reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    assert blocked == dict.fromkeys(rules, reducer._LIMIT)
    assert not _replay(journal, rules, texts)


def test_match_receipts_binds_capability_to_original_dispatch(evidence, monkeypatch):
    rules, texts, db, run = evidence
    journal = RecordingJournal()
    run.config = journal.calls.run.config
    models = dict(zip(verification._ROLES, "012", strict=True))
    ids = list(rules)
    rows = []
    dispatched = set()

    def add(stage, role, result, inputs=ids, group=None, candidate="", body=b""):
        group = group or records.digest(inputs)
        protocol = verification.PROTOCOL_V3
        wire = sha256(body).hexdigest()
        token = f"attempt-{stage}"
        key = records.request_id(run.run_id, token, stage)
        dispatched.add((key, f"{key}/model/1"))
        checkpoint = records.digest(
            [
                run.frozen,
                records._execution_config(run.config),
                stage,
                protocol,
                role,
                0,
                group,
                candidate,
                wire,
            ]
        )
        rows.append(
            records.BatchRecord(
                run_id=run.run_id,
                stage=stage,
                role=role,
                state="verified",
                digest=checkpoint,
                protocol_version=protocol,
                repair_round=0,
                inputs=inputs,
                result=result,
                checksum=records.digest(result),
                group_digest=group,
                candidate_digest=candidate,
                request_ids=[key],
                attempts=[
                    dict(
                        fenced_dispatch=True,
                        model=models[role],
                        request=token,
                        request_id=key,
                        request_sha256=wire,
                    )
                ],
            )
        )

    batch = verification.BatchSemanticExtractV2(
        core_definitions=[],
        formulas_and_grains=[],
        exceptions_and_boundaries=[],
        filters_and_exclusions=[
            dict(id=k, source_id=k, quote=texts[k], rule=r) for k, (r,) in rules.items()
        ],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
        source_coverage=[dict(source_id=k, rule_ids=[k]) for k in ids],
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
    record = journal.run_call

    def capture(**spec):
        result = record(**spec)
        add(
            spec["stage"],
            spec["role"],
            result[0],
            spec["inputs"],
            spec["group_digest"],
            spec["candidate_digest"],
            spec["request_bytes"],
        )
        return result

    journal.run_call = capture
    reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    monkeypatch.setattr(reducer, "_excerpt_restrictions", lambda *args: set())
    verified = {k: {(reducer.semantic_fingerprint(r), ())} for k, (r,) in rules.items()}

    def matches():
        return verification._match_receipts(
            db, run, rows, verified, models, dispatched=dispatched.copy()
        )

    assert matches()
    attempt = rows[-1].attempts[0]
    original = attempt["request_sha256"]
    attempt["request_sha256"] = "0" * 64
    assert not matches()
    attempt["request_sha256"] = original
    assert matches()
    legacy = _legacy_receipts(journal, rules)
    journal.receipts = legacy
    assert _replay(journal, rules, texts)
    ((group, checksum, _, _),) = legacy
    for row in rows[-3:]:
        row.group_digest = group
        row.candidate_digest = checksum
    assert not matches()


def test_leaf_conflicts_survive_budget_and_tile_cap_interruption(evidence, monkeypatch):
    rules, texts, _, _ = evidence
    sources = {reducer.semantic_fingerprint(r): s for s, (r,) in rules.items()}
    keys = sorted(sources)

    # 1. Budget exhausted after the first enriched leaf tile preserves confirmed conflicts.
    journal = RecordingJournal(payload=5237)
    journal.verdict = lambda a, b, role: (
        "CONTRADICTORY" if (a, b) == (keys[0], keys[1]) else "COMPLEMENTARY"
    )
    seen_groups = set()
    real_call = journal.run_call

    def budget_after_first_leaf(**spec):
        seen_groups.add(spec["group_digest"])
        if len(seen_groups) > 1:
            raise records.BudgetError("exhausted")
        return real_call(**spec)

    journal.run_call = budget_after_first_leaf
    with pytest.raises(reducer.ReduceBudgetError) as exc:
        reducer.reduce_rules_v2(rules, journal=journal, source_texts=texts)
    blocked = exc.value.blocked
    assert blocked[sources[keys[0]]] == reducer._CONFLICT
    assert blocked[sources[keys[1]]] == reducer._CONFLICT
    assert all(blocked[sources[keys[i]]] == reducer._BUDGET for i in (2, 3, 4))

    # 2. Tile cap exceeded after leaf completion preserves confirmed leaf conflicts.
    monkeypatch.setattr(reducer, "MAX_REDUCE_TILES", 1)
    cap_journal = RecordingJournal(payload=5237)
    cap_journal.verdict = lambda a, b, role: (
        "CONTRADICTORY" if (a, b) == (keys[0], keys[1]) else "COMPLEMENTARY"
    )
    _, cap_blocked = reducer.reduce_rules_v2(rules, journal=cap_journal, source_texts=texts)
    assert cap_blocked[sources[keys[0]]] == reducer._CONFLICT
    assert cap_blocked[sources[keys[1]]] == reducer._CONFLICT
    assert all(cap_blocked[sources[keys[i]]] == reducer._LIMIT for i in (2, 3, 4))
