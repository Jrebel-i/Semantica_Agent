import json
from collections import Counter
from itertools import combinations
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_stage2_semantic_v2 import Gateway, setup
from test_synthesis_checkpoints import dispatch
from test_synthesis_router import published as published
from test_synthesis_tasks import TASKS, ok

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import evidence_sources as sources
from semantica_agent.modules.distillation import (
    semantic_batches,
    semantic_pipeline,
)
from semantica_agent.modules.distillation import semantic_reduce as reduce
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation import synthesis_tasks as tasks
from semantica_agent.modules.distillation.evidence_identity import Rule, semantic_fingerprint
from semantica_agent.modules.distillation.target_triage import is_safe_public_label
from semantica_agent.modules.documents.models import ZoneADocument
from semantica_agent.request_budget import BudgetError, ModelBudget


def rule(index=0, **fields):
    values = dict(
        target="有效订单",
        business_domain="机票",
        object="订单",
        applicable_scope="运营订单",
        effective_from=None,
        effective_to=None,
        statement_type="definition",
        assertion=f"有效订单口径{index}",
        formula=None,
        unit="元",
        precision="整数",
        grain="日",
        conditions=[],
        exceptions=[],
    )
    return Rule(**(values | fields))


class Journal:
    def __init__(self, payload=12000, output=32000, *, legacy=False, **audit):
        window = ModelBudget(
            window=120000,
            output=32000,
            margin=1000,
            synthesis_output=output,
            synthesis_reduce_bytes=payload,
            target_input=64000,
        )
        models = [
            SimpleNamespace(
                model=str(i),
                version="1",
                disable_thinking=False,
                window=window.model_copy(update=audit if i else {}),
            )
            for i in range(3)
        ]
        config = records.configuration(
            models, reducer_revision=None if legacy else reduce.REDUCER_REVISION
        )
        self.calls = SimpleNamespace(models=models, run=SimpleNamespace(config=config))
        self.requests = []
        self.verdict = lambda a, b, role: "COMPLEMENTARY"

    def run_call(self, **spec):
        body = json.loads(spec["request_bytes"])
        payload = json.loads(body["messages"][1]["content"])
        role = spec["role"]
        self.requests.append((role, spec["group_digest"], payload))
        return spec["validate"](
            dict(
                relations=[
                    dict(left_id=a, right_id=b, relation=self.verdict(a, b, role))
                    for a, b in payload["pairs"]
                ]
            )
        ), None

    def run_calls_parallel(self, specs):
        return [self.run_call(**spec) for spec in specs]


def run(journal, rules):
    return reduce.reduce_rules_v2({str(i): [r] for i, r in enumerate(rules)}, journal=journal)


@pytest.mark.parametrize("payload,count", [(12000, 24), (48000, 44)])
def test_matrix_covers_every_pair_once_per_required_model(payload, count):
    journal = Journal(payload)
    rules = [rule(i) for i in range(count)]
    reps, blocked = run(journal, rules)
    assert not blocked and len(reps) == count
    expected = Counter(combinations(sorted(reps), 2))
    for role in ("primary", "verifier_1", "verifier_2"):
        units = [(key, data) for r, key, data in journal.requests if r == role]
        assert 1 < len(units) <= 32 and len({k for k, _ in units}) == len(units)
        assert all(len(records.encoded(data)) <= payload for _, data in units)
        assert Counter(tuple(pair) for _, data in units for pair in data["pairs"]) == expected


def test_root_collapses_leaf_cliques_but_never_assumes_missing_equivalence():
    journal = Journal(output=904)
    journal.verdict = lambda *args: "EQUIVALENT"
    reps, blocked = run(journal, [rule(i) for i in range(6)])
    leaves = [p for r, _, p in journal.requests if r == "primary"]
    assert [len(p["pairs"]) for p in leaves] == [3, 3, 1]
    survivors = [min(p["rules"]) for p in leaves[:2]]
    assert journal.requests[-1][1] == records.digest(
        [reduce.REDUCER_REVISION, "core_definitions", "root", survivors, [survivors]]
    )
    assert blocked == dict.fromkeys(map(str, range(6)), reduce._REVIEW)
    assert all(semantic_fingerprint(value) == key for key, value in reps.items())


