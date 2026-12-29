"""Executable lemmas for the scope and assumptions in docs/invariants.md."""

import json
import re
from collections import Counter
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta, timezone
from decimal import Decimal
from itertools import combinations_with_replacement, islice, pairwise, permutations, product
from types import SimpleNamespace
from typing import get_args
from unittest.mock import patch

import pytest
import z3
from sqlalchemy import insert, select, update
from test_chat_sessions import chat as chat
from test_job_properties import EPOCH, _interrupted_rows
from test_job_properties import engine as engine

from semantica_agent.core import envelope
from semantica_agent.core.errors import AppError
from semantica_agent.db.engine import create_session_factory
from semantica_agent.modules.builds import document_policy, events, pg_store, policy, visibility
from semantica_agent.modules.chat import clarifications, journal, producer
from semantica_agent.modules.distillation import (
    approved_evidence,
    budget_ledger,
    evidence_ledger,
    semantic_verify,
    synthesis_records,
    topic_evidence,
)
from semantica_agent.modules.distillation import usecases as distillation
from semantica_agent.modules.documents import checkpoints, snapshots
from semantica_agent.modules.documents import usecases as documents
from semantica_agent.modules.evaluation import runs, scoring
from semantica_agent.modules.jobs import business
from semantica_agent.modules.jobs import usecases as jobs
from semantica_agent.modules.mcp import evidence, turn
from semantica_agent.modules.operations import runners
from semantica_agent.modules.operations.model_policy import slot_error
from semantica_agent.modules.projects import pg_scope
from semantica_agent.modules.query import partitions, syntax
from semantica_agent.modules.semantics import batch_validator
from semantica_agent.request_budget import BudgetError, ModelBudget
from semantica_agent.semantic_audit.quarantine import spans_overlap


def prove(claim, *assumptions):
    """Run a deterministic, side-effect-free claim on every feasible symbolic branch.

    Python asks for a concrete bool at an if, and/or, or tuple comparison. Choose one
    feasible answer and queue the other for replay from scratch. Neither unsatisfiable
    preconditions nor an inconclusive solver response counts as a proof.
    """
    pending = [assumptions]
    while pending:
        solver = z3.Solver()
        solver.add(*pending.pop())
        assert solver.check() == z3.sat

        def choose(condition, path=solver):
            yes, no = path.check(condition), path.check(z3.Not(condition))
            assert z3.unknown not in (yes, no)
            if yes == no == z3.sat:
                pending.append((*path.assertions(), z3.Not(condition)))
                path.add(condition)
            return yes == z3.sat

        with patch.object(z3.BoolRef, "__bool__", choose):
            postcondition = claim()
        solver.add(z3.Not(postcondition))
        result = solver.check()
        assert result == z3.unsat, solver.model() if result == z3.sat else solver.reason_unknown()


def test_page_count_is_the_least_number_of_pages_covering_all_rows():
    for n, size in product((0, 1, 2**53 - 1, 2**53, 2**53 + 1, 2**63 - 1), range(1, 101)):
        pages = envelope.page_count(n, size)
        assert type(pages) is int and (pages - 1) * size < n <= pages * size

    total, width = z3.Ints("total width")

    def cover():
        pages = envelope.page_count(total, width)
        return z3.And(pages >= 0, (pages - 1) * width < total, total <= pages * width)

    # On integers with a positive divisor Z3's div is Python's floor division.
    with patch.object(z3.ArithRef, "__floordiv__", z3.ArithRef.__truediv__, create=True):
        prove(cover, total >= 0, width > 0)


def test_page_window_counts_every_match_and_retains_exactly_its_slice():
    for n, start, size in product(range(8), [*range(9), 10**30], [*range(1, 8), 10**30]):
        rows = "aabb你你c"[:n]
        assert envelope.page_window(iter(rows), start, size) == (
            n,
            list(rows[start : start + size]),
        )

    # Evaluate a single iteration at arbitrary zero-based position i in a filtered stream.
    i, start, size = z3.Ints("position offset size")

    def step():
        def at_position(rows, first):
            yield i + first, next(iter(rows))

        with patch.object(envelope, "enumerate", at_position, create=True):
            count, page = envelope.page_window(["x"], start, size)
        kept = z3.And(start <= i, i < start + size)
        return z3.And(count == i + 1, kept == (page == ["x"]))

    prove(step, i >= 0, start >= 0, size > 0)


def test_folder_counts_equal_segment_prefix_counts_for_every_presence_pattern():
    paths = ("", "单", "订单", "单/子", "单/子表", "单/子/表", "%_/a")
    for labels in product(range(4), repeat=len(paths)):
        explicit, totals, hits, expected = [], Counter(), Counter(), {}
        for path, state in zip(paths, labels, strict=True):
            if not state:
                continue
            if state == 1:
                explicit.append(path)
            else:
                totals[path], hits[path] = state - 1, state - 2
            parts = path.split("/") if path else []
            for depth in range(1, len(parts) + 1):
                prefix = "/".join(parts[:depth])
                count, matching = expected.get(prefix, (0, 0))
                expected[prefix] = count + totals[path], matching + hits[path]
        levels = [("", documents._build_folder_tree(explicit, totals, hits))]
        while levels:
            parent, nodes = levels.pop()
            assert [node.name for node in nodes] == sorted(node.name for node in nodes)
            for node in nodes:
                assert node.path == parent + node.name and "/" not in node.name
                assert expected.pop(node.path) == (node.doc_count, node.matching_count)
                levels.append((node.path + "/", node.children))
        assert not expected


def test_c_locale_search_preserves_substrings_of_the_allowed_alphabet():
    from semantica_agent.db.search import can_search_in_c_locale as allowed

    assert allowed("abci\u0307k 订单%_\n\\") and not any(map(allowed, ("\0", "ς", "σ")))
    # A different non-ASCII fold must remain a nonempty separator on both sides,
    # including the context-dependent lowercase of Greek capital sigma.
    mapped = {}
    for code in range(0x110000):
        ch = chr(code)
        lower = ch.lower()
        if ch.isascii():
            assert lower == (chr(code + 32) if "A" <= ch <= "Z" else ch)
        elif lower != ch:
            assert lower and not allowed(ch)
            if any(map(allowed, lower)):
                mapped[ch] = lower
    assert mapped == {"İ": "i\u0307", "K": "k"}
    assert "ΟΣ".lower()[-1] == "ς" and "ΟΣΑ".lower()[1] == "σ"


def test_live_job_and_takeover_are_mutually_exclusive(monkeypatch):
    """Evaluate the production UPDATE guard over non-null scalar columns."""
    row = SimpleNamespace(
        job_id=z3.String("id"),
        state=z3.String("state"),
        attempt=z3.Int("generation"),
        lease_token=z3.String("token"),
        lease_until=z3.Int("deadline"),
    )
    monkeypatch.setattr(jobs, "BackgroundJob", row)
    monkeypatch.setattr(jobs, "and_", z3.And)
    job_id, token = z3.Strings("requested_id requested_token")
    now, attempt = z3.Ints("now requested_generation")
    owns = jobs.live_attempt(job_id, token, attempt, now)
    stale = z3.Or(
        row.state != "running",
        row.job_id != job_id,
        row.lease_token != token,
        row.attempt != attempt,
        row.lease_until <= now,
    )
    prove(lambda: z3.Xor(stale, owns))


