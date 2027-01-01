import pytest

from semantica_agent.modules.documents import semantic_repair as repair
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.semantic_migration import VerdictPartitions, _decide
from semantica_agent.modules.documents.semantic_spans import group_spans
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.wire import AuditWireV3, EvidenceIndex, materialize_audit_v3


def claim(text, *terms, line=1):
    return dict(term="x", type="definition", lines=[line, line], claim=text, unresolved=list(terms))


def extraction(level, *, sibling=False):
    lines = ["when x then y", "when x then z"]
    spans = group_spans(
        Piece([dict(line_no=i, text=t, section_id="s") for i, t in enumerate(lines, 1)], []), 1
    )
    key = spans[0].source_id
    claims = [claim("when x", "y") if level == "mention" else claim("when x")]
    if sibling and level == "mention":
        claims.append(claim("when x", "z", line=2))
    if level == "empty":
        claims = []
    wire = Stage1ExtractWireV3(
        sources=[
            dict(
                source_id=key,
                claims=claims,
                unresolved_reason="y" if level in ("source", "empty") else None,
            )
        ],
        questions=[
            dict(category="condition", question="x?", impact="z", left_line=1, right_line=2)
        ],
    )
    index = EvidenceIndex(spans)
    result = materialize_extract_v3(wire, version_id="v", spans=spans, evidence=index)
    if sibling and level == "source":
        result.unresolved_items.append(
            result.unresolved_items[0].model_copy(update={"reason": "z"})
        )
    return spans, index, result


def audit(spans, index, result, verdict="PASS"):
    key = spans[0].source_id
    inventories, votes = {}, {}
    for role in ("first", "second"):
        inventories[role] = {
            key: SourceObligationInventory(
                source_id=key,
                obligations=[
                    dict(
                        id="o",
                        kind="FACT",
                        polarity="REQUIRED",
                        source_span=spans[0].text.splitlines()[0],
                    )
                ],
            )
        }
        index.obligation_evidence[role, key, "o"] = index.full_line(1)
        votes[role] = {}
        if role == "second" and verdict in ("missing", "missing_inventory"):
            if verdict == "missing_inventory":
                inventories[role].clear()
            continue
        vote = "PASS" if role == "first" else verdict
        if not result.mentions:
            vote = "FAIL_REPAIRABLE"
        votes[role][key] = SourceAuditVerdict(
            source_id=key,
            verdict=vote,
            dispositions=[
                dict(
                    obligation_id="o",
                    disposition="COVERED" if result.mentions else "MISSING",
                    claim_ids=[result.mentions[0].mention_id] if result.mentions else [],
                )
            ],
            defects=[dict(code="UNRESOLVED_REFERENCE", severity="SUBSTANTIVE", detail="y or z")]
            if vote == "FAIL_BLOCKING"
            else [],
        )
    return _decide(spans, result, inventories, votes, evidence=index), inventories, votes


def plan_for(spans, index, original, verdict="PASS", *, defect_line=None):
    decision, inventories, votes = audit(spans, index, original, verdict)
    if defect_line is not None:
        key = spans[0].source_id
        wire = AuditWireV3(
            verdicts=[
                dict(
                    source_id=key,
                    verdict="FAIL_REPAIRABLE",
                    dispositions=[
                        dict(obligation_id="o1", disposition="COVERED", claim_ids=["m1"])
                    ],
                    defects=[
                        dict(code="UNRESOLVED_REFERENCE", evidence=dict(lines=[defect_line] * 2))
                    ],
                )
            ]
        )
        response = materialize_audit_v3(
            wire,
            role="second",
            sources=index,
            inventories=inventories["second"],
            claim_aliases={key: {"m1": original.mentions[0].mention_id}},
        )
        votes["second"][key] = VerdictPartitions(
            key, tuple(response.verdicts), tuple(index.bindings)
        )
        decision = _decide(spans, original, inventories, votes, evidence=index)
    return repair.build_repair_plan(
        piece_number=1,
        spans=spans,
        extraction=original,
        inventories=inventories,
        votes=votes,
        decision=decision,
        writable_source_ids=[spans[0].source_id],
        evidence=index,
    )


