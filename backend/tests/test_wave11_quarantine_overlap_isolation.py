"""Stage 2 must isolate attributable quarantine overlaps before writing routes."""

import json

import pytest
from sqlalchemy import select
from test_native_knowledge_topics import sources as sources
from test_sql_variant_integration import add_document, setup_release
from test_zone_b_publication import warehouse as warehouse

from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import synthesis_draft as draft
from semantica_agent.modules.distillation.models import DistillationProposal, DistillationRevision


@pytest.fixture
def barrier(warehouse, sources):
    client, _, factory, _ = warehouse
    lines = [f"说明 {i}" for i in range(1, 83)]
    lines[9] = "甲类指第一组事件。"
    lines[49] = "丙类指第三组事件。"
    lines[81] = "乙类指第二组事件。"
    frozen, user, version = setup_release(warehouse, "\n".join(lines[4:]), lines[3])
    with factory.begin() as db:

        def make_run(target, line):
            run = ledger.create(
                db, user_id=user, task_id="task", frozen=frozen, target=target, source="migration"
            )
            run.phase = "merged"
            run.config = {"partial_quarantine_enabled": True}
            add_document(db, run, version, extra=[("definition", lines[line - 1], "rule")])
            row = db.scalar(select(ledger.Evidence).filter_by(run_id=run.run_id))
            assert row.anchor["start_line"] == line
            return run, row

        yield db, client.app.state.settings, make_run


def quarantine(db, run, shared):
    db.add(
        ledger.Evidence(
            run_id=run.run_id,
            fingerprint="a" * 64,
            anchor=shared.anchor,
            mentions=shared.mentions,
            rules=[],
            required=True,
            status="QUARANTINED",
            reason="核验未通过 · MISSING_OBLIGATION",
        )
    )


def assert_blocked(*runs):
    for run in runs:
        assert run.phase == "blocked" and run.blocker_code == "QUARANTINE_OVERLAP"
        assert run.proposal_id is None


def assert_clean(db, clean):
    assert clean.proposal_id and not clean.blocker
    (proposal,) = db.scalars(select(DistillationProposal).filter_by(source="migration"))
    assert proposal.proposal_id == clean.proposal_id
    revision = db.scalar(select(DistillationRevision).filter_by(proposal_id=clean.proposal_id))
    anchors = json.loads(revision.evidence_items_json)
    assert {(a["start_line"], a["end_line"]) for a in anchors} == {(50, 50)}
    assert not json.loads(revision.pending_items_json)
    assert draft.publication_closed(db, [clean], anchors)


def test_cross_run_overlap_replans_clean_peer(barrier):
    db, settings, make_run = barrier
    a, a_row = make_run("甲类", 10)
    b, shared = make_run("乙类", 82)
    quarantine(db, a, shared)
    clean, _ = make_run("丙类", 50)
    a_rules = list(a_row.rules)
    b_rules = list(shared.rules)
    draft.materialize(db, a, settings=settings, user_id=a.user_id)
    assert_blocked(a, b)
    assert a_row.rules == a_rules and shared.rules == b_rules
    assert_clean(db, clean)


def test_self_overlap_replans_clean_peer(barrier):
    db, settings, make_run = barrier
    b, shared = make_run("乙类", 82)
    quarantine(db, b, shared)
    clean, _ = make_run("丙类", 50)
    draft.materialize(db, clean, settings=settings, user_id=clean.user_id)
    assert_blocked(b)
    assert_clean(db, clean)


def assert_no_proposal(db, *runs):
    assert_blocked(*runs)
    assert db.scalar(select(DistillationProposal).filter_by(source="migration")) is None


def test_all_peers_overlap(barrier):
    db, settings, make_run = barrier
    a, _ = make_run("甲类", 10)
    b, shared = make_run("乙类", 82)
    quarantine(db, a, shared)
    draft.materialize(db, a, settings=settings, user_id=a.user_id)
    assert_no_proposal(db, a, b)


@pytest.mark.parametrize("kind", ["anchor", "binding", "ref"])
@pytest.mark.parametrize("exact_coord", [False, True])
def test_unattributed_overlap_blocks_even_clean_peer(barrier, monkeypatch, kind, exact_coord):
    db, settings, make_run = barrier
    a, _ = make_run("甲类", 10)
    b, shared = make_run("乙类", 82)
    quarantine(db, a, shared)
    clean, _ = make_run("丙类", 50)
    span = dict(shared.anchor) if exact_coord else dict(shared.anchor, start_line=81)

    def reuse(db, pid, baseline, plan, changes, *, extra_refs, **kwargs):
        if kind == "ref":
            extra_refs.append(f"{span['doc_id']}@{span['version_id']}")
        elif kind == "binding":
            plan.bindings.append(dict(source_evidence_refs=[span]))
        else:
            return [dict(span, evidence_id="reused", source_type="zone_a")]
        return []

    monkeypatch.setattr(draft, "_merge_reused_evidence", reuse)
    draft.materialize(db, a, settings=settings, user_id=a.user_id)
    assert_no_proposal(db, a, b, clean)


def test_late_retry_reuse_cannot_bypass_removed_quarantine_barrier(barrier, monkeypatch):
    db, settings, make_run = barrier
    a, _ = make_run("甲类", 10)
    b, shared = make_run("乙类", 82)
    quarantine(db, a, shared)
    clean, _ = make_run("丙类", 50)
    calls = 0

    def reuse(db, pid, baseline, plan, changes, *, extra_refs, **kwargs):
        nonlocal calls
        calls += 1
        if calls >= 2:
            return [dict(shared.anchor, evidence_id="reused-late", source_type="zone_a")]
        return []

    monkeypatch.setattr(draft, "_merge_reused_evidence", reuse)
    draft.materialize(db, a, settings=settings, user_id=a.user_id)
    assert calls == 2
    assert_no_proposal(db, a, b, clean)


def test_in_place_reused_binding_blocks_even_clean_peer(barrier, monkeypatch):
    db, settings, make_run = barrier
    a, _ = make_run("甲类", 10)
    b, shared = make_run("乙类", 82)
    quarantine(db, a, shared)
    clean, clean_row = make_run("丙类", 50)

    def reuse(db, pid, baseline, plan, changes, *, extra_refs, **kwargs):
        if not plan.bindings:
            plan.bindings.append(dict(source_evidence_refs=[dict(clean_row.anchor)]))
        plan.bindings[0]["source_evidence_refs"].append(dict(shared.anchor))
        return []

    monkeypatch.setattr(draft, "_merge_reused_evidence", reuse)
    draft.materialize(db, a, settings=settings, user_id=a.user_id)
    assert_no_proposal(db, a, b, clean)


def test_unexplained_closure_failure_blocks_every_peer(barrier, monkeypatch):
    db, settings, make_run = barrier
    a, _ = make_run("甲类", 10)
    clean, _ = make_run("丙类", 50)
    monkeypatch.setattr(draft, "publication_closed", lambda *args: False)
    draft.materialize(db, a, settings=settings, user_id=a.user_id)
    assert_no_proposal(db, a, clean)