def _check_recovery_pairs(engine):
    job = jobs.BackgroundJob
    postgres = engine.dialect.name == "postgresql"
    # Test the exact SQL predicates, including an empty list, duplicate keys,
    # repeated IDs and keys in reverse order. All temporary writes roll back.
    ids = ("pair_a", "pair_b")
    domain = list(product(ids, (1, 2, 3)))
    query = select(job.job_id, job.attempt).where(job.job_id.in_(ids))
    with engine.connect() as db:
        db.execute(
            insert(job),
            [
                dict(row, job_id=jid, project_id="pairs")
                for row, jid in zip(_interrupted_rows(2), ids, strict=True)
            ],
        )
        for attempt in (1, 2, 3):
            db.execute(update(job).where(job.job_id.in_(ids)).values(attempt=attempt))
            for mask in range(1 << len(domain)):
                keys = [k for i, k in enumerate(domain) if mask & (1 << i)]
                expected = {k for k in keys if k[1] == attempt}
                keys = keys[::-1] + keys[:1]
                actual = db.execute(query.where(jobs._scanned_attempts(keys, postgres))).all()
                assert sorted(actual) == sorted(expected), (attempt, keys)


def _recovery_rows():
    flags = list(product((False, True), repeat=3))
    # The ninth job contributes attempt 2 to the batch. Changing another job's
    # attempt to 2 must not make its new pair a member of the scanned set.
    rows = _interrupted_rows(len(flags) + 1)
    for i, row in enumerate(rows):
        row.update(job_id=f"pair_{i}", project_id="pairs", attempt=1 + (i == len(flags)))
    return rows, flags


def _sweep_pairs(engine, now=EPOCH, dispatch=pytest.fail):
    job = jobs.BackgroundJob
    return jobs.scan_and_recover_jobs(
        engine, dispatch, job_filter=(job.project_id == "pairs") & (job.user_id == "test"), now=now
    ).reconcile_job_ids


def _assert_remaining_generations(engine, first):
    assert sorted(first) == ["pair_0", "pair_8"]
    assert _sweep_pairs(engine) == ["pair_4"]
    assert sorted(_sweep_pairs(engine, EPOCH + timedelta(seconds=1))) == ["pair_2", "pair_6"]
    for i in range(8):
        status = jobs.get_job_detail(engine, f"pair_{i}")
        assert status.state == ("running" if i % 2 else "needs_reconcile")
        assert status.attempt == 1 + (i >= 4)


def test_recovery_keeps_id_attempt_pairs_scope_and_renewals(engine):
    _check_recovery_pairs(engine)
    rows, flags = _recovery_rows()
    job = jobs.BackgroundJob
    with engine.begin() as db:
        db.execute(insert(job), rows)
    gate = jobs.submit_job(
        engine,
        jobs.SubmitJobInput(kind="system.noop", project_id="pairs", dedupe_key="gate"),
        user_id="test",
        now=EPOCH,
    )

    def change(jid):
        assert jid == gate.job_id
        for row, (replaced, renewed, moved) in zip(rows[:-1], flags, strict=True):
            if renewed:
                assert jobs.renew_job_lease(
                    engine,
                    row["job_id"],
                    lease_token=row["lease_token"],
                    attempt=1,
                    lease_seconds=2,
                    now=EPOCH - timedelta(seconds=1),
                )
            with engine.begin() as db:
                db.execute(
                    update(job)
                    .where(job.job_id == row["job_id"])
                    .values(attempt=1 + replaced, user_id="other" if moved else "test")
                )

    _assert_remaining_generations(engine, _sweep_pairs(engine, dispatch=change))


def test_commit_dispatch_requires_the_exact_approved_revision(monkeypatch):
    from semantica_agent.modules.semantics import commit_groups

    monkeypatch.setattr(business, "resolve_job_actor", lambda *args, **kw: object())
    monkeypatch.setattr(commit_groups, "reject_held", lambda *args: None)
    row = SimpleNamespace(kind="zone_c_commit", project_id="p", job_id="j", user_id="u")
    proposal = SimpleNamespace(approved_revision=1)
    db = SimpleNamespace(get=lambda _, key: proposal if key == "proposal" else None)
    monkeypatch.setattr(business, "create_session_factory", lambda _: lambda: nullcontext(db))
    revisions = (1, 2, True, 1.0, "1", None)
    for revision, flags in product(revisions, product((False, True), repeat=6)):
        configured, present, own, bound, approved, active = flags
        row.payload_json = json.dumps(
            dict(proposal_id="proposal" if present else "other", revision=revision)
        )
        proposal.project_id = "p" if own else "q"
        proposal.commit_job_id = "j" if bound else "other"
        proposal.approved_by_user_id = "u" if approved else "other"
        proposal.status = "approved" if active else "draft"
        eligible = all(flags) and type(revision) is int and revision == 1
        assert business.ready(None, row, object() if configured else None) is eligible, (
            revision,
            flags,
        )


def test_binding_search_scope_requires_all_current_checks(monkeypatch):
    """Exhaust the Boolean gates above the database checks for non-admin actors."""
    bound = []
    actor = SimpleNamespace(user=SimpleNamespace(permissions=[]))
    project = SimpleNamespace()
    db = SimpleNamespace(get=lambda *_: project, execute=lambda *_: None)
    monkeypatch.setattr(pg_scope, "resolve_job_actor", lambda *_, **kwargs: actor)
    monkeypatch.setattr(pg_scope, "preflight", lambda _, role: bound.append(role))
    monkeypatch.setattr(pg_scope, "_bind", lambda _, pid, rid: bound.append((pid, rid)))
    monkeypatch.setattr(pg_scope, "_verify", lambda *_: None)
    codes = get_args(pg_scope.SearchPermission)
    assert set(codes) == {"ask:chat", "knowledge:assets", "retrieval:debug", "builds:manage"}
    for code, flags in product((*codes, "other"), product((False, True), repeat=6)):
        user_active, own_project, granted, active, pinned, writing = flags
        actor.user.status = "active" if user_active else "disabled"
        actor.user.permissions = [code] if granted else []
        actor.authorized_projects = [
            dict(
                project_id="p" if own_project else "q", effective_permissions=actor.user.permissions
            )
        ]
        project.status = "active" if active else "archived"
        allowed = all(flags[:5]) and code in codes and (not writing or code == "builds:manage")
        bound.clear()
        try:
            pg_scope.authorize_scope(
                db,
                user_id="u",
                project_id="p",
                release_id="r" if pinned else "",
                permission=code,
                building=writing,
            )
        except AppError:
            assert not allowed and not bound, (code, flags)
        else:
            role = "semantica_builder" if writing else "semantica_runtime"
            assert allowed and bound == [role, ("p", "r")], (code, flags)


def test_turn_budget_survives_a_concurrent_read_between_search_and_merge(monkeypatch):
    limit = evidence.READ_LIMIT
    assert limit == 32768
    usage = evidence.USAGE
    for n in range(limit + 1):
        assert evidence.usage({usage: {"characters": n}}) == n
    # Supply validated counters as symbolic integers past the Python type check.
    monkeypatch.setattr(evidence, "usage", lambda data: data[usage]["characters"])
    initial, current, local, size = z3.Ints("initial current local size")

    def read_and_merge():
        counter = {"zone": "usage", "characters": current}
        session = SimpleNamespace(evidence={usage: counter}, grant_hash="live")
        ctx = SimpleNamespace(evidence={usage: {"zone": "usage", "characters": local}})
        ctx.evidence["asset"] = {"zone": "C"}
        run = SimpleNamespace(run_id="r", mcp_hash="live")
        total = current + local + size
        try:
            evidence.charge(ctx.evidence, size, prior_usage=initial)
            turn.record_search(SimpleNamespace(scalar=lambda _: session), run, ctx)
        except AppError as exc:
            assert exc.code == "READ_BUDGET_EXCEEDED"
            assert session.evidence == {usage: counter}
            return total > limit
        return z3.And(total <= limit, evidence.usage(session.evidence) == total)

    prove(
        read_and_merge,
        initial >= 0,
        current >= initial,
        current <= limit,
        local >= 0,
        initial + local <= limit,
        size >= 0,
    )