def merge(
    spans, index, original, value, resolution="EXTRACTED", *, remove_and_add=False, strict=False
):
    plan = plan_for(spans, index, original)
    payload, decode = repair.repair_request(
        repair.repair_components(plan, original, index), original, index
    )
    patches = []
    for target in payload["targets"]:
        assert not target["writable_questions"]
        patch = dict(source_id=target["source_id"], target_ids=[target["id"]], resolution="KEEP")
        if not patches:
            if resolution is None:
                del patch["resolution"]
            else:
                patch["resolution"] = resolution
            if resolution == "UNRESOLVED":
                patch["reason"] = "y"
            if remove_and_add:
                patch.update(remove_mentions=["m1"], add_mentions=[value])
            elif value is not None:
                patch["replace_mentions"] = [dict(mention_id="m1", value=value)]
        patches.append(patch)
    return repair.apply_valid_patches(
        original=original,
        patches=[decode(dict(patches=patches), True)],
        strict=strict,
        plan=plan,
        spans=spans,
        version_id="v",
    )


@pytest.mark.parametrize("level", ["source", "mention"])
def test_targeted_correction_passes_both_audits_and_preserves_question(level):
    spans, index, original = extraction(level)
    merged = merge(spans, index, original, claim("when x then y"))
    assert not merged.unresolved_target_ids
    assert merged.audit_dependency_closure == {spans[0].source_id}
    assert merged.extraction.business_questions == original.business_questions
    assert not merged.extraction.unresolved_items
    assert not merged.extraction.mentions[0].unresolved_terms
    decision, _, _ = audit(spans, index, merged.extraction)
    assert decision.accepted_source_ids == {spans[0].source_id}


@pytest.mark.parametrize("level", ["source", "mention"])
@pytest.mark.parametrize(
    "resolution,value",
    [
        ("KEEP", claim("when x then y")),
        ("EXTRACTED", dict(claim("when x"), domain=" ")),
        ("EXTRACTED", claim("when  x")),
        ("EXTRACTED", claim("when x ")),
        ("UNRESOLVED", claim("when x then y")),
        ("EXTRACTED", None),
        ("EXTRACTED", claim("when x")),
        ("EXTRACTED", claim("when x", "y")),
        ("EXTRACTED", claim("when x then y", "z")),
        ("EXTRACTED", claim("when x then y", line=3)),
        ("EXTRACTED", claim("when x then y", "y")),
    ],
)
def test_ineffective_or_retained_marker_cannot_get_repair_credit(level, resolution, value):
    spans, index, original = extraction(level)
    merged = merge(spans, index, original, value, resolution)
    assert merged.unresolved_target_ids
    assert merged.extraction == original
    assert not audit(spans, index, merged.extraction)[0].accepted_source_ids


def test_source_marker_rejects_omitted_resolution_default():
    spans, index, original = extraction("source")
    merged = merge(spans, index, original, claim("when x then y"), resolution=None)
    assert merged.unresolved_target_ids
    assert merged.extraction == original
    assert not audit(spans, index, merged.extraction)[0].accepted_source_ids


@pytest.mark.parametrize("level", ["source", "mention"])
@pytest.mark.parametrize("changed", [False, True])
def test_remove_and_add_requires_new_claim_content(level, changed):
    spans, index, original = extraction(level)
    value = claim("when x then y" if changed else "when x")
    merged = merge(spans, index, original, value, remove_and_add=True)
    assert bool(merged.unresolved_target_ids) is not changed
    assert bool(audit(spans, index, merged.extraction)[0].accepted_source_ids) is changed