def test_cross_tile_sentinel_propagates_to_every_original():
    journal = Journal(output=344)
    rules = sorted([rule(i, display_label="订单数量") for i in range(3)], key=semantic_fingerprint)
    a, b, c = map(semantic_fingerprint, rules)
    journal.verdict = lambda x, y, role: {(a, b): "CONTRADICTORY", (a, c): "EQUIVALENT"}.get(
        (x, y), "COMPLEMENTARY"
    )
    _, blocked = run(journal, [*rules, rules[2].model_copy(update={"display_label": None})])
    assert journal.requests[0][2]["pairs"] == [[a, b]]
    assert blocked == dict.fromkeys("0123", reduce._CONFLICT)


def test_verifier_disagreement_and_incomplete_triangle_fail_closed():
    journal = Journal()
    rules = sorted([rule(i) for i in range(3)], key=semantic_fingerprint)
    a, _, c = map(semantic_fingerprint, rules)
    journal.verdict = lambda x, y, role: "COMPLEMENTARY" if (x, y) == (a, c) else "EQUIVALENT"
    assert run(journal, rules)[1] == dict.fromkeys("012", reduce._REVIEW)
    journal.verdict = lambda x, y, role: "CONTRADICTORY" if role == "verifier_2" else "EQUIVALENT"
    assert run(journal, rules[:2])[1] == dict.fromkeys("01", reduce._REVIEW)


def test_precluster_keeps_unique_label_checks_every_original(monkeypatch):
    journal = Journal()
    seen = []

    def unresolved(r, definitions):
        seen.append(r)
        return not r.display_label

    monkeypatch.setattr(reduce, "_unresolved", unresolved)
    rules = [rule(), rule(display_label="订单数量")]
    reps, blocked = run(journal, rules)
    assert not journal.requests and len(seen) == 2
    assert blocked == {"0": "UNRESOLVED_REFERENCE"}
    assert all(r.display_label == "订单数量" for r in reps.values())
    run(journal, [rules[1], rule(display_label="订单总数"), rule(1)])
    assert len(journal.requests[0][2]["pairs"]) == 3


@pytest.mark.parametrize(
    "expr,other", [("SUM(a + b)", "SUM(b + a)"), ("SUM(a * b)", "SUM(b * a)"), ("SUM(a", "SUM(b)")]
)
def test_formula_unknown_or_commutative(monkeypatch, expr, other):
    monkeypatch.setattr(reduce, "verified_aggregate_expression", lambda r: r.formula)
    a, b = [rule(formula=f, statement_type="formula") for f in (expr, other)]
    assert reduce._normalized_formula_ast(other) is not None
    if expr.endswith(")"):
        assert reduce._normalized_formula_ast(expr) == reduce._normalized_formula_ast(other)
    else:
        assert reduce._normalized_formula_ast(expr) is None
    assert not reduce._proven_conflict(a, b)
    assert not reduce._bucket_proven_conflicts("ab", {"a": a, "b": b})


@pytest.mark.parametrize("field", ["precision", "grain"])
def test_bucket_isolation(field):
    a, b = rule(assertion="金额>=10"), rule(assertion="金额<=9")
    assert reduce._bucket_proven_conflicts("ab", {"a": a, "b": b}) == set("ab")
    other = b.model_copy(update={field: "其他"})
    assert not reduce._bucket_proven_conflicts("ab", {"a": a, "b": other})
    assert not reduce._proven_conflict(a, other)


