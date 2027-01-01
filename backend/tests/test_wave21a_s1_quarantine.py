"""Stage 1 question ownership at the final staging decision."""

import json
from types import SimpleNamespace

import pytest
from test_stage1_wave_b import span

from semantica_agent.core.errors import AppError
from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents import semantic_wire as wire
from semantica_agent.modules.documents import snapshots
from semantica_agent.modules.documents.semantic_extraction import (
    REDACTED_MAPPING,
    defect,
    redaction_tokens,
)
from semantica_agent.semantic_audit.wire import EvidenceIndex


def finish(*pairs, private=False, marker=False, invalidated=False, failure=None):
    spans = [span("p1_s1", "A\nB"), span("p1_s2", "C\nD", 3), span("p1_s3", "E", 5)]
    accepted, blocking, exhausted = [s.source_id for s in spans]
    sources = [
        dict(
            source_id=s.source_id,
            claims=[dict(lines=s.start_line, term="T", type="definition", claim=s.text[0])],
        )
        for s in spans
    ]
    questions = [
        dict(category="definition", question="A?", impact="X 987654", left_line=a, right_line=b)
        for a, b in pairs
    ]
    extraction = wire.materialize_extract_v3(
        wire.Stage1ExtractWireV3(sources=sources, questions=questions),
        version_id="v",
        spans=spans,
        evidence=EvidenceIndex(spans),
    )
    # Simulate late changes after the wire has resolved the original anchors.
    if marker:
        extraction.business_questions[0].impact = f"X {REDACTED_MAPPING}"
    if failure in ("missing", "empty"):
        extraction.business_questions[0].right_line = 7
        if failure == "empty":
            extraction.business_questions[0].left_line = 6
    if invalidated:
        extraction.mentions[1].normalized_term = REDACTED_MAPPING

    verifiers = [SimpleNamespace(role=v, model=v) for v in ("verifier_1", "verifier_2")]
    if failure == "quorum_mismatch":
        verifiers.pop()
    verdicts = {accepted: "PASS", blocking: "FAIL_BLOCKING", exhausted: "FAIL_REPAIRABLE"}
    if failure == "incomplete_verdict":
        verdicts[exhausted] = "INCOMPLETE"
    votes = {
        v.role: {
            key: SimpleNamespace(
                model_dump=lambda key=key, value=value: dict(source_id=key, verdict=value)
            )
            for key, value in verdicts.items()
        }
        for v in verifiers
    }
    decision = SimpleNamespace(
        accepted_source_ids={accepted},
        blocking_source_ids={blocking},
        defects_by_source={
            accepted: [],
            blocking: [defect("UNRESOLVED_REFERENCE")],
            exhausted: [defect("PHYSICAL_LEAK" if failure == "unsafe" else "MISSING_OBLIGATION")],
        },
    )
    outcome = migration.PieceResult(spans, extraction, [], [], decision, votes, True)
    runner = SimpleNamespace(
        policy=SimpleNamespace(
            primary=SimpleNamespace(model="p"), verifiers=verifiers, quorum=2, policy_digest="d"
        ),
        checkpoints=SimpleNamespace(mark_batch_stage=lambda *args: None),
        advisory_notes=[],
        is_legacy_replacement=False,
        strict_restrictions=True,
        incomplete_repair=failure == "incomplete_repair",
        rejected_tokens=[redaction_tokens("0" * 16, {"987654"})] if private else [],
        extract_piece=lambda *args: extraction,
        audit_piece=lambda *args: outcome,
    )
    generated, audited, *_ = migration.finish_semantic(
        runner,
        [1],
        "knowledge_only",
        [],
        ["warning"] if failure == "parser" else [],
        "stage1-semantic-v3",
        lambda *args: spans,
        None,
        partial_quarantine_enabled=True,
    )
    return generated, audited


@pytest.mark.parametrize("pairs", [(), ((3, 4),), ((3, 5),), ((3, 4), (4, 5))])
def test_only_questions_owned_entirely_by_removed_sources_are_stripped(pairs):
    generated, audited = finish(*pairs)
    assert audited.get("partial_quarantine"), audited["semantic_audit"]
    assert audited["final_status"] == "migrating"
    assert {s["source_id"] for s in audited["quarantined_sources"]} == {"p1_s2", "p1_s3"}
    assert [m["start_line"] for m in audited["verified_mentions"]] == [1]
    assert generated["business_questions"] == audited["business_questions"] == []
    assert audited["semantic_audit"]["question_diagnostics"] == dict(
        generated=len(pairs), accepted=0, blocked_owner=len(pairs), withheld=0
    )