@pytest.mark.parametrize("level", ["source", "mention"])
def test_unresolved_sibling_keeps_source_rejected(level):
    spans, index, original = extraction(level, sibling=True)
    merged = merge(spans, index, original, claim("when x then y"))
    assert merged.unresolved_target_ids
    assert not audit(spans, index, merged.extraction)[0].accepted_source_ids
    if level == "mention":
        assert not merged.extraction.mentions[0].unresolved_terms
        assert merged.extraction.mentions[1].unresolved_terms == ["z"]
    else:
        assert any(item.reason == "z" for item in merged.extraction.unresolved_items)


def apply_patch(spans, index, original, plan, **fields):
    payload, decode = repair.repair_request(
        repair.repair_components(plan, original, index), original, index
    )
    patch = dict(
        source_id=spans[0].source_id,
        target_ids=[t["id"] for t in payload["targets"]],
        **fields,
    )
    return repair.apply_valid_patches(
        original=original,
        patches=[decode(dict(patches=[patch]), True)],
        plan=plan,
        spans=spans,
        version_id="v",
    )


def test_single_edit_cannot_clear_two_source_markers():
    spans, index, original = extraction("source", sibling=True)
    plan = plan_for(spans, index, original)
    assert len(plan.targets) == 2
    merged = apply_patch(
        spans,
        index,
        original,
        plan,
        resolution="EXTRACTED",
        replace_mentions=[dict(mention_id="m1", value=claim("when x then y"))],
    )
    assert merged.unresolved_target_ids
    assert any(item.reason == "z" for item in merged.extraction.unresolved_items)
    assert not audit(spans, index, merged.extraction)[0].accepted_source_ids


@pytest.mark.parametrize("extra,accepted", [("when  x then y", False), ("when x then z", True)])
def test_joint_source_markers_require_distinct_claim_content(extra, accepted):
    spans, index, original = extraction("source", sibling=True)
    merged = apply_patch(
        spans,
        index,
        original,
        plan_for(spans, index, original),
        resolution="EXTRACTED",
        replace_mentions=[dict(mention_id="m1", value=claim("when x then y"))],
        add_mentions=[claim(extra, line=2)],
    )
    assert bool(merged.unresolved_target_ids) is not accepted
    assert bool(merged.extraction.unresolved_items) is not accepted


def test_whitespace_in_nested_claim_fields_is_not_a_correction():
    spans, index, original = extraction("mention")
    original.mentions[0].conditions = ["when x"]
    value = dict(claim("when x"), conditions=[" when  x "])
    merged = merge(spans, index, original, value)
    assert merged.unresolved_target_ids
    assert merged.extraction == original


@pytest.mark.parametrize("resolution", [{}, {"resolution": "KEEP"}, {"resolution": "EXTRACTED"}])
def test_verifier_defect_cannot_be_repaired_by_question_deletion(resolution):
    spans, index, original = extraction("verifier")
    plan = plan_for(spans, index, original, defect_line=2)
    (target,) = plan.targets
    assert (
        target.affected_question_ids
        and not target.affected_mention_ids
        and not target.unresolved_ids
    )
    merged = apply_patch(spans, index, original, plan, remove_questions=["q1"], **resolution)
    assert merged.unresolved_target_ids == {target.target_id}
    assert merged.extraction == original


@pytest.mark.parametrize(
    "fields,accepted",
    [({}, True), ({"resolution": "KEEP"}, False), ({"resolution": "EXTRACTED"}, True)],
)
def test_verifier_new_claim_on_disputed_line_rejects_explicit_keep(fields, accepted):
    spans, index, original = extraction("verifier")
    plan = plan_for(spans, index, original, defect_line=2)
    merged = apply_patch(
        spans,
        index,
        original,
        plan,
        add_mentions=[claim("when x then z", line=2)],
        **fields,
    )
    assert bool(merged.unresolved_target_ids) is not accepted
    assert merged.extraction.business_questions == original.business_questions


