"""S16 isolation, target selection and recovery queries against independent oracles."""

from datetime import UTC, datetime
from itertools import product
from types import SimpleNamespace

import pytest
import z3
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine, event
from sqlalchemy.orm import Session
from test_invariant_proofs import prove

from semantica_agent.core.errors import AppError
from semantica_agent.modules.distillation import synthesis_preview as preview
from semantica_agent.modules.distillation import synthesis_records as records
from semantica_agent.modules.distillation import synthesis_tasks as tasks
from semantica_agent.modules.distillation.budget_ledger import _Reservation
from semantica_agent.modules.distillation.evidence_ledger import Evidence

_DOC = st.sampled_from(("doc_a", "doc_b"))
_VERSION = st.sampled_from(("v1", "v2"))
_LINE = st.integers(1, 12)
_RANGE = st.tuples(_LINE, _LINE).map(sorted)


def test_only_static_wire_fields_are_shared_across_frozen_configurations(monkeypatch):
    from semantica_agent.modules.distillation import semantic_verify as wire

    window = SimpleNamespace(version="v", output_reserve=8000, audit_output_reserve=4000)
    model = SimpleNamespace(model="a", version=1, disable_thinking=False, window=window)
    policy = SimpleNamespace(protocol_version="semantic_v2", escalation=None)
    prompts, schemas = wire.PROMPTS, wire.SCHEMAS
    for reverse, enabled, thinking in product((True, False), repeat=3):
        monkeypatch.setattr(wire, "PROMPTS", prompts[::-1] if reverse else prompts)
        monkeypatch.setattr(wire, "SCHEMAS", schemas[::-1] if reverse else schemas)
        model.disable_thinking = thinking
        policy.policy_digest = str((reverse, enabled, thinking))
        settings = SimpleNamespace(stage2_partial_quarantine_enabled=enabled)
        args = dict(policy=policy, settings=settings)
        cfg = records.configuration([model], **args)
        assert cfg["prompt"] == records.digest(wire.PROMPTS)
        assert cfg["schema"] == records.digest([s.model_json_schema() for s in wire.SCHEMAS])
        assert cfg["policy_digest"] == policy.policy_digest
        assert cfg.get("partial_quarantine_enabled", False) is enabled
        assert cfg["models"][0].get("disable_thinking", False) is thinking
        signature = records.digest(cfg)
        cfg["models"].clear()
        cfg["partition_caps"].clear()
        assert records.digest(records.configuration([model], **args)) == signature


def test_indexed_closed_intervals_agree_with_pairwise_comparisons():
    """Two arbitrary intervals exercise ordering, equal starts and nested endpoints."""
    a, b, c, d, left, right = z3.Ints("a b c d left right")
    key = ("doc", "v")

    def claim():
        index = preview._line_index([(*key, a, b), (*key, c, d)])
        overlaps = z3.Or(z3.And(a <= right, left <= b), z3.And(c <= right, left <= d))
        contains = z3.Or(z3.And(a <= left, right <= b), z3.And(c <= left, right <= d))
        return z3.And(
            preview._covers(index, key, right, left) == overlaps,
            preview._covers(index, key, left, right) == contains,
        )

    prove(claim, a <= b, c <= d, left <= right)


@given(
    excluded=st.lists(st.tuples(_DOC, _VERSION, _RANGE), max_size=50),
    probe=st.tuples(_DOC, _VERSION, _RANGE),
)
def test_indexed_containment_agrees_with_single_span_lookup(excluded, probe):
    spans = {(d, v, start, end) for d, v, (start, end) in excluded}
    index = preview._line_index(spans)
    doc, version, (start, end) = probe
    for span in ((doc, version, start, end), (doc, version, None, None)):
        assert preview.is_span_excluded(span, spans, index) == preview.is_span_excluded(span, spans)


@settings(max_examples=80, deadline=None)
@given(
    excluded=st.lists(st.tuples(_DOC, _VERSION, _RANGE), max_size=15),
    published=st.lists(
        st.tuples(
            st.sampled_from(("anchor", "merged", "binding", "ref", "manual")),
            _DOC,
            _VERSION | st.just(""),
            _RANGE | st.just([None, None]) | st.tuples(_LINE, st.none()),
        ),
        max_size=12,
    ),
)
def test_publication_matches_intersection_by_document_version_and_closed_lines(excluded, published):
    engine = create_engine("sqlite://")
    Evidence.__table__.create(engine)
    runs = [SimpleNamespace(run_id=k) for k in ("q", "m")]
    anchors, bindings, refs = [], [], []
    expected = True
    with Session(engine) as db:

        def row(run, i, span, status):
            db.add(
                Evidence(
                    run_id=run,
                    fingerprint=run + str(i),
                    anchor=span,
                    status=status,
                    required=True,
                    rules=[],
                    mentions=[],
                    reason="",
                )
            )

        for i, (doc, ver, (a, b)) in enumerate(excluded):
            span = dict(doc_id=doc, version_id=ver, start_line=a, end_line=b)
            row("q", i, span, "QUARANTINED")
        for i, (kind, doc, ver, (a, b)) in enumerate(published):
            span = dict(doc_id=doc, version_id=ver, start_line=a, end_line=b)
            if kind == "merged":
                row("m", i, span, "MERGED")
            elif kind == "binding":
                bindings.append(dict(source_evidence_refs=[span]))
            elif kind == "ref":
                refs.append(f"{doc}@{ver}#2-4")
            elif kind == "manual":
                anchors.append(dict(span, source_type="manual", evidence_id="q0"))
                continue
            else:
                anchors.append(preview.EvidenceAnchorInput(**span))
            for other, version, (lo, hi) in excluded:
                if doc != other or (ver and ver != version):
                    continue
                if kind == "ref" or a is None or b is None or max(a, lo) <= min(b, hi):
                    expected = False
        assert preview.publication_closed(db, runs, anchors, bindings, refs) == expected
        if excluded:
            assert not preview.publication_closed(db, runs, [dict(evidence_id="q0")])