def test_project_and_release_binding_only_narrows():
    for pid, rid, backend in product(("p", "q"), (None, "r", "s"), ("postgresql", "other")):
        ctx = SimpleNamespace(project_id="p", release_id=rid, backend=backend)
        candidate = SimpleNamespace(project_id=pid, release_id="r", storage_backend="postgresql")
        if pid != "p" or rid and (rid, backend) != ("r", "postgresql"):
            with pytest.raises(AppError) as error:
                evidence.bind(ctx, candidate)
            assert error.value.code == "EVIDENCE_UNAVAILABLE"
            assert (ctx.project_id, ctx.release_id, ctx.backend) == ("p", rid, backend)
        else:
            evidence.bind(ctx, candidate)
            evidence.bind(ctx, candidate)
            assert (ctx.project_id, ctx.release_id, ctx.backend) == ("p", "r", "postgresql")


def test_unique_content_keys_make_each_visible_lookup_single_valued():
    # An integer labels a distinct non-null value. Zero stands for an absent member key.
    p, h, k = z3.Ints("project card embedding")
    c, a, d, b = z3.Ints("card_project card_key other_card_project other_card_key")
    e, x, u, f, y, v = z3.Ints("project1 anchor1 vector1 project2 anchor2 vector2")
    ca, cb, eu, fv = z3.Bools("visible_card1 visible_card2 visible_vector1 visible_vector2")
    left, right = z3.And(ca, c == p, a == h), z3.And(cb, d == p, b == h)
    first, second = z3.And(eu, e == p, x == h, u == k), z3.And(fv, f == p, y == h, v == k)
    # The coalesced columns of a LEFT JOIN USING are the original keys on a miss.
    via_card = z3.And(eu, e == z3.If(left, c, p), x == z3.If(left, a, h), u == k)
    prove(
        lambda: z3.And(
            z3.Not(z3.And(left, right)),
            z3.Not(z3.And(first, second)),
            first == via_card,
            z3.Implies(h == 0, z3.Not(z3.Or(left, first))),
        ),
        p > 0,
        z3.Or(z3.And(h == 0, k == 0), z3.And(h > 0, k > 0)),
        *(key > 0 for key in (c, a, d, b, e, x, u, f, y, v)),
        z3.Or(c != d, a != b),
        z3.Or(e != f, u != v),
    )


def test_recall_requires_both_the_pinned_and_live_policy(monkeypatch):
    def manifest(enabled):
        return {"project_id": "p", "a_policy": {"online_recall": enabled}}

    for pinned, live, current in product((False, True), (False, True), (None, "old", "new")):
        db = SimpleNamespace(scalar=lambda _, pointer=current: pointer)
        monkeypatch.setattr(policy, "baseline", lambda *_, flag=live: manifest(flag))
        actual = visibility.effective_recall(db, manifest(pinned), "old")
        assert actual is (pinned and (current == "old" or current == "new" and live))


def test_switching_document_modes_requires_fresh_review_and_explicit_unfreeze(monkeypatch):
    modes = ("bootstrap", "continuous", "frozen")
    assert set(modes) == set(get_args(document_policy.Mode))
    doc = SimpleNamespace(version_id="v")
    live = SimpleNamespace(release_id="r", preview_sha256="h", documents=[doc])
    monkeypatch.setattr(document_policy, "preview", lambda *_: live)
    reviews = [{}, {"v": "covered"}, {"v": "background"}, {"v": "covered", "old": "background"}]
    for prior, mode, audit, flags in product(modes, modes, reviews, product((0, 1), repeat=8)):
        recall, release, preview, allow, clear, report, passed, evidence = flags
        live.mode, live.blockers = prior, [] if clear else ["pending"]
        doc.evidence_refs = ["file"] if evidence else []
        change = SimpleNamespace(
            mode=mode,
            online_recall=bool(recall),
            expected_release="r" if release else "old",
            preview_sha256="h" if preview else "old",
            authorize_unfreeze=bool(allow),
            regression="ok" if report else "",
            regression_differences=1 - passed,
            reviews=audit,
        )
        reviewed = audit == {"v": "background"} or evidence and audit == {"v": "covered"}
        legal = (
            release
            and preview
            and (prior != "frozen" or mode == "frozen" or allow)
            and (
                mode != "frozen"
                if recall
                else mode != "bootstrap" and clear and report and passed and reviewed
            )
        )
        try:
            document_policy.validate(None, None, change)
        except AppError as exc:
            assert not legal and exc.code in {"ZONE_A_POLICY_CONFLICT", "ZONE_A_MODE_INVALID"}
        else:
            assert legal, (prior, change)


def test_review_dependencies_are_exactly_the_reachable_inputs():
    refs = ("a", "b", "c")
    subsets = [{r for i, r in enumerate(refs) if mask & (1 << i)} for mask in range(8)]
    for arcs in product(subsets, repeat=3):
        graph = {
            r: SimpleNamespace(
                file_path=f"{r}.yaml",
                kind="field" if r == "c" else "metric",
                sources=sorted(targets),
                payload={},
            )
            for r, targets in zip(refs, arcs, strict=True)
        }
        for roots in subsets:
            # On three vertices every reachable vertex has a path of length at most two.
            direct = roots.union(*(graph[r].sources for r in roots))
            closure = direct.union(*(graph[r].sources for r in direct))
            reachable = {r: graph[r] for r in closure}
            expected = batch_validator._review_dependencies(reachable, closure, set())
            paths = {"a.yaml"} if "a" in roots else set()
            actual = batch_validator._review_dependencies(graph, roots - {"a"}, paths)
            assert actual == expected and actual["physical"] == ("c" in closure), (arcs, roots)


def test_approved_evidence_follows_one_file_and_rejects_every_cycle():
    nodes = [SimpleNamespace(revision_id=i) for i in range(3)]
    for successors in product((None, 0, 1, 2), repeat=3):
        links = {("path", "commit", i): nodes[j] for i, j in enumerate(successors) if j is not None}
        for root in range(3):
            links["other", "commit", root] = links["path", "other", root] = nodes[root]
            chain = approved_evidence.chain(links, "path", "commit", nodes[root])
            expected, cursor = [], root
            for _ in nodes:
                cursor = successors[cursor]
                if cursor is None:
                    break
                expected.append(nodes[cursor])
            if cursor is None:
                assert list(islice(chain, 4)) == expected
            else:
                with pytest.raises(AppError) as error:
                    list(islice(chain, 4))
                assert error.value.code == "EVIDENCE_BASE_CHANGED"


def test_review_events_bind_the_exact_revision_and_all_approved_fields(monkeypatch):
    review = dict(proposal_id="proposal", revision=1, evidence_sha256="e", manifest_sha256="m")
    approval = dict(review, build_job_id="job", user_id="u", base_c_commit="c")
    row = SimpleNamespace(project_id="p", job_id="job", user_id="u")
    run = SimpleNamespace(**review, commit_sha="c", committed_by_user_id="u")
    db = SimpleNamespace(scalar=lambda _: run, scalars=lambda _: [])
    coverage = dict(review, base_commit_sha="c")
    del coverage["proposal_id"]
    inputs = dict(c_commit="c", commit_review=review, evidence_coverage={"proposal": coverage})
    for key in ("commit_sha", "base_commit_sha"):
        expected = dict(review, **{key: "c"})
        fields = [k for k in expected if k != "revision"]
        for revision, flags in product((1, 2, True, 1.0), product((0, 1), repeat=5)):
            own, *matches = flags
            data = dict(project_id="p" if own else "other", revision=revision)
            for field, match in zip(fields, matches, strict=True):
                data[field] = expected[field] if match else "different"
            row.payload_json = json.dumps(data)
            valid = type(revision) is int and revision == 1 and all(matches)
            assert events._owned(db, row, [approval]) == (own and valid), data
            assert events.covered(data, inputs) == valid, data
    monkeypatch.setattr(events, "approvals", lambda *_: [approval])
    events.check_approvals(db, "p", dict(evidence_manifest=[], evidence_approvals=[approval]))
    for invalid in (True, 1.0, 2, None):
        stale = dict(approval, revision=invalid)
        inputs["commit_review"] = dict(review, revision=invalid)
        inputs["evidence_coverage"]["proposal"] = dict(coverage, revision=invalid)
        assert not events.covered(dict(review, commit_sha="c"), inputs)
        assert not events.covered(dict(review, base_commit_sha="c"), inputs)
        with pytest.raises(AppError) as error:
            events.check_approvals(db, "p", dict(evidence_manifest=[], evidence_approvals=[stale]))
        assert error.value.code == "BUILD_INPUT_CHANGED"