@pytest.mark.parametrize(
    ("pairs", "options"),
    [
        (((1, 3),), {}),
        (((1, 2),), {}),
        (((1, 2),), {"private": True}),
        (((3, 4),), {"private": True}),
        (((3, 4),), {"marker": True}),
        (((3, 4),), {"failure": "missing"}),
        (((3, 4),), {"failure": "empty"}),
        (((3, 4), (1, 3)), {}),
        (((3, 4),), {"invalidated": True}),
    ],
)
def test_one_ineligible_question_blocks_the_document(pairs, options):
    generated, audited = finish(*pairs, **options)
    assert not audited.get("partial_quarantine")
    assert audited["final_status"] == "verify_warning"
    receipt = audited["semantic_audit"]
    assert receipt["quarantine_denial_reason"] == "business_questions_present"
    if options.get("private") or options.get("marker") or options.get("invalidated"):
        assert generated["business_questions"] == audited["business_questions"] == []
    if pairs == ((1, 2),):
        assert len(audited["business_questions"]) == (0 if options else 1)
        assert receipt["question_diagnostics"]["withheld"] == int(bool(options))


@pytest.mark.parametrize(
    "failure", ["incomplete_repair", "incomplete_verdict", "quorum_mismatch", "unsafe", "parser"]
)
def test_question_is_never_stripped_if_removal_fails(failure):
    generated, audited = finish((3, 5), failure=failure)
    assert not audited.get("partial_quarantine")
    assert audited["final_status"] == "verify_warning"
    assert len(generated["business_questions"]) == 1
    assert not any(d.get("quarantined") for d in audited["verification_diffs"])


def test_validate_partial_stages_single_and_multi_piece_cross_votes():
    _, audited = finish((3, 5))
    sec = audited["verified_mentions"][0]["section_id"]
    lines = [
        {"line_number": n, "section_id": sec, "text": ch}
        for n, ch in enumerate(["A", "B", "C", "D", "E"], start=1)
    ]
    anchor = json.dumps(
        {"_execution": {"protocol": "stage1-semantic-v3", "partial_quarantine_enabled": True}}
    )
    single_task = SimpleNamespace(
        batch_plan_sha256="a" * 64,
        generate_model="p",
        verify_model="verifier_1,verifier_2",
        batches=[SimpleNamespace(anchor_json=anchor, verified_json="{}")],
    )
    snapshots._validate_partial(single_task, audited, audited["verified_mentions"], lines)

    # Two-piece staging with complete PASS cross-piece votes succeeds.
    ledger = json.dumps(
        {
            "_restriction_ledger": {
                "c1": ["cross_piece_audit", "success", "verifier_1"],
                "c2": ["cross_piece_audit", "success", "verifier_2"],
            }
        }
    )
    two_piece = SimpleNamespace(
        batch_plan_sha256="a" * 64,
        generate_model="p",
        verify_model="verifier_1,verifier_2",
        batches=[
            SimpleNamespace(anchor_json=anchor, verified_json=ledger),
            SimpleNamespace(anchor_json=anchor, verified_json="{}"),
        ],
    )
    # Missing cross-piece votes in a two-piece receipt MUST fail closed.
    with pytest.raises(AppError):
        snapshots._validate_partial(two_piece, audited, audited["verified_mentions"], lines)

    for role in ("verifier_1", "verifier_2"):
        audited["semantic_audit"]["verifier_verdicts"][role]["doc_cross_piece"] = {
            "source_id": "doc_cross_piece",
            "verdict": "PASS",
        }
    snapshots._validate_partial(two_piece, audited, audited["verified_mentions"], lines)
    snapshots._validate_partial(
        two_piece, audited, audited["verified_mentions"], lines, verify_batches=False
    )

    # Unexpected cross-piece vote on a single-piece task fails closed.
    with pytest.raises(AppError):
        snapshots._validate_partial(single_task, audited, audited["verified_mentions"], lines)

    # Non-PASS cross-piece verdict fails closed.
    audited["semantic_audit"]["verifier_verdicts"]["verifier_2"]["doc_cross_piece"]["verdict"] = (
        "FAIL_BLOCKING"
    )
    with pytest.raises(AppError):
        snapshots._validate_partial(two_piece, audited, audited["verified_mentions"], lines)

    # Unexpected wave name fails closed.
    audited["semantic_audit"]["verifier_verdicts"]["verifier_2"]["doc_cross_piece"]["verdict"] = (
        "PASS"
    )
    for role in ("verifier_1", "verifier_2"):
        audited["semantic_audit"]["verifier_verdicts"][role]["doc_cross_piece_w2"] = {
            "source_id": "doc_cross_piece_w2",
            "verdict": "PASS",
        }
    with pytest.raises(AppError):
        snapshots._validate_partial(two_piece, audited, audited["verified_mentions"], lines)