def test_legacy_window_and_small_checkpoint():
    old = Journal(legacy=True, output=600)
    new = Journal(output=600)
    rules = [rule(), rule(1)]
    assert "reducer_limits" not in old.calls.run.config
    assert new.calls.run.config["reducer_limits"] == dict(
        max_survivors=64, max_tiles=32, per_pair_bytes=280
    )
    for journal in (old, new):
        run(journal, rules)
        assert journal.requests[0][1] == records.digest(sorted(map(semantic_fingerprint, rules)))
    for revision in ("reduce-tile-v1", "reduce-tile-v2"):
        frozen = Journal(output=600)
        frozen.calls.run.config["reducer_revision"] = revision
        run(frozen, rules)
        assert frozen.requests == old.requests
    frozen_v3 = Journal(output=600)
    frozen_v3.calls.run.config["reducer_revision"] = "reduce-tile-v3"
    run(frozen_v3, rules)
    assert frozen_v3.requests == [
        (role, group, dict(payload, relation_definitions=reduce._V3_RELATION_DEFINITIONS))
        for role, group, payload in old.requests
    ]
    assert new.requests == [
        (
            role,
            group,
            dict(
                payload,
                relation_definitions=reduce._RELATION_DEFINITIONS,
                comparison_context={"roles": "DD"},
            ),
        )
        for role, group, payload in old.requests
    ]
    _, blocked = run(old, [rule(i) for i in range(10)])
    assert set(blocked.values()) == {reduce._LIMIT}
    assert len(old.requests) == 3


@pytest.mark.parametrize(
    "limits", [{"audit_output": 343}, {"audit_target_input": 300}, {"synthesis_reduce_bytes": 300}]
)
def test_smallest_verifier_window_blocks_before_dispatch(limits):
    journal = Journal(**limits)
    _, blocked = run(journal, [rule(), rule(1)])
    assert blocked == dict.fromkeys("01", reduce._LIMIT)
    assert not journal.requests


def test_consolidate_deduplicates_structured_evidence_and_legacy_links(monkeypatch):
    rules = [rule(i) for i in range(3)]
    physical = {"columns": ["a", "b"]}
    links = [
        dict(
            fingerprint=semantic_fingerprint(r),
            mention_ids=[str(i)],
            **({"physical_evidence": [physical]} if i else {}),
        )
        for i, r in enumerate(rules)
    ]
    row = SimpleNamespace(rules=links)
    db = SimpleNamespace(scalars=lambda query: [row], flush=lambda: None)
    monkeypatch.setattr(ledger, "_record", lambda *args: None)
    ledger.consolidate(
        db,
        SimpleNamespace(run_id="r", version=1),
        {semantic_fingerprint(r): rules[0] for r in rules},
        "u",
    )
    assert len(row.rules) == 1 and row.rules[0]["physical_evidence"] == [physical]
    assert row.rules[0]["mention_ids"] == ["0", "1", "2"]


@pytest.mark.parametrize("count,output", [(65, 32000), (9, 344)])
def test_survivor_and_logical_tile_caps(count, output):
    journal = Journal(payload=48000, output=output)
    _, blocked = run(journal, [rule(i) for i in range(count)])
    assert len(blocked) == count and set(blocked.values()) == {reduce._LIMIT}
    assert len(journal.requests) <= 32 * 3


def test_request_envelope_alone_requires_tiling():
    journal = Journal(payload=48000, audit_target_input=5200)
    reps, blocked = run(journal, [rule(i) for i in range(6)])
    assert len(reps) == 6 and not blocked and len(journal.requests) > 3
    assert sum(len(p["pairs"]) for r, _, p in journal.requests if r == "verifier_2") == 15


def test_window_failure_does_not_stop_an_independent_group():
    journal = Journal()
    rules = [rule(i) for i in range(4)]
    rules.sort(key=semantic_fingerprint)
    first = rules[0]
    rules[1] = rule(1, conditions=["长" * 1900] * 3)
    rules[2:] = [rule(i, target="其他订单", effective_from="2025-01-01") for i in range(2)]
    _, blocked = run(journal, rules)
    assert blocked == dict.fromkeys("01", reduce._LIMIT)
    assert (
        len(journal.requests) == 3
        and semantic_fingerprint(first) not in journal.requests[0][2]["rules"]
    )


