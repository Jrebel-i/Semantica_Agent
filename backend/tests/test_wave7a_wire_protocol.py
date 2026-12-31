from types import SimpleNamespace

import pytest

from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents import semantic_repair as repair
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.semantic_spans import group_spans, subdivide_spans
from semantica_agent.modules.documents.semantic_wire import (
    KnowledgeCandidate,
    KnowledgeRepairWireV3,
    Stage1ExtractWireV3,
    Stage1RepairWireV3,
    WireCandidate,
    WireClaim,
    bind_repair_refs,
    materialize_extract_v3,
)
from semantica_agent.request_budget import ModelBudget
from semantica_agent.semantic_audit.wire import (
    EvidenceIndex,
    InventoryWireV3,
    ResolvedEvidence,
    materialize_inventory_v3,
)


def spans(text, base=None):
    row = dict(line_no=1, section_id="s", text=text)
    if base is not None:
        row.update(start_offset=base, end_offset=base + len(text))
    return group_spans(Piece([row], []), 1)


def inventory(index, pointer=None, **value):
    fact = dict(kind="FACT", polarity="REQUIRED", evidence=pointer or {"lines": 1}, **value)
    wire = InventoryWireV3(inventories=[dict(source_id="p1_s1", obligations=[fact])])
    return materialize_inventory_v3(wire, role="v", sources=index, expected_source_ids=("p1_s1",))


@pytest.mark.parametrize("number", ["10", "10.0", "10.3", "10%", "-10.3", "+10.5%"])
@pytest.mark.parametrize("suffix", [".", ". Next", ".)", ".下一句", "。", ""])
def test_exact_numeric_literals_round_trip(number, suffix):
    index = EvidenceIndex(spans(f"x >= {number}{suffix}"))
    direct = inventory(index, value_or_operator=number)
    alias, line, start, end, text = index.payload("p1_s1")["literals"][-1]
    assert (line, start, end, text) == (1, 5, 5 + len(number), number)
    assert inventory(index, value_ref=alias) == direct


@pytest.mark.parametrize(
    "token",
    [
        "100",
        "110",
        "10.3",
        "10.3.",
        "10.2.3",
        "2.10",
        "v10",
        "A10",
        "10px",
        "10.x",
        "10_",
        "-10",
        "+10",
    ],
)
def test_partial_number_is_never_grounded(token):
    index = EvidenceIndex(spans(f"x >= {token}"))
    assert "10" not in [row[-1] for row in index.payload("p1_s1")["literals"]]
    with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
        inventory(index, value_or_operator="10")


def test_numeric_alias_and_direct_literal_cannot_borrow_another_excerpt():
    text_body = "10.3. ".ljust(256) + "10."
    index = EvidenceIndex(spans(text_body, base=31), full_lines={1: " " * 31 + text_body})
    alias, line, start, end, text = index.payload("p1_s1")["literals"][-1]
    assert (line, start, end, text) == (1, 287, 289, "10")
    for value in ({"value_ref": alias}, {"value_or_operator": "10"}):
        with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
            inventory(index, {"ref": "e1"}, **value)
        assert (
            inventory(index, {"ref": "e2"}, **value).inventories[0].obligations[0].source_span
            == "10."
        )


def test_adaptive_inventory_cannot_truncate_decimal(monkeypatch):
    owned = spans("字" * 59 + "x=10.3 " + "y" * 62)
    piece = Piece(list(owned[0].lines), [])
    runner = migration.Runner(SimpleNamespace(), None, None, "v")
    monkeypatch.setattr(migration, "_packed", lambda *args, **kwargs: [owned])

    def split(model, stage, kind, group, prepare):
        left, right = subdivide_spans(group)
        assert left[0].text.endswith("10.")
        for child, value in ((left, "10"), (right, "3")):
            payload, validate = prepare(child)
            source = payload["sources"][0]
            fact = dict(kind="FACT", polarity="REQUIRED", evidence={"lines": 1})
            with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
                validate(
                    dict(
                        inventories=[
                            dict(
                                source_id=source["id"],
                                obligations=[dict(fact, value_or_operator=value)],
                            )
                        ]
                    )
                )
            assert [row[-1] for row in source.get("literals", [])] == (
                ["="] if child is left else []
            )
        return []

    monkeypatch.setattr(runner, "tree", split)
    runner.inventory(SimpleNamespace(role="v"), piece, owned)