def test_merged_events_settle_only_after_a_matching_publication(monkeypatch):
    row = SimpleNamespace(project_id="p", payload_json="{}")
    db = SimpleNamespace(scalars=lambda _: [row])
    job = SimpleNamespace()
    build = SimpleNamespace(manifest="{}")
    targets = {}
    db.get = lambda model, key: targets[model] if key == "t" else None
    monkeypatch.setattr(events, "_owned", lambda *_: row.owned)
    monkeypatch.setattr(events, "covered", lambda *_: row.covered)
    for status, flags in product(get_args(jobs.JobState), product((0, 1), repeat=7)):
        present, same, built, project, published, row.owned, row.covered = flags
        row.state, row.result_json = "queued", '{"merged_into":"t"}'
        job.state, job.project_id = status, "p" if same else "q"
        build.project_id, build.stage = (
            "p" if project else "q",
            "published" if published else "verify",
        )
        targets[events.BackgroundJob] = job if present else None
        targets[events.Build] = build if built else None
        events._reconcile(db)
        if not present or not same or status not in ("failed", "succeeded"):
            assert row.state == "queued" and row.result_json
        elif status == "succeeded" and all(flags):
            assert row.state == "succeeded"
        else:
            assert row.state == "pending_dispatch" and row.result_json is None


def test_source_validity_is_independent_of_other_versions_and_manifest_order(monkeypatch):
    body = '{"project_id":"p","doc_id":"d","version_id":"new"}'
    document = dict(version_id="new", snapshot_sha256=policy.digest(body))
    review = dict(proposal_id="proposal", revision=1, evidence_sha256="e")
    db = SimpleNamespace(info={}, scalars=lambda _: [SimpleNamespace(**review)])
    db.get_bind = lambda: db
    db.get_execution_options = lambda: {"zone_a_root": "unused"}
    monkeypatch.setattr(distillation, "verify_review_evidence", lambda _: None)
    monkeypatch.setattr(snapshots, "read_snapshot", lambda *_: body.encode())
    rows = [
        dict(
            review, entity_ref=v, section_anchor=None, anchors=[["d", v]], source_evidence_sha256=v
        )
        for v in ("old", "new")
    ]
    view = dict(project_id="p", documents={"d": document})
    for revision, online, revoked in product((1, True, 1.0, 2), (True, False), (True, False)):
        db.execute = lambda _, withdrawn=revoked: [("d", 1)] if withdrawn else []
        rows[1]["revision"] = revision
        expected = {}
        if revoked:
            expected = {v: {("source_withdrawn", "1")} for v in ("old", "new")}
        elif online:
            expected["old"] = {("evidence_damaged", "old")}
        if type(revision) is not int or revision != 1:
            expected.setdefault("new", set()).add(("evidence_damaged", "e"))
        for order in (rows, rows[::-1]):
            view["evidence_manifest"] = order
            assert visibility.source_failures(db, view, online_recall=online) == expected


def test_embedding_reuse_matches_the_card_and_model_identity():
    config = dict(
        model="m",
        model_version="1",
        dim=2,
        preprocessing_version="p",
        card_version="c",
        tokenizer_version="identifiers-v1",
    )
    alternatives = ("n", "2", 3, "q", "d", "hybrid-zh-v2")
    node = dict(id="topic", kind="knowledge", name="采购")
    chunk = dict(id="one", source="topic", text="成本", heading_path=["甲"])

    def project(cfg, part):
        view = pg_store._project(
            dict(
                index_config=dict(cfg, backend="postgresql"),
                graph=[node],
                chunks=[part],
                policy=dict(project_type="knowledge_only"),
                dictionary=[],
            )
        )
        return view.members["chunk", part["id"]][1:]

    card, embedding = project(config, chunk)
    for flags in product((0, 1), repeat=8):
        cfg = dict(config, batch_size=32)
        for key, value, changed in zip(config, alternatives, flags[:6], strict=True):
            if changed:
                cfg[key] = value
        part = dict(
            chunk,
            id="two",
            text="收入" if flags[6] else "成本",
            heading_path=["乙"] if flags[7] else ["甲"],
        )
        other_card, other_embedding = project(cfg, part)
        assert (card == other_card) == (not any(flags[4:])), flags
        assert (embedding == other_embedding) == (not any(flags)), flags


def test_repeated_quarantine_is_projection_by_union():
    """Each edge has two endpoints, each chunk and proof one owner."""
    refs = ("a", "b")

    def view():
        return dict(
            graph=[dict(id=r, sources=list(refs), reverse_refs=list(refs)) for r in refs],
            evidence={r: {"sql_eligible": True} for r in refs},
            join_proofs=dict.fromkeys(refs, True),
            chunks=[{"source": r} for r in refs],
            quarantine={},
        )

    masks = [{r: ["disabled"] for r in refs if r in subset} for subset in ("", "a", "b", "ab")]
    for first, second in product(masks, repeat=2):
        stream, batch = view(), view()
        policy.restrict(stream, first)
        policy.restrict(stream, second)
        policy.restrict(batch, first | second)
        assert stream == batch
        kept = [r for r in refs if r not in first | second]
        assert [n["id"] for n in batch["graph"]] == kept
        assert all(n["sources"] == n["reverse_refs"] == kept for n in batch["graph"])
        assert [c["source"] for c in batch["chunks"]] == list(batch["join_proofs"]) == kept
        assert [r for r, e in batch["evidence"].items() if e["sql_eligible"]] == kept


def test_where_bounds_hold_on_every_disjunct():
    """Inductive transfer table for every pair of three-bit child summaries."""
    leaves = {"equal": "dt = 1", "low": "dt >= 0", "high": "dt < 2"}
    summaries = [
        {name for name, enabled in zip(leaves, flags, strict=True) if enabled}
        for flags in product((False, True), repeat=3)
    ]

    def predicate(bounds):
        return " AND ".join(sql for name, sql in leaves.items() if name in bounds) or "amount=0"

    table = "hive.air.sales"
    for left, right, op in product(summaries, summaries, ("AND", "OR")):
        where = f"({predicate(left)}) {op} ({predicate(right)})"
        query = syntax.parse_readonly(f"SELECT id FROM {table} WHERE {where}", "Doris")
        bounds = partitions._bounds(query.args["where"].this, lambda node: node.name == "dt", [])
        guaranteed = left | right if op == "AND" else left & right
        assert bounds <= guaranteed, where
        assert bounds == (guaranteed if op == "AND" else guaranteed & {"equal"}), where
        result = syntax.analyze(query, {table: {"id", "dt", "amount"}}, {table: {"dt"}})
        assert (not result.partition_errors) == ("equal" in bounds or {"low", "high"} <= bounds)


def test_partition_proofs_belong_to_one_alias_and_one_key():
    table = "hive.air.sales"
    fields = list(product("ab", ("dt", "hr")))
    # ON has equality constraints on every key. Only WHERE contributes.
    on = " AND ".join(f"{a}.{k}=1" for a, k in fields)
    query = f"SELECT a.id FROM {table} a JOIN {table} b ON {on} WHERE "
    for dialect, forms in product(("Doris", "Presto"), product(range(3), repeat=4)):
        expected, where = set(), []
        for (alias, key), form in zip(fields, forms, strict=True):
            name = f"{alias}.{key}"
            if form == 0:
                where.append(f"1 <= {name}")
                expected.add(f"{table} ({alias}) 缺少 {key} 的有效 WHERE 分区过滤")
            elif form == 1:
                where.append(f"1 <= {name} AND 5 > {name}")
            else:
                where.append(f"({name}=1 OR {name} IN (2,3))")
        tree = syntax.parse_readonly(query + " AND ".join(where), dialect)
        actual = syntax.analyze(tree, {table: {"dt", "hr", "id"}}, {table: {"dt", "hr"}})
        assert sorted(actual.partition_errors) == sorted(expected)
        assert len(actual.pruned) == len(fields) - len(expected)