@pytest.mark.parametrize("field", ["precision", "grain", "+", "*"])
def test_legacy_predicates_preserve_conflicts(field):
    if field in ("precision", "grain"):
        pair = [rule(assertion="金额>=10"), rule(assertion="金额<=9", **{field: "其他"})]
    else:
        pair = [
            rule(i, statement_type="formula", formula=f"SUM({expr})")
            for i, expr in enumerate((f"a {field} b", f"b {field} a"))
        ]
    legacy = Journal(legacy=True)
    assert run(legacy, pair)[1] == dict.fromkeys("01", reduce._CONFLICT)
    assert legacy.requests == []
    assert reduce._bucket_proven_conflicts(
        "ab", dict(zip("ab", pair, strict=True)), tiled=False
    ) == set("ab")
    current = Journal()
    assert not run(current, pair)[1]
    assert len(current.requests) == 3


def test_local_window_preserves_only_oversized_group(kb, monkeypatch):
    engine, settings, row = setup(kb, count=4)

    class Groups(Gateway):
        def respond(self, **kwargs):
            data = super().respond(**kwargs)
            for i, claim in enumerate(data.get("core_definitions", [])):
                claim["rule"]["object"] = "甲" if i < 2 else "乙"
                claim["rule"]["assertion"] += "。" * i
            return data

    original = reduce._tiled_relations

    def bounded(journal, dimension, part, pairs, rules, *args):
        if rules[part[0]].object == "甲":
            raise reduce._ReduceWindowError(reduce._LIMIT)
        return original(journal, dimension, part, pairs, rules, *args)

    monkeypatch.setattr(reduce, "_tiled_relations", bounded)
    result = semantic_pipeline.analyze(engine, settings, row.run_id, client=Groups())
    assert result.phase == "blocked"
    with Session(engine) as db:
        rows = list(db.scalars(select(ledger.Evidence).filter_by(run_id=row.run_id)))
        assert Counter(r.status for r in rows) == {"MERGED": 2, "VERIFIED": 2}
        for r in rows:
            if r.rules[0]["rule"]["object"] == "甲":
                assert r.status == "VERIFIED" and r.reason == reduce._LIMIT
            else:
                assert r.status == "MERGED"


def test_creation_policy_precedes_worker_settings(published):
    client, _, args, _ = published
    settings = args["settings"]
    settings.stage2_partial_quarantine_enabled = False
    body = dict(mode="selected", target="有效订单")
    preview = ok(client.post(TASKS + "/preview", json=body))
    started = ok(
        client.post(
            TASKS,
            json=dict(body, preview_digest=preview["preview_digest"], idempotency_key="freeze"),
        )
    )
    settings.stage2_partial_quarantine_enabled = True
    with Session(args["engine"]) as db:
        row = db.scalar(select(ledger.Run).filter_by(task_id=started["task_id"]))
        assert row.config == {}
        calls = semantic_batches.Calls(args["engine"], settings, row, Gateway())
        assert not calls.settings.stage2_partial_quarantine_enabled
        assert "partial_quarantine_enabled" not in records.Journal(calls, None).config


def test_legacy_persisted_config_resumes_without_new_revision(kb):
    engine, settings, run_row = setup(kb)
    calls = semantic_batches.Calls(engine, settings, run_row, Gateway())
    legacy = records.configuration(calls.models, policy=calls.policy, reducer_revision=None)
    with Session(engine) as db, db.begin():
        db.get(ledger.Run, run_row.run_id).config = legacy
    assert records.Journal(calls, None).config == legacy
    assert calls.run.config == legacy


