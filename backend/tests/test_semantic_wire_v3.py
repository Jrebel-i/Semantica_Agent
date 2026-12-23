from collections import Counter

import pytest
from test_stage1_semantic_v2 import env as env
from test_stage1_semantic_v2 import run

from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.semantic_extraction import Stage1ExtractResponse
from semantica_agent.modules.documents.semantic_spans import group_spans
from semantica_agent.modules.documents.semantic_wire import (
    KnowledgeExtractWireV3,
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.modules.documents.statements import derive_statement_route
from semantica_agent.semantic_audit.wire import (
    AuditWireV3,
    CrossAuditWireV3,
    EvidenceIndex,
    EvidencePointer,
    IndexedPointer,
    InventoryWireV3,
    materialize_audit_v3,
    materialize_cross_audit_v3,
    materialize_inventory_v3,
)


def spans(*texts, offset=None):
    rows = [dict(line_no=i, section_id="s", text=t) for i, t in enumerate(texts, 1)]
    if offset is not None:
        rows[0].update(start_offset=offset, end_offset=offset + len(texts[0]))
    return group_spans(Piece(rows, []), 1)


def claim(**values):
    return dict(dict(term="t", type="definition", claim="one", lines=[1, 1]), **values)


def extract(owned=None, claims=None, questions=None, **kwargs):
    owned = owned or spans("one", "two")
    wire = Stage1ExtractWireV3(
        sources=[dict(source_id="p1_s1", claims=claims or [claim()], **kwargs)],
        questions=questions or [],
    )
    return materialize_extract_v3(wire, version_id="v", spans=owned, evidence=EvidenceIndex(owned))


def test_extract_materializes_existing_stage1_response():
    result = extract()
    assert isinstance(result, Stage1ExtractResponse)
    result.validate_sources(spans("one", "two"))
    assert result.mentions[0].section_id == "s" and result.mentions[0].matched_entity_ref is None


def test_model_cannot_supply_derived_fields():
    for name in (
        "mention_id",
        "candidate_id",
        "section_id",
        "start_offset",
        "end_offset",
        "mention_role",
        "triage_category",
        "source_coverage",
        "matched_entity_ref",
    ):
        with pytest.raises(ValueError):
            extract(claims=[claim(**{name: "fake"})])
    with pytest.raises(ValueError):
        extract(source_coverage=[])


def test_all_statement_routes():
    roles = dict(
        definition="primary_def",
        filter="primary_def",
        enum="enum_dict",
        formula="formula",
        boundary="boundary_patch",
        exception="boundary_patch",
        process="context",
        scenario="context",
        reference="context",
        skip="note",
    )
    for kind, role in roles.items():
        m = extract(claims=[claim(type=kind)]).mentions[0]
        assert (m.mention_role, m.triage_category) == (
            role,
            {"context": "SCENARIO_CONTEXT", "note": "SKIP_DISTILL"}.get(role, "DEFINITIONAL"),
        )


def test_temporal_change_requires_scope_and_start():
    for kind, scope, start in [
        ("definition", "", "today"),
        ("definition", "all", None),
        ("process", "all", "today"),
        ("skip", "all", "today"),
    ]:
        with pytest.raises(ValueError):
            derive_statement_route(
                kind, temporal_change=True, applicable_scope=scope, effective_from=start
            )
    assert (
        extract(claims=[claim(scope="all", effective_from="today", temporal_change=True)])
        .mentions[0]
        .triage_category
        == "DISCUSSION_OR_TEMPORAL"
    )


def test_source_coverage_is_bijective():
    r = extract(claims=[claim(), claim()], unresolved_reason="unknown")
    assert Counter(r.source_coverage[0].mention_ids) == Counter(m.mention_id for m in r.mentions)
    assert (
        len(set(r.source_coverage[0].mention_ids)) == 2
        and r.unresolved_items[0].reason == "unknown"
    )


def test_duplicate_missing_foreign_source_rejected():
    owned = spans("a", "b")
    for keys in [["p1_s1", "p1_s1"], [], ["other"]]:
        with pytest.raises(ValueError):
            wire = Stage1ExtractWireV3(
                sources=[dict(source_id=k, skip_reason="empty") for k in keys]
            )
            materialize_extract_v3(wire, version_id="v", spans=owned, evidence=EvidenceIndex(owned))


def test_pointer_resolves_identical_text_on_correct_line():
    index = EvidenceIndex(spans("a", " ", "a"))
    assert index.resolve("p1_s1", EvidencePointer(lines=[3, 3])).start_line == 3
    assert index.resolve("p1_s1", EvidencePointer(lines=[1, 3])).text == "a\n \na"
    with pytest.raises(ValueError):
        index.resolve("p1_s1", EvidencePointer(lines=[2, 2]))


def test_fragment_pointer_preserves_unicode_offsets():
    text = "字🌐" * 150
    index = EvidenceIndex(spans(text, offset=91))
    item = index.resolve("p1_s1", EvidencePointer(lines=[1, 1]))
    assert (item.start_offset, item.end_offset, item.text) == (91, 391, text)
    assert index.payload("p1_s1")["refs"] == [["e1", 1, 91, 347], ["e2", 1, 347, 391]]
    fragment = index.resolve("p1_s1", IndexedPointer(ref="e2"))
    assert fragment.text == text[256:] and index.contains("p1_s1", fragment)
    with pytest.raises(ValueError):
        index.resolve("p1_s1", IndexedPointer(ref="e3"))


def test_pointer_cannot_use_context():
    index = EvidenceIndex(spans("owned"))
    with pytest.raises(ValueError):
        index.resolve("p1_s1", EvidencePointer(lines=[1, 2]))
    wire = CrossAuditWireV3(
        verdict="FAIL_BLOCKING",
        defects=[dict(code="SCOPE_DRIFT", evidence=[dict(source_id="p2_s1", lines=[1, 1])])],
    )
    with pytest.raises(ValueError):
        materialize_cross_audit_v3(wire, sources=index)


def test_pointer_rejects_noninteger_and_reversed_ranges():
    for lines in [[1.0, 1], ["1", 2], [True, 1], [0, 1], [2, 1], [1], [1, 2, 3]]:
        with pytest.raises(ValueError):
            EvidencePointer(lines=lines)


def inventory(index, literal=None):
    wire = InventoryWireV3(
        inventories=[
            dict(
                source_id="p1_s1",
                obligations=[
                    dict(
                        kind="FACT",
                        polarity="REQUIRED",
                        evidence={"lines": [1, 1]},
                        value_or_operator=literal,
                    )
                ],
            )
        ]
    )
    return materialize_inventory_v3(
        wire, role="v", sources=index, expected_source_ids=("p1_s1",)
    ).inventories[0]


def test_inventory_grounding_uses_original_text():
    index = EvidenceIndex(spans("  exact 10 "))
    o = inventory(index, "10").obligations[0]
    assert (
        o.source_span == "  exact 10 "
        and index.obligation_evidence["v", "p1_s1", o.id].text == o.source_span
    )
    with pytest.raises(ValueError):
        inventory(index, "1")
    with pytest.raises(ValueError):
        inventory(EvidenceIndex(spans("a" * 4097)))


def audit(dispositions, **values):
    index = EvidenceIndex(spans("owned"))
    wire = AuditWireV3(
        verdicts=[
            dict(dict(source_id="p1_s1", verdict="PASS", dispositions=dispositions), **values)
        ]
    )
    return materialize_audit_v3(
        wire,
        role="v",
        sources=index,
        inventories={"p1_s1": inventory(index)},
        claim_aliases={"p1_s1": {"m1": "canonical"}},
    ).verdicts[0]


def test_audit_aliases_are_source_local():
    for oid, mid in [("o2", "m1"), ("o1", "m2"), ("o1", "canonical")]:
        with pytest.raises(ValueError):
            audit([dict(obligation_id=oid, claim_ids=[mid], disposition="COVERED")])
    vote = audit([dict(obligation_id="o1", claim_ids=["m1"], disposition="COVERED")])
    assert vote.dispositions[0].claim_ids == ["canonical"]


def test_pass_requires_every_obligation():
    missing = dict(obligation_id="o1", disposition="MISSING")
    covered = dict(obligation_id="o1", disposition="COVERED", claim_ids=["m1"])
    for rows in [
        [],
        [missing],
        [covered, covered],
        [dict(covered, claim_ids=[])],
        [dict(covered, claim_ids=["m1", "m1"])],
    ]:
        with pytest.raises(ValueError):
            audit(rows)
    defect = dict(code="MISSING_OBLIGATION", obligation_id="o1")
    with pytest.raises(ValueError):
        audit([covered], defects=[defect])
    assert audit([missing], verdict="FAIL_BLOCKING", defects=[defect]).defects[0].quote == "owned"


def test_question_requires_two_complete_owned_lines():
    q = dict(
        category="definition", question="Which?", impact="Different", left_line=1, right_line=2
    )
    assert extract(questions=[q]).business_questions[0].right_quote == "two"
    with pytest.raises(ValueError):
        extract(questions=[dict(q, right_line=1)])
    with pytest.raises(ValueError):
        extract(spans("a", offset=1), questions=[q])
    with pytest.raises(ValueError):
        extract(spans("same", "same"), questions=[q])


def test_candidate_mapping_is_local_to_pointer():
    result = extract(
        candidates=[dict(term="t", summary="one", lines=[1, 1], proposed_column="two")]
    )
    candidates, blocked, _ = result.sanitize(spans("one", "two"), "warehouse")
    assert blocked and "proposed_column" not in candidates[0]


def test_knowledge_only_blocks_physical_proposals():
    candidate = dict(term="t", summary="one", lines=[1, 1], proposed_column="one")
    with pytest.raises(ValueError):
        KnowledgeExtractWireV3(
            sources=[dict(source_id="p1_s1", claims=[claim()], candidates=[candidate])]
        )
    assert extract(candidates=[candidate]).sanitize(spans("one", "two"), "knowledge_only")[1]


def test_claim_ids_stable_under_unrelated_repair():
    assert (
        extract().mentions[0].mention_id
        == extract(claims=[claim(claim="changed"), claim()]).mentions[1].mention_id
    )


def test_raw_knowledge_wire_rejects_forged_metadata_and_strips_any_physical_key():
    from semantica_agent.modules.documents.semantic_migration import _knowledge_receipt

    raw = dict(
        sources=[
            dict(
                source_id="p1_s1",
                claims=[claim()],
                candidates=[
                    dict(
                        lines=[1, 1],
                        term="t",
                        summary="one",
                        proposed_column=None,
                        proposed_predicate=123,
                        proposed_table_ref="",
                    )
                ],
            )
        ]
    )
    with pytest.raises(ValueError):
        _knowledge_receipt(dict(raw, _blocked_mappings=[]), set())
    cleaned = _knowledge_receipt(raw, set())
    assert "proposed_column" in raw["sources"][0]["candidates"][0]
    assert cleaned.pop("_blocked_mappings") == [["p1_s1", 0, ["column", "predicate", "table_ref"]]]
    KnowledgeExtractWireV3.model_validate(cleaned)


def test_snapshot_contains_complete_semantic_mentions(env):
    import json

    from sqlalchemy.orm import Session

    from semantica_agent.modules.documents.snapshots import candidate_bytes

    env[2].changes = dict(conditions=["when"], exceptions=["except"])
    task, audit = run(env, "when except")
    with Session(env[0].app.state.engine) as db:
        snapshot = json.loads(candidate_bytes(db, task["project_id"], task["task_id"]))
    assert snapshot["semantic_mentions"] == audit["semantic_audit"]["mentions_full"]
    m = snapshot["semantic_mentions"][0]
    assert m["conditions"] == ["when"] and m["exceptions"] == ["except"]


def test_linked_literals_and_dates_use_exact_evidence():
    from semantica_agent.modules.documents.semantic_extraction import trace_defects
    from semantica_agent.semantic_audit.contracts import SourceAuditVerdict

    def defects(owned, mentions, obligations):
        index = EvidenceIndex(owned)
        response = extract(owned, claims=mentions)
        wire = InventoryWireV3(
            inventories=[
                dict(
                    source_id="p1_s1",
                    obligations=[
                        dict(
                            kind=kind,
                            polarity="REQUIRED",
                            evidence={"lines": [line, line]},
                            value_or_operator=value,
                        )
                        for kind, line, value in obligations
                    ],
                )
            ]
        )
        row = materialize_inventory_v3(
            wire, role="v", sources=index, expected_source_ids=("p1_s1",)
        ).inventories[0]
        vote = SourceAuditVerdict(
            source_id="p1_s1",
            verdict="PASS",
            dispositions=[
                dict(obligation_id=o.id, disposition="COVERED", claim_ids=[m.mention_id])
                for o, m in zip(row.obligations, response.mentions, strict=True)
            ],
        )
        anchors = {o.id: index.obligation_evidence["v", "p1_s1", o.id] for o in row.obligations}
        return {
            d.code
            for d in trace_defects(
                row, vote, {m.mention_id: m for m in response.mentions}, evidence_by_id=anchors
            )
        }

    shared = spans("a 10 b 20")
    claims = [claim(claim="a 10"), claim(claim="b 20")]
    assert not defects(shared, claims, [("FACT", 1, "10"), ("FACT", 1, "20")])
    assert not defects(shared, claims, [("FACT", 1, None), ("FACT", 1, None)])
    assert "MISSING_OBLIGATION" in defects(
        spans("a 10 b 20", "a 10 b 20"),
        [claims[0], claim(claim="b 20", lines=[2, 2])],
        [("FACT", 1, None), ("FACT", 2, None)],
    )
    for source, changed, kind, literal in [
        ("SUM(x) / COUNT(y)", "AVG(x) / COUNT(y)", "FORMULA", None),
        ("ROUND(SUM(x), 2)", "ROUND(AVG(x), 2)", "FORMULA", None),
        ("ROUND(SUM(x), 2)", "ROUND(AVG(x), 2)", "FORMULA", "2"),
        ("x / y", "x / z", "FORMULA", "/"),
        ("x / y", "y / x", "FORMULA", None),
        ("a >= 100", "a >= 200", "FILTER", ">="),
        ("5%", "5", "UNIT", "5"),
        (">= 5%", "> 5%", "BOUNDARY", "5"),
        ("2025-01-01 to 2025-05-01", "2025-05-01 to 2025-01-01", "PERIOD", None),
        ("2025-01-01 to 2025-05-01", "2025-05-01 to 2025-01-01", "PERIOD", "2025-01-01"),
    ]:
        assert defects(spans(source), [claim(claim=changed)], [(kind, 1, literal)]), source
    assert not defects(
        spans("ROUND(SUM(x), 2)"), [claim(claim="ROUND(SUM( x ), 2)")], [("FORMULA", 1, None)]
    )
    assert not defects(spans("a >= 100"), [claim(claim="a ≥ 100")], [("FILTER", 1, ">=")])
    assert not defects(
        spans("F(x) and G(y)"),
        [claim(claim="F(x)"), claim(claim="G(y)")],
        [("FORMULA", 1, None), ("FORMULA", 1, None)],
    )
    assert not defects(
        spans("F(x) and G(y)"),
        [claim(claim="F(x)"), claim(claim="G(y)")],
        [("FORMULA", 1, "F(x)"), ("FORMULA", 1, "G(y)")],
    )
    assert not defects(
        spans("SUM(x) and COUNT(y)"),
        [claim(claim="SUM(x)"), claim(claim="COUNT(y)")],
        [("FORMULA", 1, "SUM(x)"), ("FORMULA", 1, "COUNT(y)")],
    )
    assert not defects(spans("甲 / 乙"), [claim(claim="x / y")], [("FORMULA", 1, None)])
    assert defects(spans("a >= 10"), [claim(claim="a > 10")], [("BOUNDARY", 1, "10")])
    assert "TEMPORAL_DRIFT" in defects(
        spans("2025-01-01 to 2025-05-01"),
        [claim(effective_from="2025-05-01", effective_to="2025-01-01")],
        [("PERIOD", 1, None)],
    )