def test_mapping_writes_match_both_head_and_latest_approved_scope(engine):
    from semantica_agent.modules.projects.models import Project
    from semantica_agent.modules.semantics.ledger import require_mapping_versions
    from semantica_agent.modules.warehouse.models import DtbPullBatch, DtbPullConfig

    common = dict(project_id="p", created_at=EPOCH, updated_at=EPOCH)
    with create_session_factory(engine).begin() as db:
        project = Project(
            **common,
            name="p",
            project_type="warehouse",
            status="active",
            provision_state_json="{}",
            owner_token="own",
        )
        db.add(project)
        db.flush()
        cfg = DtbPullConfig(**common, scope_hash="a")
        db.add(cfg)
        for name, scope, status in (
            ("a1", "a", "succeeded"),
            ("a2", "a", "succeeded"),
            ("a3", "a", "failed"),
            ("a9", "a", "succeeded"),
            ("b1", "b", "succeeded"),
        ):
            # The lexical maximum is older than both tied, eligible batches.
            created = EPOCH - timedelta(microseconds=int(name == "a9"))
            db.add(
                DtbPullBatch(
                    **dict(common, created_at=created),
                    snapshot_status="imported",
                    batch_id=name,
                    scope_hash=scope,
                    status=status,
                    trigger_mode="manual",
                    triggered_by_user_id="u",
                    current_stage="done",
                    scope_snapshot_json="{}",
                    deadline_at=EPOCH,
                    started_at=EPOCH,
                )
            )
        for scope, pending, head in product(("a", "b", "missing"), (False, True), (None, "head")):
            cfg.scope_hash, cfg.baseline_pending, project.git_head = scope, pending, head
            cfg.approved_scope_hash = scope
            db.flush()
            expected = {"a": "a2", "b": "b1"}.get(scope)
            for batch, commit in product(
                (None, "a1", "a2", "a3", "a9", "b1"), (None, "head", "empty_tree")
            ):
                if not pending and batch and batch == expected and commit == (head or "empty_tree"):
                    require_mapping_versions(db, project, batch, commit)
                else:
                    with pytest.raises(AppError) as stale:
                        require_mapping_versions(db, project, batch, commit)
                    assert stale.value.code == "MAPPING_VERSION_STALE"


def test_frozen_topic_sections_preserve_revision_coordinates_and_rebind_types(monkeypatch):
    topic = topic_evidence
    monkeypatch.setattr(topic, "_active", lambda *_: [("doc", "v", "snapshot")])
    lines = [dict(text="金额", line_no=1, section_id="x")]
    monkeypatch.setattr(topic, "prepared_payload", lambda *_: dict(parser_version="p", lines=lines))
    file = dict(
        layer="knowledge",
        file_path="knowledge/air/topic.md",
        operation="create",
        yaml_content="# 标题\n金额",
    )
    doc = topic.parse_topic(file["file_path"], file["yaml_content"])
    binding = topic.TopicBinding(
        knowledge_ref=doc["ref"],
        section_anchor="p1",
        content_sha256=doc["sections"][0]["content_sha256"],
        source_evidence_refs=[dict(doc_id="doc", version_id="v", start_line=1, end_line=1)],
    )
    impact = {}
    revision = SimpleNamespace(project_id="p", revision=1)
    topic.freeze_topics(None, "p", [file], impact, [binding], 1)
    (row,) = impact["topic_evidence"]
    replacements = dict(
        review_revision=(2, True, 1.0, "1"),
        start_line=(1, 2.0),
        end_line=(3, 2.0),
        needs_rebind=(True, 0, 0.0),
    )
    for comparison in (False, True):
        result = topic.verify_topics(None, revision, [file], impact, comparison=comparison)
        assert len(result) == int(comparison)
        for key, values in replacements.items():
            for value in values:
                changed = dict(topic_evidence=[dict(row, **{key: value})])
                with pytest.raises(AppError) as stale:
                    topic.verify_topics(None, revision, [file], changed, comparison=comparison)
                assert stale.value.code == "TOPIC_REBIND_REQUIRED"
    topic.freeze_topics(None, "p", [file], impact, [], 1)
    (unbound,) = topic.verify_topics(None, revision, [file], impact, comparison=True)
    assert unbound["needs_rebind"] is True
    for flag in (1, 1.0):
        changed = dict(topic_evidence=[dict(unbound, needs_rebind=flag)])
        with pytest.raises(AppError) as stale:
            topic.verify_topics(None, revision, [file], changed, comparison=True)
        assert stale.value.code == "TOPIC_REBIND_REQUIRED"


def _run(status, seq):
    return SimpleNamespace(
        run_id="rid",
        session_id="sid",
        message_id="mid",
        status=status,
        active_slot="sid" if status in ("running", "clarifying", "planned") else None,
        seq=seq,
        clarification={"files": []},
    )


def test_terminal_frames_are_absorbing_and_release_the_slot_once():
    events = (
        "session.ready",
        "message.delta",
        "tool.call",
        "tool.result",
        "gap.reported",
        "sql.validated",
        "hitl.clarification",
        "plan.proposed",
        "clarification.resumed",
        "run.completed",
        "run.cancelled",
        "run.failed",
    )
    states = ("running", "clarifying", "planned", "completed", "cancelled", "failed")
    assert set(states) == set(get_args(journal.RunItem.model_fields["status"].annotation))
    next_status = {
        "hitl.clarification": "clarifying",
        "plan.proposed": "planned",
        "clarification.resumed": "running",
    }
    seq = z3.Int("cursor")
    for status, event in product(states, events):
        frames = []
        db = SimpleNamespace(add=frames.append, flush=lambda: None)
        run = _run(status, seq)
        before = vars(run).copy()
        allowed = (
            status == "running"
            or status in ("clarifying", "planned")
            and (
                event in ("run.cancelled", "run.failed", "plan.proposed")
                or status == "planned"
                and event == "clarification.resumed"
            )
        )
        try:
            journal.append(db, run, event)
        except AppError as exc:
            assert not allowed and exc.code == "CHAT_FINISHED"
            assert not frames and vars(run) == before
            continue
        assert allowed and before["active_slot"]
        (frame,) = frames
        assert frame.run_id == run.run_id and frame.event == event
        if event.startswith("run."):
            assert run.status == event.removeprefix("run.") and run.active_slot is None
            assert "files" not in run.clarification
        else:
            assert run.active_slot == "sid" and run.status == next_status.get(event, status)
        for value in (run.seq, frame.seq, frame.payload["seq"]):
            assert z3.is_true(z3.simplify(value == seq + 1))


def test_replay_is_exactly_the_requested_cursor_interval(chat):
    from test_chat_grants import start

    factory, *_ = start(chat)
    with factory.begin() as db:
        run = db.get(journal.ChatRun, "r1")
        for token in "甲乙丙丁":
            journal.append(db, run, "message.delta", delta=token)
        journal.append(db, run, "run.completed")
    with factory() as db:
        for rid, stop, after in product(("r1", "other"), range(6), (None, *range(7))):
            snapshot = SimpleNamespace(run_id=rid, seq=stop)
            frames = journal.stored_events(db, snapshot, after)
            expected = range((after or 0) + 1, stop + 1) if rid == "r1" else ()
            assert [(e.data["run_id"], e.data["seq"]) for e in frames] == [
                (rid, seq) for seq in expected
            ]