def test_resume_preserves_verified_rules_and_reuses_batch_records(kb, monkeypatch):
    engine, settings, row = setup(kb, count=3)

    class Distinct(Gateway):
        def respond(self, **kwargs):
            data = super().respond(**kwargs)
            for i, entry in enumerate(data.get("core_definitions", [])):
                entry["rule"]["assertion"] += "。" * i
            return data

    gateway = Distinct("INSUFFICIENT_EVIDENCE")
    real = reduce._relations
    completed = []

    def interrupt(*args, **kwargs):
        if completed:
            raise BudgetError("stop")
        votes = real(*args, **kwargs)
        completed.append(kwargs["group_digest"])
        return votes

    monkeypatch.setattr(reduce, "_relation_capacity", lambda journal: (1, 12000))
    monkeypatch.setattr(reduce, "_relations", interrupt)
    stopped = semantic_pipeline.analyze(engine, settings, row.run_id, client=gateway)
    assert stopped.phase == "blocked" and completed
    with Session(engine) as db:
        evidence = list(db.scalars(select(ledger.Evidence).filter_by(run_id=row.run_id)))
        assert len(evidence) == 3 and all(e.status == "VERIFIED" and e.rules for e in evidence)
        assert any(e.reason == reduce._REVIEW for e in evidence)
        assert (
            len(
                list(
                    db.scalars(
                        select(records.BatchRecord).filter_by(
                            run_id=row.run_id, group_digest=completed[0], state="verified"
                        )
                    )
                )
            )
            == 3
        )
    monkeypatch.setattr(reduce, "_relations", real)
    semantic_pipeline.analyze(
        engine, settings, row.run_id, client=gateway, job=dispatch(kb[0], stopped, "resume")
    )
    pairs = Counter(
        tuple(p)
        for _, name, data in gateway.calls
        if name == "ReduceRelationResponse"
        for p in data["pairs"]
    )
    assert len(pairs) == 3 and set(pairs.values()) == {3}


def test_label_distinct_default_and_unsafe_content():
    assert not is_safe_public_label("有效订单", "有效订单")
    assert is_safe_public_label("有效订单", "有效订单", require_distinct=False)
    assert not is_safe_public_label("zone-a/a.md", "zone-a/a.md", require_distinct=False)


def test_safe_identical_label_materializes(kb):
    engine, settings, row = setup(kb)

    class Label(Gateway):
        def respond(self, **kwargs):
            data = super().respond(**kwargs)
            for entry in data.get("core_definitions", []):
                entry["rule"]["display_label"] = row.target
            return data

    result = semantic_pipeline.analyze(
        engine, settings, row.run_id, client=Label(), job=dispatch(kb[0], row, "label")
    )
    assert result.phase == "merged" and result.proposal_id


def test_unsafe_identical_label_blocks_materialization(kb, monkeypatch):
    from semantica_agent.modules.distillation import synthesis_draft

    engine, settings, row = setup(kb)
    merged = semantic_pipeline.analyze(engine, settings, row.run_id, client=Gateway())
    target = "ｚｏｎｅ－ａ／a.md"
    claim = SimpleNamespace(statement=rule(target=target, display_label=target))
    monkeypatch.setattr(synthesis_draft, "_claims", lambda *args: {"a": claim})
    with Session(engine) as db, db.begin():
        live = db.get(ledger.Run, merged.run_id)
        live.target = target
        assert (
            synthesis_draft.materialize(db, live, settings=settings, user_id=live.user_id) is None
        )
        assert live.phase == "blocked" and live.blocker == "目标显示名称需要人工核对"