@pytest.mark.parametrize("text,value", [("A10", "10"), ("-10", "10"), ("2025-01-01", "2025")])
def test_historical_inventory_replays_partial_numbers_only_in_legacy_mode(text, value):
    legacy = EvidenceIndex(spans(text), include_literals=False)
    result = inventory(legacy, value_or_operator=value)
    assert result.inventories[0].obligations[0].value_or_operator == value
    with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
        inventory(EvidenceIndex(spans(text)), value_or_operator=value)


def test_split_dot_is_not_sentence_punctuation_until_line_end():
    original = "字" * 59 + "x=10. " + "y" * 63
    left, _ = subdivide_spans(spans(original))
    assert left[0].text.endswith("10.")
    frozen = {1: original}
    index = EvidenceIndex(left, full_lines=frozen)
    assert index.payload(left[0].source_id)["literals"] == [["l1", 1, 60, 61, "="]]
    assert EvidenceIndex(spans(original)).payload("p1_s1")["literals"][-1][-1] == "10"


def test_historical_literal_alias_keeps_frozen_numbering():
    index = EvidenceIndex(spans("10. 20"), include_literals=False)
    result = inventory(index, value_ref="l1")
    assert result.inventories[0].obligations[0].value_or_operator == "20"


def test_excerpt_boundary_cannot_truncate_decimal():
    index = EvidenceIndex(spans(" " * 254 + "10.3."))
    with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
        inventory(index, {"ref": "e1"}, value_or_operator="10")


CLAIM = dict(term="x", type="definition", claim="x >= 10")
CANDIDATE = dict(term="x", summary="x >= 10")


@pytest.mark.parametrize("project", ["warehouse", "knowledge_only"])
@pytest.mark.parametrize("base", [None, 91])
def test_registered_excerpt_survives_extraction_and_patch_round_trip(project, base):
    owned = spans("字🌐" * 128 + "x >= 10", base)
    payload = migration._primary_payload(Piece(owned[0].lines, []), owned, project)
    source = payload["sources"][0]
    ref = source["refs"][1][0]
    row = dict(
        source_id=source["id"], claims=[dict(CLAIM, ref=ref)], candidates=[dict(CANDIDATE, ref=ref)]
    )
    result = migration._validate_extract(owned, "v", project, dict(sources=[row]))
    for record in (result.mentions[0], result.candidates[0]):
        assert (record.section_id, record.start_line, record.end_line) == ("s", 1, 1)
        assert (record.start_offset, record.end_offset) == ((base or 0) + 256, (base or 0) + 263)
        assert "ref" not in record.model_dump()
    schema = KnowledgeRepairWireV3 if project == "knowledge_only" else Stage1RepairWireV3
    patch = schema(
        patches=[
            dict(
                source_id=source["id"],
                target_ids=["t1"],
                add_mentions=row["claims"],
                add_candidates=row["candidates"],
                replace_mentions=[dict(mention_id="m1", value=row["claims"][0])],
                replace_candidates=[dict(candidate_id="c1", value=row["candidates"][0])],
            )
        ]
    ).patches[0]
    assert patch.add_mentions == [patch.replace_mentions[0].value]
    assert patch.add_candidates == [patch.replace_candidates[0].value]
    updated = dict(
        row,
        claims=patch.add_mentions,
        candidates=[c.model_dump(exclude_none=True) for c in patch.add_candidates],
    )
    assert migration._validate_extract(owned, "v", project, dict(sources=[updated])) == result


@pytest.mark.parametrize(
    "model,fields",
    [(WireClaim, CLAIM), (WireCandidate, CANDIDATE), (KnowledgeCandidate, CANDIDATE)],
)
@pytest.mark.parametrize(
    "pointer",
    [
        {},
        {"lines": 1, "ref": "e1"},
        {"lines": None, "ref": None},
        {"ref": "e1", "lines": []},
        {"ref": " "},
        {"ref": 1},
        {"ref": {"source_id": "p1_s1", "anchor": [1, 0, 10]}},
        {"ref": "e1", "offset": 0},
        {"lines": [2, 1]},
        {"lines": True},
    ],
)
def test_statement_pointer_is_exclusive_and_strict(model, fields, pointer):
    with pytest.raises(ValueError):
        model(**fields, **pointer)