def test_replay_and_share_strip_details_using_only_current_citation_scope():
    run = SimpleNamespace(project_id="p", release_id="r")
    for share, removed, mode, deps, path in product(
        (False, True),
        (False, True),
        ("clear", "quarantine", "blocked", "dependency", "unknown"),
        (None, [], ["other"], ["x", "y", "other"]),
        ({}, dict(source_path=None), dict(source_path="src")),
    ):
        frozen = {"x": ["reason"]} if mode == "quarantine" else {}
        runtime = {"blocked": {"x"}, "dependency": {"y"}}.get(mode, set())
        blocked = set(frozen) | runtime
        scope = (
            None if mode == "unknown" else (blocked, {"doc"} if removed else set(), frozen, runtime)
        )
        row = dict(
            ref="x",
            doc_id="doc",
            zone="C",
            detail="detail",
            excerpt="excerpt",
            share_redacted=True,
            share_detail_refs=["old"],
            **path,
        )
        if deps is not None:
            row["detail_refs"] = deps
        event = journal.RunEvent(event="tool.result", data=dict(citations=[row], ranked_refs=["x"]))
        journal.visible_events(
            None, run, [event], {("p", "r"): scope}, settings=None, for_share=share
        )
        visible = not removed and (
            mode in ("clear", "dependency")
            or (path == {"source_path": None} and mode == "quarantine")
        )
        if not visible:
            assert event.data["citations"] == [] and event.data["citations_hidden"]
            assert "ranked_refs" not in event.data
            continue
        (current,) = event.data["citations"]
        assert "detail_refs" not in current
        redacted = bool(blocked and (deps is None or blocked.intersection(deps)))
        assert ("detail" not in current) == redacted
        assert current["excerpt"] == ("x" if redacted and path.get("source_path") else "excerpt")
        assert ("share_redacted" in current) == (redacted and share)
        if share:
            assert current["share_detail_refs"] == sorted(set(deps or ()) - blocked)
        else:
            assert "share_detail_refs" not in current


def test_streaming_retains_every_unicode_word_character_and_keyword_spelling():
    word = re.compile(r"[a-z0-9_`]", re.I)
    alphabet = tuple(filter(word.fullmatch, map(chr, range(0x110000))))
    assert set(producer._WORD) == set(alphabet)
    assert producer._LOOKBACK >= max(map(len, producer._SQL)) + 1
    for keyword in producer._SQL:
        variants = [filter(re.compile(c, re.I).fullmatch, alphabet) for c in keyword]
        for spelling in product(*variants):
            answer = producer._AnswerText()
            for char in spelling:
                assert answer.add(char) == ""
            with pytest.raises(ValueError):
                answer.finish()


def test_a_replayed_choice_never_consumes_two_revisions():
    version, expected = z3.Ints("version expected")

    def select_twice():
        run = _run("planned" if version > 0 else "clarifying", 0)
        option = dict(
            key="b", title="B", description="meaning", evidence_ref="C", can_generate_sql=True
        )
        run.clarification = {
            "options": [{"key": "a"}, option],
            "selected": "a" if version > 0 else None,
            "revision": version,
        }
        payload = SimpleNamespace(selected_option_key="b", expected_revision=expected)
        db = SimpleNamespace(
            execute=lambda _: SimpleNamespace(rowcount=1), add=lambda _: None, flush=lambda: None
        )
        try:
            changed = clarifications._choose(db, run, payload)
        except AppError as exc:
            assert exc.code == "CLARIFICATION_CHANGED" and run.seq == 0
            return z3.And(expected != version, run.clarification["revision"] == version)
        assert changed and not clarifications._choose(db, run, payload)
        assert run.status == "planned" and run.seq == 1 and run.clarification["selected"] == "b"
        return z3.And(expected == version, run.clarification["revision"] == version + 1)

    prove(select_twice, version >= 0, expected >= 0)


@pytest.mark.parametrize(("partial_left", "partial_right"), tuple(product((False, True), repeat=2)))
def test_overlap_iff_there_is_a_common_point(partial_left, partial_right):
    a, b, c, d = z3.Ints("first_left last_left first_right last_right")
    x, y, u, v = z3.Ints("from_left to_left from_right to_right")
    left, right = dict(start_line=a, end_line=b), dict(start_line=c, end_line=d)
    valid = [1 <= a, a <= b, 1 <= c, c <= d]
    if partial_left:
        left.update(start_offset=x, end_offset=y)
        valid.extend([a == b, 0 <= x, x < y])
    if partial_right:
        right.update(start_offset=u, end_offset=v)
        valid.extend([c == d, 0 <= u, u < v])
    shared = z3.If(a > c, a, c) <= z3.If(b < d, b, d)
    if partial_left and partial_right:
        shared = z3.And(shared, z3.If(x > u, x, u) < z3.If(y < v, y, v))
    prove(
        lambda: z3.And(spans_overlap(left, right) == shared, spans_overlap(right, left) == shared),
        *valid,
    )


def test_admission_treats_budget_and_concurrency_limits_separately():
    """One arbitrary resource column across the task, concept and attempt scopes."""
    amount = z3.Int("debit")
    scopes, funds, slots = [], [], []
    for name in ("task", "concept", "attempt"):
        spent, limit, flying, capacity = z3.Ints(
            f"{name}_used {name}_limit {name}_running {name}_capacity"
        )
        overrun = z3.Bool(name + "_overrun")
        scopes.append(
            SimpleNamespace(
                usage=dict(calls=spent, in_flight=flying, overruns=overrun),
                limits=dict(calls=limit, concurrency=capacity),
            )
        )
        funds.extend([z3.Not(overrun), amount <= limit - spent])
        slots.append(flying < capacity)

    def admit():
        denied = budget_ledger._budget_error(scopes, {"calls": amount})
        if denied is None:
            return z3.And(*funds, *slots)
        if isinstance(denied, budget_ledger.ConcurrencyBusyError):
            return z3.And(*funds, z3.Not(z3.And(*slots)))
        assert isinstance(denied, BudgetError)
        return z3.Not(z3.And(*funds))

    prove(admit, amount >= 0)


def test_counter_adjustments_are_atomic_and_never_wrap():
    bound = 2**63 - 1
    initial, charge, active = z3.Ints("initial delta active")

    def adjust():
        scope = SimpleNamespace(usage=dict(calls=initial, in_flight=active))
        total = initial + charge
        legal = z3.And(total >= 0, total <= bound, active > 0)
        try:
            budget_ledger._charge(scope, calls=charge, in_flight=-1)
        except BudgetError:
            assert scope.usage == dict(calls=initial, in_flight=active)
            return z3.Not(legal)
        return z3.And(legal, scope.usage["calls"] == total, scope.usage["in_flight"] == active - 1)

    prove(adjust, initial >= 0, initial <= bound, active >= 0, active <= bound)


def test_migration_limits_bind_the_task_and_only_the_current_piece():
    fields = ("calls", "inputs", "outputs", "piece_calls", "repairs")
    values = z3.Ints("calls inputs outputs local repairs")
    limits = dict(
        stage1_max_model_calls_per_task=z3.Int("max_calls"),
        stage1_max_reserved_input_tokens=z3.Int("max_inputs"),
        stage1_max_reserved_output_tokens=z3.Int("max_outputs"),
        stage1_max_model_calls_per_piece=z3.Int("max_local"),
        stage1_max_repair_calls_per_piece=z3.Int("max_repairs"),
    )
    initial = dict(zip(fields, values, strict=True))
    tally = checkpoints._Reservations(**initial)
    exceeded = z3.Or(*(u > m for u, m in zip(values, limits.values(), strict=True)))
    prove(lambda: z3.Xor(tally.fits(limits), exceeded))
    for stage, local, x, y in product(
        ("extract", "repair_1", "audit_repair"), (False, True), (1, 17), (1, 37)
    ):
        charged = checkpoints._Reservations(**initial)
        charged.charge(dict(input_upper=x, output_reserved=y), stage, local)
        delta = (1, x, y, int(local), int(local and stage == "repair_1"))
        for key, n in zip(fields, delta, strict=True):
            assert z3.is_true(z3.simplify(getattr(charged, key) - initial[key] == n))
    for invalid, field in product((0, -1, True, 1.0, None), ("input_upper", "output_reserved")):
        cost = dict(input_upper=1, output_reserved=1)
        cost[field] = invalid
        charged = checkpoints._Reservations()
        with pytest.raises(ValueError, match="INVALID_RESERVATION"):
            charged.charge(cost, "repair", True)
        assert charged == checkpoints._Reservations()