def test_read_one_and_close_reauthorize(published, monkeypatch):
    _, _, args, row = published
    params = {k: v for k, v in args.items() if k != "task_id"}
    checks = []
    real = sources.current_snapshot_ref

    def stale(*a, **kw):
        checks.append(True)
        if len(checks) % 2 == 0:
            return "new-snapshot"
        return real(*a, **kw)

    monkeypatch.setattr(sources, "current_snapshot_ref", stale)
    with pytest.raises(AppError) as exc:
        sources.read_one_source(**params, target=row.target)
    assert (exc.value.status_code, exc.value.code) == (409, "A_EVIDENCE_STALE")
    stream = sources.iter_sources(**params, target=row.target)
    next(stream)
    with pytest.raises(AppError) as closed:
        stream.close()
    assert closed.value.code == "A_EVIDENCE_STALE"
    assert len(checks) == 4


def test_many_mentions_batch_sessions_per_document(published, monkeypatch):
    _, _, args, row = published
    params = {k: v for k, v in args.items() if k != "task_id"}
    frozen = args["frozen"]
    _, view = sources.frozen_sources._read(
        args["engine"],
        args["settings"],
        row.project_id,
        row.user_id,
        frozen["release_id"],
        frozen["backend"],
    )
    view = SimpleNamespace(
        a_recall_enabled=True, manifest=dict(view.manifest, mentions=view.manifest["mentions"] * 20)
    )
    sessions = []

    def counted(engine):
        sessions.append(engine)
        return Session(engine)

    monkeypatch.setattr(sources, "Session", counted)
    monkeypatch.setattr(sources.frozen_sources, "_read", lambda *a: pytest.fail("manifest reread"))
    assert len(list(sources.iter_sources(**params, target=row.target, pinned_view=view))) == 40
    assert len(sessions) == 4


@pytest.mark.parametrize(
    "scope",
    [
        dict(target=" 有效订单 "),
        dict(folder_path="selected"),
        dict(folder_path="selected", target="有效订单"),
    ],
)
def test_scoped_triage_and_single_manifest_read_per_operation(published, monkeypatch, scope):
    client, docs, args, _ = published
    with Session(args["engine"]) as db, db.begin():
        db.get(ZoneADocument, docs[0]["doc_id"]).folder_path = "selected/sub"
    real = tasks.frozen_sources._read
    reads = []

    def read(*a, **kw):
        frozen, view = real(*a, **kw)
        reads.append(view)
        extra = dict(
            view.manifest["mentions"][0], doc_id=docs[1]["doc_id"], normalized_term="其他订单"
        )
        return frozen, SimpleNamespace(
            a_recall_enabled=True,
            manifest=dict(view.manifest, mentions=[*view.manifest["mentions"], extra]),
        )

    original = tasks.triage_targets

    def triage(terms, mentions):
        assert set(terms) == {"有效订单"} and len(mentions) == 2
        return original(terms, mentions)

    monkeypatch.setattr(tasks, "triage_targets", triage)
    monkeypatch.setattr(tasks.frozen_sources, "_read", read)
    body = dict(mode="selected", **scope)
    data = ok(client.post(TASKS + "/preview", json=body))
    assert data["targets"] == ["有效订单"]
    ok(
        client.post(
            TASKS,
            json=dict(body, preview_digest=data["preview_digest"], idempotency_key="selected"),
        )
    )
    assert len(reads) == 2


def test_same_size_folder_swap_during_start_is_rejected(published, monkeypatch):
    client, docs, args, _ = published

    def move(index):
        with Session(args["engine"]) as db, db.begin():
            for i, doc in enumerate(docs):
                db.get(ZoneADocument, doc["doc_id"]).folder_path = (
                    "selected" if i == index else "other"
                )

    move(0)
    body = dict(mode="selected", folder_path="selected")
    data = ok(client.post(TASKS + "/preview", json=body))
    gather = ledger.gather_many

    def race(*a, **kw):
        result = gather(*a, **kw)
        move(1)
        return result

    monkeypatch.setattr(ledger, "gather_many", race)
    response = client.post(
        TASKS, json=dict(body, preview_digest=data["preview_digest"], idempotency_key="race")
    )
    assert response.status_code == 409 and response.json()["code"] == "SYNTHESIS_SCOPE_CHANGED"