@pytest.mark.parametrize("lines", [1, [1], [1, 1]])
def test_provider_required_nullable_pointer_fields(lines):
    assert WireClaim(**CLAIM, lines=lines, ref=None).lines == [1, 1]
    assert WireCandidate(**CANDIDATE, lines=None, ref="e1").ref == "e1"


def test_operation_prompts_match_available_pointers():
    payload, _ = migration._cross_payload([(1, [(spans("字" * 263)[0], {})])])
    assert payload["pieces"][0]["sources"][0]["refs"][1] == ["e2", 1, 256, 263]
    for prompts in (migration.PROMPTS, migration._KNOWLEDGE_PROMPTS):
        assert "registered refs" in prompts["extract"]
        assert "registered refs" in prompts["repair"]
        assert "registered refs" in prompts["audit"]
        assert "source_id and inclusive lines" in prompts["cross_piece_audit"]
        assert "Ignore any refs" in prompts["cross_piece_audit"]
    for prompt in migration._PATCH_PROMPTS.values():
        assert "registered refs" in prompt


@pytest.mark.parametrize("text", ["short", "x" * 257])
@pytest.mark.parametrize("field", ["claims", "candidates"])
def test_unregistered_excerpt_is_rejected(text, field):
    row = dict(source_id="p1_s1", claims=[dict(CLAIM, lines=1)])
    row[field] = [dict(CLAIM if field == "claims" else CANDIDATE, ref="e3")]
    with pytest.raises(ValueError, match="UNKNOWN_REF"):
        migration._validate_extract(spans(text), "v", "warehouse", dict(sources=[row]))


def test_same_alias_is_local_to_each_source():
    rows = [dict(line_no=n, section_id=str(n), text="x" * (256 + n)) for n in (1, 2)]
    owned = group_spans(Piece(rows, []), 1)
    answer = dict(
        sources=[
            dict(source_id=s.source_id, claims=[dict(CLAIM, ref="e2")]) for s in reversed(owned)
        ]
    )
    result = migration._validate_extract(owned, "v", "warehouse", answer)
    assert [
        (m.section_id, m.start_line, m.start_offset, m.end_offset) for m in result.mentions
    ] == [("1", 1, 256, 257), ("2", 2, 256, 258)]
    rows[0]["text"] = "short"
    with pytest.raises(ValueError, match="UNKNOWN_REF"):
        migration._validate_extract(group_spans(Piece(rows, []), 1), "v", "warehouse", answer)


def test_blank_registered_excerpt_is_not_evidence():
    row = dict(source_id="p1_s1", claims=[dict(CLAIM, ref="e1")])
    with pytest.raises(ValueError, match="INVALID_EVIDENCE"):
        migration._validate_extract(spans(" " * 256 + "x"), "v", "warehouse", dict(sources=[row]))


@pytest.mark.parametrize("ref,blocked", [("e1", True), ("e2", False)])
def test_mapping_must_be_grounded_in_the_cited_excerpt(ref, blocked):
    owned = spans("x" * 256 + " column_x")
    row = dict(
        source_id="p1_s1",
        claims=[dict(CLAIM, ref=ref)],
        candidates=[dict(CANDIDATE, lines=None, ref=ref, proposed_column="column_x")],
    )
    cleaned = migration._clean_warehouse_reply(
        dict(sources=[row]), set(), [], patch=False, spans=owned, blocked_sources=set()
    )
    result = migration._validate_extract(owned, "v", "warehouse", cleaned)
    assert result.candidates[0].proposed_column == (None if blocked else "column_x")