def test_verification_groups_cover_each_source_once_in_order_or_stop():
    # Test every capacity oracle on all nonempty intervals, including nonmonotone
    # ones. A legal cut is forced by the hard cap or a failing next extension.
    for size in range(5):
        units = tuple(range(size))
        intervals = [units[i:j] for i in units for j in range(i + 1, size + 1)]
        candidates = []
        for cuts in product((False, True), repeat=max(0, size - 1)):
            edges = [0, *(i for i, cut in enumerate(cuts, 1) if cut), size]
            candidates.append([units[i:j] for i, j in pairwise(edges) if i < j])
        for cap, mask in product(range(1, 5), range(1 << len(intervals))):
            fits = {group for i, group in enumerate(intervals) if mask & (1 << i)}

            def build(group, fits=fits):
                if tuple(group) not in fits:
                    raise BudgetError("test capacity")
                return tuple(group)

            expected = [
                groups
                for groups in candidates
                if all(
                    len(g) <= cap
                    and all(g[:k] in fits for k in range(1, len(g) + 1))
                    and (len(g) == cap or g[-1] == size - 1 or (*g, g[-1] + 1) not in fits)
                    for g in groups
                )
            ]
            if expected:
                assert [semantic_verify._partition(units, build, cap)] == expected
            else:
                with pytest.raises(BudgetError):
                    semantic_verify._partition(units, build, cap)


def test_adjacent_scan_windows_partition_utc_instants_for_all_fixed_offsets():
    def instant(name):
        local, offset, shift = z3.Ints(f"{name} {name}_offset {name}_shift")
        return local - 10**6 * offset, (local + 10**6 * shift) - 10**6 * (offset + shift)

    s, s2 = instant("start")
    t, t2 = instant("record")
    e, e2 = instant("end")
    f, f2 = instant("next_end")
    left = z3.And(s <= t, t < e)
    right = z3.And(e2 <= t2, t2 < f2)
    prove(
        lambda: z3.And(
            left == z3.And(s2 <= t2, t2 < e2),
            e - s == e2 - s2,
            z3.Not(z3.And(left, right)),
            z3.Or(left, right) == z3.And(s <= t, t < f),
        ),
        s < e,
        e < f,
    )


def test_coverage_balance_counts_quarantined_mentions_separately_from_locations():
    # Each included location has at least one mention. A merged location routes
    # one rule covering all of its mentions, all other locations route nothing.
    def invariant(n, merged, verified, isolated, required, quarantined):
        gap = required - merged - quarantined
        unresolved = n - merged - isolated
        return z3.And(
            merged >= 0,
            verified >= 0,
            isolated >= 0,
            merged + verified + isolated <= n,
            quarantined >= isolated,
            z3.Or(isolated > 0, quarantined == 0),
            gap >= unresolved,
            z3.Or(unresolved > 0, gap == 0),
        )

    values = z3.Ints("n merged verified isolated required quarantined")
    n, m, v, q, required, quarantined = values
    k = z3.Int("mentions")
    current = invariant(*values)
    prove(lambda: invariant(0, 0, 0, 0, 0, 0))
    for delta in (
        (1, 1, 0, 0, 1, 0),
        (1, 0, 1, 0, k, 0),
        (1, 0, 0, 0, k, 0),
        (1, 0, 0, 1, k, k),
        (0, 0, 0, 0, 0, 0),
    ):
        new = [x + dx for x, dx in zip(values, delta, strict=True)]
        prove(lambda new=new: invariant(*new), current, k >= 1)
    prove(
        lambda: z3.And(
            m >= 0,
            m <= m + v,
            m + v <= n,
            (required == m) == (m == n),
            (required == m + quarantined) == (m + q == n),
        ),
        current,
    )


def test_rule_writes_follow_the_state_graph_and_preserve_mentions():
    from test_evidence_ledger import rule, step

    claim = rule()
    target = claim["target"]
    item = SimpleNamespace(rules=[], mentions=[dict(mention_id=m) for m in ("a", "b")])
    initial = dict(step(claim, "EXTRACTED"), mention_ids=["a"])
    (base,) = evidence_ledger._advance(target, item, [initial])
    paths = [
        (None, "EXTRACTED", "VERIFIED", "MERGED"),
        ("EXTRACTED", "FAILED", "EXTRACTED"),
        ("VERIFIED", "FAILED"),
        ("EXTRACTED", "CONFLICTED"),
        ("VERIFIED", "CONFLICTED"),
    ]
    edges = {edge for path in paths for edge in pairwise(path)}
    states = sorted({b for _, b in edges})
    for old, new, ids, duplicate in product(
        (None, *states), states, ([], ["a"], ["b"], ["a", "b"], ["other"]), (False, True)
    ):
        prior = [dict(base, status=old)] if old else []
        item.rules = prior
        entry = dict(step(claim, new), mention_ids=ids)
        valid = ids in (["a"], ["b"], ["a", "b"]) if not old else ids == ["a"]
        if valid and not duplicate and (old, new) in edges:
            (result,) = evidence_ledger._advance(target, item, [entry])
            assert (result["status"], result["mention_ids"]) == (new, ids)
        else:
            with pytest.raises(AppError):
                evidence_ledger._advance(target, item, [entry] * (1 + duplicate))
        assert item.rules == ([dict(base, status=old)] if old else [])