@pytest.mark.parametrize("text,accepted", [("when x ", False), ("when x then y", True)])
def test_verifier_replacement_requires_meaningful_correction(text, accepted):
    spans, index, original = extraction("verifier")
    plan = plan_for(spans, index, original, defect_line=1)
    merged = apply_patch(
        spans,
        index,
        original,
        plan,
        resolution="EXTRACTED",
        replace_mentions=[dict(mention_id="m1", value=claim(text))],
    )
    assert bool(merged.unresolved_target_ids) is not accepted


def test_validation_clears_only_the_addressed_source_item_before_component_rollback():
    spans, index, original = extraction("source", sibling=True)
    first, second = original.unresolved_index()
    merged = merge(spans, index, original, claim("when x then y"), strict=True)
    assert list(merged.extraction.unresolved_index()) == [second]
    assert list(original.unresolved_index()) == [first, second]
    assert merged.extraction.source_coverage[0].disposition == "UNRESOLVED"
    assert len(merged.unresolved_target_ids) == 1
    assert not audit(spans, index, merged.extraction)[0].accepted_source_ids


def test_jointly_targeted_new_claim_clears_source_item_and_missing_obligation():
    spans, index, original = extraction("empty")
    plan = plan_for(spans, index, original)
    assert {code for t in plan.targets for code in t.defect_codes} == {
        "UNRESOLVED_REFERENCE",
        "MISSING_OBLIGATION",
    }
    merged = apply_patch(
        spans, index, original, plan, resolution="EXTRACTED", add_mentions=[claim("when x then y")]
    )
    assert not merged.unresolved_target_ids
    assert not merged.extraction.unresolved_items
    assert audit(spans, index, merged.extraction)[0].accepted_source_ids == {spans[0].source_id}


@pytest.mark.parametrize("verdict", ["FAIL_BLOCKING", "INCOMPLETE", "missing", "missing_inventory"])
def test_conflicting_or_unverified_source_cannot_be_promoted(verdict):
    spans, index, original = extraction("source")
    assert not plan_for(spans, index, original, verdict).targets
    merged = merge(spans, index, original, claim("when x then y"))
    decision, _, _ = audit(spans, index, merged.extraction, verdict)
    assert decision.blocking_source_ids == {spans[0].source_id}
    assert not decision.accepted_source_ids


@pytest.mark.parametrize("resolution", [{}, {"resolution": "EXTRACTED"}, {"resolution": "KEEP"}])
def test_verifier_whitespace_only_question_replacement_gets_no_credit(resolution):
    spans, index, original = extraction("verifier")
    plan = plan_for(spans, index, original, defect_line=2)
    (target,) = plan.targets
    q = dict(category="condition", question="x? ", impact="z", left_line=1, right_line=2)
    merged = apply_patch(
        spans,
        index,
        original,
        plan,
        replace_questions=[dict(question_id="q1", value=q)],
        **resolution,
    )
    assert merged.unresolved_target_ids == {target.target_id}
    assert merged.extraction == original


def test_split_row_duplicate_corrections_cannot_clear_both_source_markers():
    spans, index, original = extraction("source", sibling=True)
    plan = plan_for(spans, index, original)
    payload, decode = repair.repair_request(
        repair.repair_components(plan, original, index), original, index
    )
    t1, t2 = payload["targets"]
    patches = [
        dict(
            source_id=spans[0].source_id,
            target_ids=[t1["id"]],
            resolution="EXTRACTED",
            replace_mentions=[dict(mention_id="m1", value=claim("when x then y"))],
        ),
        dict(
            source_id=spans[0].source_id,
            target_ids=[t2["id"]],
            resolution="EXTRACTED",
            add_mentions=[claim("when  x then y", line=2)],
        ),
    ]
    merged = repair.apply_valid_patches(
        original=original,
        patches=[decode(dict(patches=patches), True)],
        plan=plan,
        spans=spans,
        version_id="v",
    )
    assert merged.unresolved_target_ids
    assert any(item.reason == "z" for item in merged.extraction.unresolved_items)
    assert not audit(spans, index, merged.extraction)[0].accepted_source_ids