@pytest.mark.parametrize("supported", [True, False])
@pytest.mark.parametrize("replace", [True, False])
def test_adaptive_repair_redaction_uses_only_cited_text(supported, replace):
    owned = spans("other_col ".ljust(258) + "col_x")
    key = owned[0].source_id
    name = "col_x" if supported else "other_col"
    claim = dict(CLAIM, ref="e3", claim=name)
    candidate = dict(CANDIDATE, ref="e3", summary=name, proposed_column=name)
    patch = dict(source_id=key, target_ids=["t1"])
    if replace:
        patch.update(
            replace_mentions=[dict(mention_id="m1", value=claim)],
            replace_candidates=[dict(candidate_id="c1", value=candidate)],
        )
    else:
        patch.update(add_mentions=[claim], add_candidates=[candidate])
    tokens = [migration.redaction_tokens("0" * 16, {name})]
    blocked = set()
    cleaned = migration._clean_warehouse_reply(
        dict(patches=[patch]),
        set(),
        tokens,
        patch=True,
        spans=owned,
        blocked_sources=blocked,
        repair_refs={key: {"e3": [1, 258, 263]}},
    )["patches"][0]
    if replace:
        mention = cleaned["replace_mentions"][0]["value"]
        item = cleaned["replace_candidates"][0]["value"]
    else:
        mention = cleaned["add_mentions"][0]
        item = cleaned["add_candidates"][0]
    assert mention["claim"] == item["summary"] == (name if supported else "[redacted mapping]")
    assert item.get("proposed_column") == (name if supported else None)
    assert blocked == (set() if supported else {key})


def question_patch():
    return Stage1RepairWireV3(
        patches=[
            dict(
                source_id="p1_s1",
                target_ids=["t1"],
                add_questions=[
                    dict(
                        category="scope",
                        question="Which scope?",
                        impact="Threshold",
                        left_line=1,
                        right_ref="e3",
                    )
                ],
            )
        ]
    ).patches


@pytest.mark.parametrize("owner", ["p1_s1", "p2_s1", "p1_s2"])
def test_adaptive_question_requires_frozen_source_owner(owner):
    rows = [
        dict(line_no=1, section_id="s", text="first"),
        dict(line_no=2, section_id="s", text="字" * 258 + "col_x"),
    ]
    owned = group_spans(Piece(rows, []), 1)
    patches = question_patch()
    bind_repair_refs(patches, {owner: {"e3": [2, 258, 263]}})
    wire = Stage1ExtractWireV3(
        sources=[dict(source_id="p1_s1", claims=[dict(CLAIM, lines=1)])],
        questions=patches[0].add_questions,
    )
    index = EvidenceIndex(owned)
    if owner != "p1_s1":
        with pytest.raises(ValueError, match="FOREIGN_QUESTION_OWNER"):
            materialize_extract_v3(wire, version_id="v", spans=owned, evidence=index)
        return
    result = materialize_extract_v3(wire, version_id="v", spans=owned, evidence=index)
    assert result.business_questions[0].right_quote == "col_x"
    forged = group_spans(Piece([rows[0], dict(rows[1], text="字" * 258 + "other")], []), 1)
    with pytest.raises(ValueError, match="FOREIGN_QUESTION_OWNER"):
        materialize_extract_v3(
            wire,
            version_id="v",
            spans=owned,
            evidence=index,
            question_evidence=EvidenceIndex(forged),
        )


@pytest.mark.parametrize("anchor", [[2, 258, 264], [1, 258, 263], [2, 263, 258]])
def test_forged_question_coordinates_are_rejected(anchor):
    patches = question_patch()
    bind_repair_refs(patches, {"p1_s1": {"e3": anchor}})
    owned = spans("short")
    wire = Stage1ExtractWireV3(
        sources=[dict(source_id="p1_s1", claims=[dict(CLAIM, lines=1)])],
        questions=patches[0].add_questions,
    )
    with pytest.raises(ValueError, match="FOREIGN_QUESTION_OWNER"):
        materialize_extract_v3(wire, version_id="v", spans=owned, evidence=EvidenceIndex(owned))


def test_ambiguous_adaptive_question_ref_has_no_owner():
    with pytest.raises(ValueError, match="FOREIGN_QUESTION_OWNER"):
        bind_repair_refs(
            question_patch(), {key: {"e3": [2, 258, 263]} for key in ("p1_s1", "p1_s2")}
        )