def test_reconciliation_forgets_only_provably_unsent_attempts(monkeypatch):
    """A legacy map owns two requests. Even one receipt prevents automatic rollback."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    records = synthesis_records
    run = SimpleNamespace(project_id="p", task_id="task", run_id="r", version=1)
    engine = create_engine("sqlite://")
    for model in (records.BatchRecord, budget_ledger._Reservation):
        model.__table__.create(engine)
    now = datetime.now(UTC)
    monkeypatch.setattr(budget_ledger, "_expire", lambda *_: None)
    statuses = (None, "reserved", "settled", "unknown")
    for stage in ("map", "extract"):
        phases = ("map", "verify") if stage == "map" else (stage,)
        ids = [records.request_id("r", "new", phase) for phase in phases]
        prior_ids = [records.request_id("r", "old", phase) for phase in phases]
        histories = [[], [dict(request="old", version=1, reconciled=True)]]
        if stage == "extract":
            histories.append([dict(request="old", version=1, outcome="retry_validation")])
        layouts = ("fenced", "legacy", "legacy_without_ids")
        for history, layout, ack, seen in product(
            histories, layouts, (False, True), product(statuses, repeat=len(ids))
        ):
            receipts = []
            for key, status in zip(ids, seen, strict=True):
                # A matching key owned by a different task or project must not block a retry.
                for pid, task, value in (
                    ("p", "task", status),
                    ("p", "other", "reserved"),
                    ("other", "task", "reserved"),
                ):
                    if value:
                        receipts.append(
                            budget_ledger._Reservation(
                                project_id=pid,
                                task_id=task,
                                request_id=f"{key}/model/1",
                                status=value,
                                concept_id="r",
                                attempt_id="a",
                                reserved={},
                                created_at=now,
                                expires_at=now,
                            )
                        )
            last = dict(request="new", version=1)
            if layout == "fenced":
                last["fenced_dispatch"] = True
            saved = [] if layout == "legacy_without_ids" else ids
            row = records.BatchRecord(
                run_id=run.run_id,
                ordinal=1,
                inputs=[],
                stage=stage,
                digest="d",
                state="sent",
                attempts=[*history, last.copy()],
                request_ids=saved.copy(),
            )
            can_forget = layout == "fenced" and not any(seen)
            with Session(engine, autoflush=False) as db:
                db.add_all([row, *receipts])
                db.flush()
                if "reserved" in seen or (not can_forget and not ack):
                    with pytest.raises(AppError) as error:
                        records.reconcile(db, run, ack=ack)
                    assert error.value.code == "SYNTHESIS_USAGE_UNCERTAIN"
                    assert (row.state, row.request_ids, row.attempts) == (
                        "sent",
                        saved,
                        [*history, last],
                    )
                    continue
                records.reconcile(db, run, ack=ack)
                if not can_forget:
                    assert (row.state, row.request_ids) == ("retry", saved)
                    assert row.attempts == [*history, dict(last, reconciled=True)]
                else:
                    assert row.attempts == history
                    if history and history[0].get("reconciled"):
                        assert (row.state, row.request_ids) == ("retry", prior_ids)
                    else:
                        assert (row.state, row.request_ids) == (
                            "rejected" if history else "retry",
                            [],
                        )
                # A recovered record must itself be valid when read by the next attempt.
                records._validate_record_receipts(
                    db, run, stage, "d", row.state, row.request_ids, row.attempts
                )


def test_every_positive_model_request_respects_its_reserves():
    target, window, reserve, margin, size = z3.Ints("target window reserve margin size")
    # Use the effective target and reserve after optional settings have been resolved.
    budget = SimpleNamespace(
        target_input=target,
        window=window,
        margin=margin,
        output_reserve=reserve,
        audit_target_input=None,
        audit_output_reserve=reserve,
    )

    def fits():
        allowed = z3.And(size <= target, size <= 64_000, size + reserve + margin <= window)
        generation = ModelBudget.input_limit.fget(budget)
        audit = ModelBudget.audit_input_limit.fget(budget)
        return z3.And(generation >= 0, audit == generation, (size <= generation) == allowed)

    prove(fits, size > 0, target > 0, window > 0, reserve > 0, margin > 0)


def test_verifier_names_form_independent_slots():
    # Three distinct names plus the empty slot represent every possible equality pattern.
    for primary, first, second in product(("", "a", "b", "c"), repeat=3):
        valid = (not first or first != primary) and (
            not second or bool(first) and second not in (first, primary)
        )
        assert (slot_error(primary, first, second) is None) == valid


def test_only_the_current_gateway_version_within_ttl_can_be_fresh():
    now = datetime(2026, 1, 1, tzinfo=UTC)
    cfg = SimpleNamespace(base_url="gateway", version=2)
    settings = SimpleNamespace(model_capability_stale_seconds=60)
    row = SimpleNamespace(
        snapshot_id="s",
        model_id="m",
        vision_status="supported",
        thinking_status="unknown",
        thinking_levels_json="[]",
        latency_ms=1,
        diagnostic=None,
        probe_status="ok",
    )
    zones = (None, UTC, timezone(timedelta(hours=8)), timezone(timedelta(hours=-8)))
    for other, version, offset, zone in product((False, True), (1, 2, 3), (-1, 0, 1), zones):
        row.gateway_base_url = "other" if other else cfg.base_url
        row.gateway_config_version = version
        stamp = now - timedelta(seconds=60, microseconds=offset)
        row.probed_at = stamp.astimezone(zone) if zone else stamp.replace(tzinfo=None)
        item = runners._serialize_capability(row, cfg, settings, now)
        assert item.snapshot_stale is (other or version != 2 or offset > 0)
        assert item.probed_at_utc == stamp.strftime("%Y-%m-%dT%H:%M:%SZ")
        if other:
            assert item.stale_reason == "gateway_changed"
        elif version != 2:
            assert item.stale_reason == "config_version_changed"
        else:
            assert item.stale_reason == ("ttl_expired" if offset > 0 else None)


def test_evaluation_report_retries_only_failed_cases_without_execution_ids(monkeypatch):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(runs, "_utc_now", lambda: now)
    statuses = get_args(runs.EvalResult.model_fields["status"].annotation)
    assert len(statuses) == 7
    gold = runs.Gold(question="结算口径")
    for status, job, delta, ids in product(
        statuses, get_args(jobs.JobState), (-1, 0, 1), ([], ["candidate", "gold"])
    ):
        query = dict(
            candidate_sql="SELECT 1",
            gold_sql="SELECT 1",
            dialect="Doris",
            token="test",
            expires_at=(now + timedelta(microseconds=delta)).isoformat(),
        )
        task = SimpleNamespace(
            status=status, execution_ids=ids, case_id="case", revision=1, report=dict(query=query)
        )
        item = runs.result(task, gold, job)
        expected, error = status, None
        if status == "pending_confirmation" and delta <= 0:
            expected, error = "failed", "EVAL_CONFIRMATION_EXPIRED"
        if status in ("queued", "running", "querying") and job in ("failed", "needs_reconcile"):
            expected, error = "failed", "EVAL_JOB_INTERRUPTED"
        assert (item.status, item.error_code) == (expected, error)
        assert (item.query is not None) == (expected == "pending_confirmation")
        assert item.retryable is (expected == "failed" and not ids)


def test_crossing_scalar_tolerance_matches_can_be_uncrossed():
    a, b, c, d, epsilon = z3.Reals("a b c d epsilon")

    def near(x, y):
        return z3.And(x - y <= epsilon, y - x <= epsilon)

    prove(
        lambda: z3.And(near(a, c), near(b, d)), epsilon >= 0, a <= b, c <= d, near(a, d), near(b, c)
    )


def test_multicolumn_matching_covers_every_four_by_four_graph():
    # Left vertex i has a 2 only in position i. With tolerance 1 a right 0/1
    # vector is adjacent exactly when it has a 1 there. Reordering vertices
    # does not change existence of a perfect matching. Keep repeated columns.
    left = sorted(tuple(Decimal(2 * (i == j)) for i in range(4)) for j in range(4))
    vectors = product((Decimal(0), Decimal(1)), repeat=4)
    for right in combinations_with_replacement(vectors, 4):
        possible = any(all(row[i] for i, row in enumerate(order)) for order in permutations(right))
        assert scoring._bijection(left, right, Decimal(1)) is possible, right


def test_unresolved_metrics_are_exactly_cycles_missing_parents_and_their_consumers():
    from semantica_agent.modules.builds.graph_utils import manifest_dependencies

    def invalid(ref, path, arguments):
        if ref in path or ref not in arguments:
            return True
        return any(invalid(p, path | {ref}, arguments) for p in arguments[ref])

    nodes = ["metric:a", "metric:b", "metric:c"]
    choices = [*nodes, "metric:missing"]
    edges = list(product(nodes, choices))
    for mask in range(1 << len(edges)):
        arguments = {ref: [] for ref in nodes}
        for i, (ref, parent) in enumerate(edges):
            if mask & (1 << i):
                arguments[ref].append(parent)
        evidence = {}
        for ref, parents in arguments.items():
            payload = dict(
                depends_on_metrics=parents[:1],
                expression_dependencies=parents[1:2],
                deprecated={"replacement_ref": parents[2]} if len(parents) > 2 else {},
            )
            evidence[ref] = dict(
                sources=parents[3:] + parents[:1] + ["knowledge:k"], payload=payload
            )
        actual, unknown = manifest_dependencies(dict(evidence=evidence))
        for parent in choices + ["knowledge:k"]:
            assert actual.get(parent, set()) == {r for r in nodes if parent in arguments[r]}

        assert unknown == {r for r in nodes if invalid(r, set(), arguments)}