def test_publication_reads_unflushed_anchors_and_rejects_shared_source_ids():
    engine = create_engine("sqlite://")
    Evidence.__table__.create(engine)
    runs = [SimpleNamespace(run_id=k) for k in ("a", "b")]
    span = dict(doc_id="doc_a", version_id="v", start_line=1, end_line=3)
    other = dict(span, version_id="new")
    with Session(engine, autoflush=False) as db:
        common = dict(fingerprint="id", rules=[], mentions=[], required=True, reason="")
        source = Evidence(run_id="a", status="QUARANTINED", anchor=span, **common)
        db.add_all([source, Evidence(run_id="b", status="MERGED", anchor=other, **common)])
        db.flush()
        assert not preview.publication_closed(db, runs)
        assert preview.publication_closed(db, runs[:1], [other])
        source.anchor = other
        assert not preview.publication_closed(db, runs[:1], [other])


def test_target_selection_preserves_local_decisions_and_unknown_names():
    dispositions = ("ELIGIBLE", tasks.PHYSICAL_ONLY, tasks.NAVIGATION_ONLY, None)
    for left, right in product(dispositions, repeat=2):
        docs = {}
        for doc, disposition in enumerate((left, right)):
            item = dict(target_key=tasks.target_key("Straße"), disposition=disposition)
            docs[str(doc)] = dict(terms=["Straße", "待核实"], _d4_triage=[item])
        for selection in (["0"], ["1"], ["0", "1"]):
            case = dict(mode="selected", doc_ids=selection)
            eligible = any((left, right)[int(k)] in (None, "ELIGIBLE") for k in selection)
            for target in (None, " STRASSE ", "未发现"):
                scope = tasks.MigrationScope(**case, target=target)
                if target == "未发现":
                    with pytest.raises(AppError) as error:
                        tasks._select_targets(None, "p", scope, docs, {})
                    assert error.value.code == "SYNTHESIS_SCOPE_CHANGED"
                else:
                    terms = ["Straße"] if eligible else []
                    if target is None:
                        terms.append("待核实")
                    assert tasks._select_targets(None, "p", scope, docs, {}) == (
                        len(selection),
                        terms,
                        True,
                    )


@pytest.mark.parametrize("repeats", [1, 125, 251])
def test_receipts_preserve_order_multiplicity_dirty_status_and_task_isolation(repeats):
    engine = create_engine("sqlite://")
    _Reservation.__table__.create(engine)
    run = SimpleNamespace(project_id="p", task_id="t", run_id="r")
    now = datetime.now(UTC)
    rows = [
        SimpleNamespace(
            stage="extract",
            request_ids=["two", "one", "two", "missing"] * repeats,
            attempts=[dict(request="token")],
        )
    ]
    derived = records.request_id("r", "token", "extract")
    with Session(engine, autoflush=False) as db:
        for project, task, key in (
            ("p", "t", derived),
            ("p", "t", "two"),
            ("p", "other", "missing"),
            ("other", "t", "missing"),
            ("p", "t", "one"),
        ):
            receipt = _Reservation(
                project_id=project,
                task_id=task,
                request_id=f"{key}/model/1",
                concept_id="r",
                attempt_id="a",
                status="reserved",
                reserved={},
                created_at=now,
                expires_at=now,
            )
            db.add(receipt)
        db.flush()
        receipt.status = "unknown"
        queries = []
        event.listen(engine, "before_cursor_execute", lambda *args: queries.append(args[2]))
        expected = [("two", "reserved"), ("one", "unknown"), ("two", "reserved")]
        assert list(records._sent_receipts(db, run, rows)) == expected * repeats + [
            (derived, "reserved")
        ]
        assert len(queries) <= 1 + (repeats * 4) // 500


def test_evidence_preload_preserves_run_and_session_state_at_batch_boundaries():
    from semantica_agent.modules.distillation.semantic_pipeline import _preload_evidence

    engine = create_engine("sqlite://")
    Evidence.__table__.create(engine)
    with Session(engine, autoflush=False) as db:
        ids = [str(i) for i in range(501)]
        common = dict(anchor={}, mentions=[], rules=[], status="PENDING", required=True, reason="")
        for key in ids:
            db.add(Evidence(run_id="current", fingerprint=key, **common))
        for key in ("0", "other"):
            db.add(Evidence(run_id="unrelated", fingerprint=key, **common))
        db.flush()
        dirty = db.get(Evidence, ("current", "0"))
        expired = db.get(Evidence, ("current", "1"))
        dirty.status = "VERIFIED"
        queries = []
        event.listen(engine, "before_cursor_execute", lambda *args: queries.append(len(args[3])))
        for count in (0, 1, 500, 501, 502):
            db.expire(expired)
            keys = (ids + ["other"])[:count]
            queries.clear()
            loaded = _preload_evidence(
                db, "current", dict.fromkeys(keys[::2]), dict.fromkeys(keys[1::2] + keys[:1])
            )
            assert loaded.keys() == set(ids[:count])
            assert all(db.get(Evidence, ("current", key)) is row for key, row in loaded.items())
            if count:
                assert loaded["0"] is dirty and dirty.status == "VERIFIED"
            if count > 1:
                assert loaded["1"] is expired and expired.status == "PENDING"
            assert len(queries) <= (count + 499) // 500 and max(queries, default=0) <= 501