def test_insufficient_bundled_source_preserves_independent_second_source_repair():
    lines = [
        dict(line_no=1, text="when x then y", section_id="s1"),
        dict(line_no=2, text="when x then z", section_id="s1"),
        dict(line_no=3, text="when a then b", section_id="s2"),
    ]
    spans = group_spans(Piece(lines, []), 1)
    assert len(spans) == 2
    s1, s2 = spans[0].source_id, spans[1].source_id
    wire = Stage1ExtractWireV3(
        sources=[
            dict(source_id=s1, claims=[claim("when x")], unresolved_reason="y"),
            dict(
                source_id=s2,
                claims=[dict(claim("when a", line=3), term="term_b")],
                unresolved_reason="b",
            ),
        ],
        questions=[],
    )
    index = EvidenceIndex(spans)
    original = materialize_extract_v3(wire, version_id="v", spans=spans, evidence=index)
    original.unresolved_items.append(
        original.unresolved_items[0].model_copy(update=dict(reason="z"))
    )
    inventories, votes = {}, {}
    for role in ("first", "second"):
        inventories[role], votes[role] = {}, {}
        for sp in spans:
            key = sp.source_id
            mids = [m.mention_id for m in original.mentions if m.section_id == sp.section_id]
            inventories[role][key] = SourceObligationInventory(
                source_id=key,
                obligations=[
                    dict(
                        id="o",
                        kind="FACT",
                        polarity="REQUIRED",
                        source_span=sp.text.splitlines()[0],
                    )
                ],
            )
            index.obligation_evidence[role, key, "o"] = index.full_line(sp.start_line)
            votes[role][key] = SourceAuditVerdict(
                source_id=key,
                verdict="PASS",
                dispositions=[dict(obligation_id="o", disposition="COVERED", claim_ids=mids)],
                defects=[],
            )
    decision = _decide(spans, original, inventories, votes, evidence=index)
    plan = repair.build_repair_plan(
        piece_number=1,
        spans=spans,
        extraction=original,
        inventories=inventories,
        votes=votes,
        decision=decision,
        writable_source_ids=[s1, s2],
        evidence=index,
    )
    req_payload, decode = repair.repair_request(
        repair.repair_components(plan, original, index), original, index
    )
    s1_targets = [t["id"] for t in req_payload["targets"] if t["source_id"] == s1]
    s2_targets = [t["id"] for t in req_payload["targets"] if t["source_id"] == s2]
    s1_mention = next(
        t["writable_mentions"][0] for t in req_payload["targets"] if t["source_id"] == s1
    )
    s2_mention = next(
        t["writable_mentions"][0] for t in req_payload["targets"] if t["source_id"] == s2
    )
    patches = [
        dict(
            source_id=s1,
            target_ids=s1_targets,
            resolution="EXTRACTED",
            replace_mentions=[dict(mention_id=s1_mention, value=claim("when x then y"))],
        ),
        dict(
            source_id=s2,
            target_ids=s2_targets,
            resolution="EXTRACTED",
            replace_mentions=[
                dict(
                    mention_id=s2_mention,
                    value=dict(claim("when a then b", line=3), term="term_b"),
                )
            ],
        ),
    ]
    merged = repair.apply_valid_patches(
        original=original,
        patches=[decode(dict(patches=patches), True)],
        plan=plan,
        spans=spans,
        version_id="v",
    )
    s1_plan_ids = {t.target_id for t in plan.targets if t.source_id == s1}
    s2_plan_ids = {t.target_id for t in plan.targets if t.source_id == s2}
    assert s1_plan_ids == merged.unresolved_target_ids
    assert not (s2_plan_ids & merged.unresolved_target_ids)
    assert any(m.summary_claim == "when a then b" for m in merged.extraction.mentions)
    assert any(m.summary_claim == "when x" for m in merged.extraction.mentions)