@pytest.mark.parametrize("start,end", [(256, 263), (258, 263)])
def test_repair_applies_registered_and_split_excerpts(start, end, monkeypatch):
    owned = spans("字" * 256 + "x >= 10")
    source = owned[0]
    key = source.source_id
    original = migration._validate_extract(
        owned, "v", "warehouse", dict(sources=[dict(source_id=key, claims=[dict(CLAIM, lines=1)])])
    )
    excerpt = ResolvedEvidence(key, "s", 1, 1, start, end, source.text[start:end])
    target = repair.RepairTarget(
        "target", key, ("MISSING_OBLIGATION",), (), (), (), (), (excerpt,), (), "base"
    )
    component = repair.RepairComponent("component", (target,), frozenset(), ())
    plan = repair.RepairPlan(
        1,
        1,
        repair.digest(original.model_dump()),
        frozenset(),
        frozenset([key]),
        (target,),
        "dependencies",
        "inventory",
        "vote",
    )
    model = SimpleNamespace(
        role="primary",
        model="test",
        wire_limit=1000000,
        disable_thinking=True,
        window=ModelBudget(window=64000, output=8000, margin=500, audit_output=4000),
    )
    policy = SimpleNamespace(primary=model, verifiers=[], base_url="test", policy_digest="test")
    runner = migration.Runner(SimpleNamespace(limits={}), None, policy, "v", number=1)
    runner.evidence = EvidenceIndex(owned)

    def answer(model, stage, request, validate, *args, **kwargs):
        payload = request[0]["payload"]
        target = payload["targets"][0]
        pointer = target["evidence"][0]
        patch = dict(
            source_id=key,
            target_ids=[target["id"]],
            add_mentions=[dict(CLAIM, **pointer)],
            add_candidates=[dict(CANDIDATE, **pointer)],
        )
        return validate(dict(patches=[patch]))

    monkeypatch.setattr(runner, "invoke", answer)
    batches, blocked = runner.execute_repair_plan(plan, [component], original, owned, "warehouse")
    assert not blocked
    merged = repair.apply_valid_patches(
        original=original, patches=batches, plan=plan, spans=owned, version_id="v", strict=True
    ).extraction
    assert len(merged.mentions) == 2
    for item in (merged.mentions[-1], merged.candidates[0]):
        assert (item.start_offset, item.end_offset) == (start, end)


def test_sliced_span_without_full_lines_rejects_boundary_decimal():
    from semantica_agent.semantic_audit.wire import EvidencePointer

    line = "字" * 59 + "x=10.3 " + "y" * 62
    child = spans(line[:64], base=0)[0]
    assert child.text.endswith("10.")
    index = EvidenceIndex([child])
    ev = index.resolve(child.source_id, EvidencePointer(lines=[1, 1]))
    assert not index.grounds_literal("10", ev)
    assert all(val != "10" for *_, val in index._literals(child.source_id).values())


def test_runner_redact_preserves_grounded_identifier_in_adaptive_repair_ref():
    owned = spans("字" * 258 + "col_x")
    key = owned[0].source_id
    model = SimpleNamespace(
        role="primary",
        model="test",
        wire_limit=1000000,
        disable_thinking=True,
        window=ModelBudget(window=64000, output=8000, margin=500, audit_output=4000),
    )
    policy = SimpleNamespace(primary=model, verifiers=[], base_url="test", policy_digest="test")
    runner = migration.Runner(SimpleNamespace(limits={}), None, policy, "v", number=1)
    runner.warehouse_spans[key] = owned[0]
    runner.rejected_tokens = [migration.redaction_tokens("0" * 16, {"col_x"})]
    runner.repair_payload({"sources": [{"id": key, "refs": [["e3", 1, 258, 263]]}]})
    cleaned = runner.redact(
        {
            "patches": [
                {
                    "source_id": key,
                    "add_mentions": [dict(CLAIM, ref="e3", summary_claim="col_x")],
                    "add_candidates": [dict(CANDIDATE, ref="e3", proposed_column="col_x")],
                }
            ]
        }
    )
    assert cleaned["patches"][0]["add_mentions"][0]["summary_claim"] == "col_x"
    assert cleaned["patches"][0]["add_candidates"][0]["proposed_column"] == "col_x"
