import json
from collections import Counter

import pytest
from test_document_snapshots import kb as kb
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
    restore_inventory_evidence,
)


def frozen_source(text, *, first=7, offset=None):
    from semantica_agent.modules.distillation.evidence_identity import evidence_fingerprint

    anchor = dict(
        project_id="p",
        doc_id="d",
        version_id="v",
        parser_version="parser",
        section_id="s",
        start_line=first,
        end_line=first + text.count("\n"),
        start_offset=offset,
        end_offset=None if offset is None else offset + len(text),
    )
    return dict(
        id=evidence_fingerprint(anchor, text),
        text=text,
        anchor=anchor,
        mentions=[dict(mention_id="persistent")],
    )


def test_substantive_unresolved_subterms_suppresses_only_grounded_formula_operands():
    from test_evidence_ledger import rule

    from semantica_agent.modules.distillation.semantic_verify import (
        materialize_stage2_extract_v3,
        substantive_unresolved_subterms,
    )
    from semantica_agent.modules.distillation.semantic_wire import Stage2ExtractWireV3

    formula = "SUM(o.o_price_gap_cny * c2u_bank_rate)"
    source = frozen_source(formula)
    other = frozen_source("SUM(other_col)", first=8)
    terms = [
        "o_price_gap_cny", "c2u_bank_rate", "o_price_gap_cny, c2u_bank_rate",
        "o.o_price_gap_cny、c2u_bank_rate", "`o`.`o_price_gap_cny`",
        "o", "o.c2u_bank_rate", "other_col",
    ]
    rows = [dict(source_id=source["id"], term=term) for term in terms]
    wire = Stage2ExtractWireV3(
        claims=[
            dict(
                source_id=src["id"], lines=[line, line],
                rule=rule(statement_type="formula", formula=src["text"]),
            )
            for src, line in [(source, 7), (other, 8)]
        ],
        unresolved_subterms=rows,
    )
    batch = materialize_stage2_extract_v3("有效订单", [source, other], wire)
    assert [r.term for r in substantive_unresolved_subterms(batch)] == terms[-3:]
    assert batch.subset([source["id"]])["unresolved_subterms"] == rows

    # Full-width SQL punctuation matches grounding normalization.
    fw_src = frozen_source("SUM（o_price_gap_cny）", first=9)
    fw_batch = materialize_stage2_extract_v3(
        "有效订单",
        [fw_src],
        Stage2ExtractWireV3(
            claims=[
                dict(
                    source_id=fw_src["id"],
                    lines=[9, 9],
                    rule=rule(statement_type="formula", formula="SUM（o_price_gap_cny）"),
                )
            ],
            unresolved_subterms=[dict(source_id=fw_src["id"], term="o_price_gap_cny")],
        ),
    )
    assert substantive_unresolved_subterms(fw_batch) == []


@pytest.mark.parametrize(
    "term, statement_type, formula",
    [
        ("o_price_gap_cny 的适用条件未定义", "formula", "SUM(o_price_gap_cny * c2u_bank_rate)"),
        ("unknown.o_price_gap_cny", "formula", "SUM(o_price_gap_cny * c2u_bank_rate)"),
        ("o_price_gap_cny, unknown_col", "formula", "SUM(o_price_gap_cny * c2u_bank_rate)"),
        ("'o_price_gap_cny'", "formula", "SUM(o_price_gap_cny * c2u_bank_rate)"),
        ("O_PRICE_GAP_CNY", "formula", "SUM(o_price_gap_cny * c2u_bank_rate)"),
        ("有效订单", "formula", "有效订单 / 总订单"),
        ("unknown_col", "formula", "SUM(o_price_gap_cny * c2u_bank_rate)"),
        ("有效订单", "formula", "SUM(o_price_gap_cny * c2u_bank_rate)"),
        ("o_price_gap_cny", "definition", None),
        ("GMV", "formula", "GMV + 运费"),
        ("VAT", "formula", "GMV - VAT"),
        ("factor", "formula", "SUM(amount * ${factor})"),
        ("rate", "formula", "SUM(a * {{rate}})"),
        ("CURRENT_DATE", "formula", "SUM(CASE WHEN dt = CURRENT_DATE THEN amount ELSE 0 END)"),
        ("Revenue", "formula", "SUM(amount); Revenue"),
        ("total", "formula", "SELECT SUM(amount) AS total FROM t ORDER BY total"),
        (
            "total",
            "formula",
            "SELECT SUM(amount) AS total FROM t UNION ALL SELECT SUM(amount) FROM u ORDER BY total",
        ),
    ],
)
def test_substantive_unresolved_subterms_preserves_business_and_non_formula_gaps(
    term, statement_type, formula
):
    from test_evidence_ledger import rule

    from semantica_agent.modules.distillation.semantic_verify import (
        materialize_stage2_extract_v3,
        substantive_unresolved_subterms,
    )
    from semantica_agent.modules.distillation.semantic_wire import Stage2ExtractWireV3

    source = frozen_source(formula or "o_price_gap_cny")
    source_id = source["id"]
    wire = Stage2ExtractWireV3(
        claims=[
            dict(
                source_id=source_id,
                lines=[7, 7],
                rule=rule(
                    statement_type=statement_type,
                    formula=formula,
                    assertion="按价格差额和汇率汇总"
                    if statement_type == "formula"
                    else "有效订单定义",
                ),
            )
        ],
        unresolved_subterms=[dict(source_id=source_id, term=term)],
    )
    batch = materialize_stage2_extract_v3("有效订单", [source], wire)
    assert [row.term for row in substantive_unresolved_subterms(batch)] == [term]
    if statement_type == "formula" and formula in ("GMV + 运费", "GMV - VAT"):
        with_phys = materialize_stage2_extract_v3(
            "有效订单",
            [source],
            Stage2ExtractWireV3(
                claims=wire.claims,
                physical_evidence=[
                    dict(claim_index=0, formula=formula, evidence=dict(lines=[7, 7]))
                ],
                unresolved_subterms=wire.unresolved_subterms,
            ),
        )
        assert [row.term for row in substantive_unresolved_subterms(with_phys)] == [term]


def test_stage2_materializes_grouped_claims_and_local_aliases():
    from test_evidence_ledger import rule

    from semantica_agent.modules.distillation.semantic_verify import (
        BatchSemanticExtractV2,
        materialize_stage2_extract_v3,
    )
    from semantica_agent.modules.distillation.semantic_wire import (
        Stage2EvidenceIndex,
        Stage2ExtractWireV3,
        candidate_payload,
    )

    sources = [frozen_source("已出票\nSUM(x)\nx > 5\n已出票"), frozen_source("待核实", first=20)]
    key, other = [s["id"] for s in sources]
    index = Stage2EvidenceIndex(sources)
    assert index.source_payload(sources[0])["mentions"] == [dict(mention_id="u1")]
    wire = Stage2ExtractWireV3(
        claims=[
            dict(
                source_id=key,
                lines=[8, 8],
                rule=rule(statement_type="formula", formula="SUM(x)", assertion="汇总"),
                mention_ids=["u1"],
            ),
            dict(source_id=key, lines=[10, 10], rule=rule()),
        ],
        physical_evidence=[
            dict(
                claim_index=0,
                formula="SUM(x)",
                evidence=dict(lines=[8, 8]),
                filters=[dict(kind="REQUIRED", expression="x > 5", evidence=dict(lines=[9, 9]))],
            )
        ],
        pending=[dict(source_id=other, reason="含义未明")],
    )
    batch = materialize_stage2_extract_v3("有效订单", sources, wire)
    assert isinstance(batch, BatchSemanticExtractV2)
    formula, definition = batch.formulas_and_grains[0], batch.core_definitions[0]
    assert formula.mention_ids == ["persistent"] and definition.quote == "已出票"
    assert batch.source_coverage[0].rule_ids == [formula.id, definition.id]
    assert batch.source_coverage[1].pending_reason == "含义未明"
    assert not batch.intra_batch_conflicts
    (physical,) = batch.physical_evidence
    assert physical.candidate_id == formula.id and physical.formula_span == "SUM(x)"
    assert physical.filters[0].source_span == "x > 5"
    inventory = materialize_inventory_v3(
        InventoryWireV3(
            inventories=[
                dict(
                    source_id=key,
                    obligations=[
                        dict(kind="FACT", polarity="REQUIRED", evidence=dict(lines=[10, 10]))
                    ],
                )
            ]
        ),
        role="v",
        sources=index,
        expected_source_ids=(key,),
    )
    replay = Stage2EvidenceIndex(sources[:1])
    restore_inventory_evidence(inventory, role="v", sources=replay, expected_source_ids=(key,))
    assert replay.obligation_evidence == index.obligation_evidence
    with pytest.raises(ValueError, match="INVALID_EVIDENCE"):
        restore_inventory_evidence(
            inventory, role="other", sources=replay, expected_source_ids=(key,)
        )
    rows, aliases, _ = candidate_payload(
        replay, sources[:1], batch.subset([key]), inventory.inventories, "v"
    )
    assert aliases[key] == {"r1": definition.id, "r2": formula.id}
    assert rows[0]["claims"][0]["lines"] == [10, 10]
    assert rows[0]["own_inventory"][0]["id"] == "o1"
    assert rows[0]["own_inventory"][0]["evidence"] == {"lines": [10, 10]}
    assert "persistent" not in str(rows)
    raw = wire.model_dump()
    raw["pending"] = []
    assert (
        materialize_stage2_extract_v3("有效订单", sources[:1], raw).formulas_and_grains[0].id
        == formula.id
    )
    for field, value in [
        ("claim_index", 3),
        ("claim_index", False),
        ("evidence", dict(lines=[20, 20])),
        ("evidence", dict(lines=[7, 7])),
    ]:
        with pytest.raises(ValueError):
            materialize_stage2_extract_v3(
                "有效订单",
                sources[:1],
                dict(raw, physical_evidence=[dict(raw["physical_evidence"][0], **{field: value})]),
            )
    for field, value in [
        ("lines", [20, 20]),
        ("source_id", other),
        ("mention_ids", ["persistent"]),
        ("quote", "已出票"),
        ("lines", [True, 8]),
    ]:
        with pytest.raises(ValueError):
            materialize_stage2_extract_v3(
                "有效订单",
                sources[:1],
                dict(raw, claims=[dict(raw["claims"][0], **{field: value})]),
            )


@pytest.mark.parametrize("field", ["rule", "formula", "filter"])
def test_wire_independently_grounds_mixed_identifiers(field):
    from semantica_agent.modules.distillation.semantic_verify import harvest_wire_physical
    from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex

    source = frozen_source("SUM(秘密表.秘密金额) secret_field 实付 - 退款")
    expression = "SUM(秘密表.秘密金额) + SUM(fake_col)"
    claim = dict(
        source_id=source["id"],
        rule=dict(formula=expression if field == "rule" else "有效订单 = 实付 - 退款"),
    )
    physical = dict(
        claim_index=0, dimensions=["secret"], grain_columns=["secret"], source_tables=["secret"]
    )
    if field == "formula":
        physical["formula"] = expression
    if field == "filter":
        physical["filters"] = [dict(kind="REQUIRED", expression=expression)]
    index = Stage2EvidenceIndex([source])
    assert harvest_wire_physical(
        dict(claims=[claim], physical_evidence=[physical]), sources=index
    ) == {"秘密表", "秘密金额"}
    assert not harvest_wire_physical(
        dict(
            physical_evidence=[
                dict(
                    physical,
                    formula="有效订单 = 实付 - 退款",
                    filters=[dict(kind="REQUIRED", expression="有效订单 = 实付 - 退款")],
                )
            ]
        ),
        sources=index,
    )
    for dim in ("伪表.秘密金额", "`秘密金额`", "`伪表`.`秘密金额`"):
        assert harvest_wire_physical(
            dict(physical_evidence=[dict(claim_index=0, dimensions=[dim])]),
            sources=index,
        ) == {"秘密金额"}


@pytest.mark.parametrize("first,blanks", [(1, 2), (1, 3), (7, 1), (9, 4)])
def test_repeated_blank_lines_inventory_replay_and_repair(first, blanks):
    from types import SimpleNamespace

    from semantica_agent.modules.distillation.semantic_wire import (
        Stage2EvidenceIndex,
        repair_payload,
    )
    from semantica_agent.semantic_audit.contracts import AuditDefect

    s = frozen_source("a" + "\n" * (blanks + 1) + "b", first=first)
    lines = [first + blanks, first + blanks + 1]
    key = s["id"]
    wire = InventoryWireV3(
        inventories=[
            dict(
                source_id=key,
                obligations=[dict(evidence=dict(lines=lines), kind="FACT", polarity="REQUIRED")],
            )
        ]
    )
    index = Stage2EvidenceIndex([s])
    inv = materialize_inventory_v3(wire, role="v", sources=index, expected_source_ids=(key,))
    replay = Stage2EvidenceIndex([s])
    restore_inventory_evidence(inv, role="v", sources=replay, expected_source_ids=(key,))
    assert replay.obligation_evidence == index.obligation_evidence
    defect = AuditDefect(code="MISSING_OBLIGATION", severity="SUBSTANTIVE", quote="\nb")
    decision = SimpleNamespace(defects_by_source={key: [defect]}, repair_hints_by_source={key: []})
    assert repair_payload(replay, [s], {}, decision)["defects"][key][0]["evidence"] == {
        "lines": lines
    }


@pytest.mark.parametrize("first,count", [(7, 1), (1, 2), (11, 3)])
def test_merge_collision_preserves_claim_pointer_and_compact_payload(first, count):
    from test_evidence_ledger import rule

    from semantica_agent.modules.distillation.semantic_verify import (
        _merge_extract_batches,
        materialize_stage2_extract_v3,
    )
    from semantica_agent.modules.distillation.semantic_wire import (
        Stage2EvidenceIndex,
        candidate_payload,
    )

    # The serialized ID contains both line numbers, so a collision shares the range.
    lines = [first, first + count - 1]
    sources = [frozen_source("\n".join([text] * count), first=first) for text in ("a", "b")]
    quotes = {s["id"]: s["text"] for s in sources}
    parts = [
        materialize_stage2_extract_v3(
            "有效订单", [s], dict(claims=[dict(source_id=s["id"], lines=lines, rule=rule())])
        )
        for s in sources
    ]
    cid = parts[0].core_definitions[0].id
    parts[1].core_definitions[0].id = cid
    parts[1].source_coverage[0].rule_ids = [cid]
    merged = _merge_extract_batches(parts)
    rows, aliases, anchors = candidate_payload(
        Stage2EvidenceIndex(sources), sources, merged.subset([s["id"] for s in sources]), [], None
    )
    assert len(set(c.id for c in merged.core_definitions)) == 2
    assert len(rows) == len(quotes) and {r["id"] for r in rows} == set(quotes)
    for row in rows:
        claim = row["claims"][0]
        assert claim["lines"] == lines
        anchor = anchors[row["id"], aliases[row["id"]]["r1"]]
        assert [anchor.start_line, anchor.end_line] == lines
        assert anchor.text == quotes[row["id"]]
        assert {"target", "statement_type", "assertion"} <= claim["rule"].keys()
        assert not {"formula", "effective_to", "conditions", "exceptions"} & claim["rule"].keys()


def test_stage2_readonly_context_is_outside_evidence_and_blind_inventory():
    from semantica_agent.modules.distillation.semantic_verify import _check_prediction
    from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex

    plain = frozen_source("|甲|乙|")
    context = dict(heading_path=[[1, "# 范围"]], table_header=[[5, "|x|2026|"], [6, "|---|---|"]])
    source = dict(plain, readonly_context=context, review_hint="hint", claims=[{}], votes=[{}])
    key = plain["id"]
    index = Stage2EvidenceIndex([source])
    owned = Stage2EvidenceIndex([plain]).payload(key)
    assert index.payload(key) == owned
    assert index.source_payload(source, blind=True) == dict(owned, readonly_context=context)
    assert index.source_payload(source)["readonly_context"] == context
    for line in (1, 5, 6):
        with pytest.raises(ValueError, match="INVALID_RANGE"):
            index.resolve(key, EvidencePointer(lines=[line, line]))
    prediction = _check_prediction(None, "extract", [source])
    assert prediction["source_bytes"] == len(plain["text"].encode()) + len(
        json.dumps(context, ensure_ascii=False).encode()
    )


def test_stage2_readonly_context_omitted_for_plain_text():
    from test_wave_g_structural_index import parse

    from semantica_agent.modules.distillation.semantic_verify import _check_prediction
    from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex
    from semantica_agent.modules.documents.structural_index import build_structural_index

    doc = parse("普通正文")
    structure = build_structural_index(doc.lines, doc.sections, doc.file_format)
    source = frozen_source("普通正文", first=1)
    source["readonly_context"] = structure.readonly_context(doc.lines, 1, 1)
    index = Stage2EvidenceIndex([source])
    for blind in (True, False):
        assert "readonly_context" not in index.source_payload(source, blind=blind)
    assert _check_prediction(None, "extract", [source])["source_bytes"] == len("普通正文".encode())


def test_stage2_readonly_context_bounds_utf8_and_keeps_table_header_atomic():
    from test_wave_g_structural_index import parse

    from semantica_agent.modules.documents.structural_index import build_structural_index

    doc = parse("# A\n## B\n|" + "列" * 1400 + "|值|\n|---|---|\n|甲|乙|")
    structure = build_structural_index(doc.lines, doc.sections, doc.file_format)
    assert structure.tables
    assert structure.readonly_context(doc.lines, 5, 5) == {
        "heading_path": [[1, "# A"], [2, "## B"]]
    }

    # N1 & B2: exclude owned headings/headers, reject cross-table headers, survive missing level.
    multi = parse("# H1\n## H2\n|A|B|\n|---|---|\n|1|2|\n\n|C|D|\n|---|---|\n|3|4|")
    s_multi = build_structural_index(multi.lines, multi.sections, multi.file_format)
    assert s_multi.readonly_context(multi.lines, 1, 1) == {}
    assert s_multi.readonly_context(multi.lines, 2, 2) == {"heading_path": [[1, "# H1"]]}
    assert s_multi.readonly_context(multi.lines, 3, 3) == {
        "heading_path": [[1, "# H1"], [2, "## H2"]]
    }
    assert s_multi.readonly_context(multi.lines, 5, 5) == {
        "heading_path": [[1, "# H1"], [2, "## H2"]],
        "table_header": [[3, "|A|B|"], [4, "|---|---|"]],
    }
    assert "table_header" not in s_multi.readonly_context(multi.lines, 5, 9)

    legacy_sections = [{"section_id": "s1", "start_line": 1, "end_line": 5}]
    s_legacy = build_structural_index(multi.lines, legacy_sections, "markdown")
    assert s_legacy.readonly_context(multi.lines, 5, 5) == {
        "table_header": [[3, "|A|B|"], [4, "|---|---|"]]
    }

    siblings = parse(
        "# Orders\n## Domestic\nNet fare\n## International\nGross fare\n# Refunds\nRefund amount"
    )
    s_sib = build_structural_index(siblings.lines, siblings.sections, siblings.file_format)
    assert s_sib.readonly_context(siblings.lines, 4, 5) == {"heading_path": [[1, "# Orders"]]}
    assert s_sib.readonly_context(siblings.lines, 6, 7) == {}
    assert s_sib.readonly_context(siblings.lines, 5, 5) == {
        "heading_path": [[1, "# Orders"], [4, "## International"]]
    }


def test_stage2_fragment_refs_exclude_context():
    from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex

    s = frozen_source("🧾" * 256 + "余", offset=11)
    index = Stage2EvidenceIndex([dict(s, context=[[6, "outside"]])])
    assert index.payload(s["id"])["refs"] == [["e1", 7, 11, 267], ["e2", 7, 267, 268]]
    assert index.resolve(s["id"], IndexedPointer(ref="e2")).text == "余"
    with pytest.raises(ValueError, match="INVALID_RANGE"):
        index.resolve(s["id"], EvidencePointer(lines=[6, 7]))


def test_stage2_harvest_is_independent_of_malformed_containers():
    from semantica_agent.modules.distillation.semantic_verify import harvest_wire_physical
    from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex

    source = frozen_source("SUM(x)\nflag = 1\ndim")
    index = Stage2EvidenceIndex([source])
    raw = dict(
        claims=dict(source_id=source["id"], rule=dict(formula="SUM(x)")),
        physical_evidence=dict(
            claim_index=0,
            dimensions="dim",
            grain_columns="invented",
            filters=dict(expression="flag = 1"),
        ),
    )
    assert harvest_wire_physical(raw, sources=index) == {"x", "dim", "flag"}


@pytest.mark.parametrize("position", [0, 9, -1, True, None])
def test_stage2_harvest_precedes_wire_validation(position):
    from semantica_agent.modules.distillation.semantic_verify import (
        harvest_wire_physical,
        materialize_stage2_extract_v3,
    )
    from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex

    s = frozen_source("SUM(秘密表.秘密金额)\nflag = 1\ndb.t dim grain")
    peer = frozen_source("peer_id", first=15)
    sources = [s, peer]
    raw = dict(
        claims=[
            dict(source_id=s["id"], lines=[999, 999], rule=dict(formula="`SUM(秘密表.秘密金额)`"))
        ],
        physical_evidence=[
            dict(
                claim_index=position,
                formula="```sql\nSUM(秘密表.秘密金额)\n```",
                evidence={"ref": "bad"},
                source_tables=["db.t", "invented"],
                grain_columns=["grain"],
                dimensions=["dim", "peer_id"],
                filters=[dict(expression="`flag = 1`", kind="REQUIRED", evidence=None)],
            )
        ],
    )
    expected = {"秘密表", "秘密金额", "flag", "db", "t", "dim", "grain"}
    if position != 0:
        expected.add("peer_id")
    assert harvest_wire_physical(raw, sources=Stage2EvidenceIndex(sources)) == expected
    discovered = set()
    with pytest.raises(ValueError):
        materialize_stage2_extract_v3("目标", sources, raw, discovered=discovered)
    assert discovered == expected


@pytest.mark.parametrize("protocol", ["verify-v2", "verify-v3"])
def test_stage2_explicit_links_survive_ledger_and_review(kb, protocol):
    from sqlalchemy import select
    from sqlalchemy.orm import Session
    from test_evidence_ledger import pair, rule, step

    from semantica_agent.modules.distillation import evidence_ledger as ledger

    engine, run, uid = pair(kb)
    assert protocol in ledger.EXPLICIT_LINK_PROTOCOLS
    with Session(engine) as db, db.begin():
        live = db.get(ledger.Run, run.run_id)
        live.config = dict(protocol=protocol)
        rows = list(db.scalars(select(ledger.Evidence).filter_by(run_id=run.run_id)))
        for version, status in enumerate(("EXTRACTED", "VERIFIED", "MERGED"), 1):
            updates = {
                r.fingerprint: [
                    dict(
                        step(rule(applicable_scope="另一范围", assertion=f"独立陈述{i}"), status),
                        mention_ids=[m["mention_id"] for m in r.mentions],
                    )
                ]
                for i, r in enumerate(rows)
            }
            ledger.change(db, live, updates, user_id=uid, expected_version=version)
            for row in rows:
                db.refresh(row)
                (link,) = row.rules
                assert row.status == link["status"] == status
                assert link["mention_ids"] == [m["mention_id"] for m in row.mentions]
        assert not ledger.coverage(db, live.run_id)["blocked"]
        assert all(row.status == "MERGED" for row in rows)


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
    assert EvidencePointer(lines=[1]).lines == [1, 1]
    assert EvidencePointer(lines=1).lines == [1, 1]
    for lines in [[1.0, 1], ["1", 2], [True, 1], [0, 1], [2, 1], [0], [True], ["1"], [1, 2, 3]]:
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
        inventory(EvidenceIndex(spans("a" * 32769)))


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
    assert cleaned.pop("_redaction_tokens")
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


def test_materialize_extract_v3_caps_long_question_quotes():
    long_left = "A" * 5000
    long_right = "B" * 5000
    piece = spans(long_left, long_right)
    index = EvidenceIndex(piece)
    wire = Stage1ExtractWireV3(
        sources=[
            dict(
                source_id=s.source_id,
                claims=[
                    dict(
                        lines=[s.start_line, s.start_line],
                        term="alpha",
                        type="definition",
                        claim="defined",
                    )
                ],
            )
            for s in piece
        ],
        questions=[
            dict(
                category="definition",
                question="Which definition governs?",
                impact="Affects total",
                left_line=1,
                right_line=2,
            )
        ],
    )
    out = materialize_extract_v3(wire, version_id="v1", spans=piece, evidence=index)
    assert len(out.business_questions) == 1
    assert len(out.business_questions[0].left_quote) == 4096
    assert len(out.business_questions[0].right_quote) == 4096


def test_stage2_wire_rule_normalizes_absent_measurement_fields_and_rejects_unknown():
    from semantica_agent.modules.distillation.semantic_verify import materialize_stage2_extract_v3

    sources = [frozen_source("指标名称为测试指标")]
    key = sources[0]["id"]
    batch = materialize_stage2_extract_v3(
        "测试指标",
        sources,
        dict(
            claims=[
                dict(
                    source_id=key,
                    lines=[7, 7],
                    mention_ids=["u1"],
                    rule=dict(
                        target="测试指标",
                        business_domain="core",
                        object="测试指标",
                        applicable_scope="全量范围",
                        statement_type="definition",
                        assertion="指标名称为测试指标",
                        unit=None,
                        precision="",
                    ),
                )
            ]
        ),
    )
    (claim_item,) = batch.core_definitions
    assert (claim_item.rule.unit, claim_item.rule.precision, claim_item.rule.grain) == (
        "不适用",
        "不适用",
        "不适用",
    )
    assert claim_item.rule.conditions == [] and claim_item.rule.exceptions == []
    with pytest.raises(ValueError, match="规则含未核实内容"):
        materialize_stage2_extract_v3(
            "测试指标",
            sources,
            dict(
                claims=[
                    dict(
                        source_id=key,
                        lines=[7, 7],
                        mention_ids=["u1"],
                        rule=dict(
                            target="测试指标",
                            business_domain="core",
                            object="测试指标",
                            applicable_scope="全量范围",
                            statement_type="definition",
                            assertion="指标名称为测试指标",
                            unit="未知",
                        ),
                    )
                ]
            ),
        )


def test_inventory_and_audit_accept_verbatim_long_source_span():
    long_line = "rule: " + ("x" * 6000)
    piece = spans(long_line)
    index = EvidenceIndex(piece)
    inv = materialize_inventory_v3(
        InventoryWireV3(
            inventories=[
                dict(
                    source_id="p1_s1",
                    obligations=[
                        dict(kind="FILTER", polarity="REQUIRED", evidence=dict(lines=[1, 1]))
                    ],
                )
            ]
        ),
        role="verifier_1",
        sources=index,
        expected_source_ids=("p1_s1",),
    )
    assert len(inv.inventories[0].obligations[0].source_span) == len(long_line)
    audit = materialize_audit_v3(
        AuditWireV3(
            verdicts=[
                dict(
                    source_id="p1_s1",
                    verdict="FAIL_REPAIRABLE",
                    dispositions=[dict(obligation_id="o1", disposition="MISSING")],
                    defects=[dict(code="MISSING_OBLIGATION", obligation_id="o1")],
                )
            ]
        ),
        role="verifier_1",
        sources=index,
        inventories={"p1_s1": inv.inventories[0]},
        claim_aliases={"p1_s1": {}},
    )
    assert len(audit.verdicts[0].defects[0].quote) == len(long_line)


def test_stage2_recovers_grounded_same_source_context_only():
    from test_evidence_ledger import rule

    from semantica_agent.modules.distillation.semantic_verify import materialize_stage2_extract_v3
    from semantica_agent.modules.distillation.semantic_wire import (
        UNRESOLVED_CONTEXT_REASON,
        Stage2ExtractWireV3,
    )

    grounded = frozen_source("机票订单范围：SUM(seat_profit_cny)")
    grounded["mentions"] = [
        dict(mention_id="m1", business_domain="机票", applicable_scope="订单")
    ]
    wire = Stage2ExtractWireV3(
        claims=[
            dict(
                source_id=grounded["id"],
                lines=[7, 7],
                mention_ids=["u1"],
                rule=rule(
                    statement_type="formula",
                    formula="SUM(seat_profit_cny)",
                    assertion="汇总",
                    business_domain="未说明",
                    applicable_scope="不适用",
                ),
            )
        ]
    )
    batch = materialize_stage2_extract_v3("有效订单", [grounded], wire)
    recovered = batch.formulas_and_grains[0].rule
    assert recovered.business_domain == "机票"
    assert recovered.applicable_scope == "订单"

    # Explicit value is never overwritten by Stage 1 mention metadata.
    explicit = wire.model_copy(
        update={
            "claims": [
                wire.claims[0].model_copy(
                    update={
                        "rule": wire.claims[0].rule.model_copy(
                            update={"business_domain": "财务"}
                        )
                    }
                )
            ]
        }
    )
    kept = materialize_stage2_extract_v3("有效订单", [grounded], explicit)
    assert kept.formulas_and_grains[0].rule.business_domain == "财务"
    assert kept.formulas_and_grains[0].rule.applicable_scope == "订单"

    # Ungrounded, negated, trailing-excluded, or ambiguous mention context stays unresolved.
    for text, domain, scope in (
        ("SUM(seat_profit_cny)", "机票", "订单"),
        ("airport scope: SUM(seat_profit_cny)", "air", "scope"),
        ("非机票订单：SUM(seat_profit_cny)", "机票", "订单"),
        ("该规则不适用于机票订单。SUM(seat_profit_cny)", "机票", "订单"),
        ("排除机票订单，SUM(seat_profit_cny)", "机票", "订单"),
        ("仅适用酒店订单，不包括机票订单。SUM(seat_profit_cny)", "机票", "订单"),
        ("机票订单不适用。SUM(seat_profit_cny)", "机票", "订单"),
        ("机票订单除外，SUM(seat_profit_cny)", "机票", "订单"),
        ("机票（排除），订单：SUM(seat_profit_cny)", "机票", "订单"),
        ("机票订单（暂不适用）：SUM(seat_profit_cny)", "机票", "订单"),
        ("机票订单（不计入统计）：SUM(seat_profit_cny)", "机票", "订单"),
        ("业务域 != 机票，范围为订单：SUM(seat_profit_cny)", "机票", "订单"),
    ):
        src = frozen_source(text)
        src["mentions"] = [dict(mention_id="m1", business_domain=domain, applicable_scope=scope)]
        pending_wire = Stage2ExtractWireV3(
            claims=[
                dict(
                    source_id=src["id"],
                    lines=[7, 7],
                    mention_ids=["u1"],
                    rule=rule(
                        statement_type="formula",
                        formula="SUM(seat_profit_cny)",
                        assertion="汇总",
                        business_domain="未说明",
                        applicable_scope="未说明",
                    ),
                )
            ]
        )
        pending_batch = materialize_stage2_extract_v3("有效订单", [src], pending_wire)
        assert not pending_batch.formulas_and_grains
        assert pending_batch.source_coverage[0].rule_ids == []
        assert pending_batch.source_coverage[0].pending_reason == UNRESOLVED_CONTEXT_REASON

    # Parenthetical exclusion of another item does not block affirmative context recovery.
    parenthetical_ok = frozen_source("机票订单（不含测试单）：SUM(seat_profit_cny)")
    parenthetical_ok["mentions"] = [
        dict(mention_id="m1", business_domain="机票", applicable_scope="订单")
    ]
    ok_batch = materialize_stage2_extract_v3(
        "有效订单",
        [parenthetical_ok],
        Stage2ExtractWireV3(
            claims=[
                dict(
                    source_id=parenthetical_ok["id"],
                    lines=[7, 7],
                    mention_ids=["u1"],
                    rule=rule(
                        statement_type="formula",
                        formula="SUM(seat_profit_cny)",
                        assertion="汇总",
                        business_domain="未说明",
                        applicable_scope="未说明",
                    ),
                )
            ]
        ),
    )
    assert ok_batch.formulas_and_grains[0].rule.business_domain == "机票"
    assert ok_batch.formulas_and_grains[0].rule.applicable_scope == "订单"

    from semantica_agent.modules.distillation.semantic_wire import _grounded_context_value

    assert not _grounded_context_value("机票", "机票订单（暂不适用）：SUM(seat_profit_cny)")
    assert not _grounded_context_value("机票", "机票订单（不计入统计）：SUM(seat_profit_cny)")
    assert not _grounded_context_value("机票", "业务域 != 机票，范围为订单：SUM(seat_profit_cny)")
    assert _grounded_context_value("机票", "机票订单（不含测试单）：SUM(seat_profit_cny)")

    # Conflicting grounded linked mentions stay unresolved instead of guessing.
    conflicting = frozen_source("机票酒店订单：SUM(seat_profit_cny)")
    conflicting["mentions"] = [
        dict(mention_id="m1", business_domain="机票", applicable_scope="订单"),
        dict(mention_id="m2", business_domain="酒店", applicable_scope="订单"),
    ]
    conflicting_batch = materialize_stage2_extract_v3(
        "有效订单",
        [conflicting],
        Stage2ExtractWireV3(
            claims=[
                dict(
                    source_id=conflicting["id"],
                    lines=[7, 7],
                    mention_ids=["u1", "u2"],
                    rule=rule(
                        statement_type="formula",
                        formula="SUM(seat_profit_cny)",
                        assertion="汇总",
                        business_domain="未说明",
                        applicable_scope="未说明",
                    ),
                )
            ]
        ),
    )
    assert not conflicting_batch.formulas_and_grains
    assert conflicting_batch.source_coverage[0].pending_reason == UNRESOLVED_CONTEXT_REASON


def test_stage2_unresolved_context_atomic_pending_preserves_sibling_claim_indices():
    from test_evidence_ledger import rule

    from semantica_agent.modules.distillation.semantic_verify import materialize_stage2_extract_v3
    from semantica_agent.modules.distillation.semantic_wire import (
        UNRESOLVED_CONTEXT_REASON,
        Stage2ExtractWireV3,
    )

    unresolved = frozen_source("说明一行\nSUM(seat_profit_cny)", first=10)
    sibling = frozen_source("SUM(amount_cny)", first=20)
    wire = Stage2ExtractWireV3(
        claims=[
            dict(
                source_id=unresolved["id"],
                lines=[10, 10],
                mention_ids=["u1"],
                rule=rule(statement_type="definition", assertion="说明一行"),
            ),
            dict(
                source_id=unresolved["id"],
                lines=[11, 11],
                mention_ids=["u1"],
                rule=rule(
                    statement_type="formula",
                    formula="SUM(seat_profit_cny)",
                    assertion="汇总",
                    business_domain="未说明",
                    applicable_scope="未说明",
                ),
            ),
            dict(
                source_id=sibling["id"],
                lines=[20, 20],
                mention_ids=["u1"],
                rule=rule(
                    statement_type="formula",
                    formula="SUM(amount_cny)",
                    assertion="按金额汇总",
                ),
            ),
        ],
        physical_evidence=[
            dict(claim_index=1, formula="SUM(seat_profit_cny)", evidence=dict(lines=[11, 11])),
            dict(claim_index=2, formula="SUM(amount_cny)", evidence=dict(lines=[20, 20])),
        ],
    )
    discovered = set()
    batch = materialize_stage2_extract_v3(
        "有效订单", [unresolved, sibling], wire, discovered=discovered
    )
    assert "seat_profit_cny" in discovered and "amount_cny" in discovered
    assert not batch.core_definitions
    assert len(batch.formulas_and_grains) == 1
    kept_formula = batch.formulas_and_grains[0]
    assert kept_formula.source_id == sibling["id"]
    assert len(batch.physical_evidence) == 1
    assert batch.physical_evidence[0].candidate_id == kept_formula.id
    assert batch.physical_evidence[0].formula == "SUM(amount_cny)"
    cov = {row.source_id: row for row in batch.source_coverage}
    assert cov[unresolved["id"]].rule_ids == []
    assert cov[unresolved["id"]].pending_reason == UNRESOLVED_CONTEXT_REASON
    assert cov[sibling["id"]].rule_ids == [kept_formula.id]

    # Non-context validation errors on unresolved sources stay technical errors (never masked).
    unresolved_formula = rule(
        statement_type="formula",
        formula="SUM(seat_profit_cny)",
        assertion="汇总",
        business_domain="未说明",
        applicable_scope="未说明",
    )
    for bad_payload in (
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=["u1"],
                    rule=rule(object="未知", business_domain="未说明", applicable_scope="未说明"),
                )
            ]
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=["u1"],
                    rule=rule(
                        statement_type="formula",
                        formula="不适用",
                        assertion="汇总",
                        business_domain="未说明",
                        applicable_scope="未说明",
                    ),
                )
            ]
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=["u1"],
                    rule=rule(
                        target="错误目标",
                        statement_type="formula",
                        formula="SUM(seat_profit_cny)",
                        assertion="汇总",
                        business_domain="未说明",
                        applicable_scope="未说明",
                    ),
                )
            ]
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=["u1", "u1"],
                    rule=unresolved_formula,
                )
            ]
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=[],
                    rule=unresolved_formula,
                )
            ]
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=["u1"],
                    rule=rule(
                        statement_type="formula",
                        formula="SUM(seat_profit_cny)",
                        assertion="汇总",
                        business_domain="未说明",
                        applicable_scope="未说明",
                        effective_from="2026-06-01",
                        effective_to="2026-01-01",
                    ),
                )
            ]
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=["u1"],
                    rule=unresolved_formula,
                )
            ],
            physical_evidence=[
                dict(claim_index=0, formula="SUM(seat_profit_cny)", evidence=dict(lines=[11, 11])),
                dict(claim_index=0, formula="SUM(seat_profit_cny)", evidence=dict(lines=[11, 11])),
            ],
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=["u1"],
                    rule=unresolved_formula,
                )
            ],
            physical_evidence=[
                dict(claim_index=0, formula="SUM(other_col)", evidence=dict(lines=[11, 11])),
            ],
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[11, 11],
                    mention_ids=["u1"],
                    rule=unresolved_formula,
                )
            ],
            physical_evidence=[
                dict(claim_index=0, formula="", evidence=dict(lines=[11, 11])),
            ],
        ),
        dict(
            claims=[
                dict(
                    source_id=unresolved["id"],
                    lines=[99, 99],
                    mention_ids=["u1"],
                    rule=unresolved_formula,
                )
            ]
        ),
    ):
        with pytest.raises(ValueError):
            materialize_stage2_extract_v3("有效订单", [unresolved], bad_payload)
    with pytest.raises(ValueError, match="INVALID_PENDING"):
        materialize_stage2_extract_v3(
            "有效订单",
            [unresolved],
            Stage2ExtractWireV3(
                claims=[wire.claims[1]],
                pending=[dict(source_id=unresolved["id"], reason=UNRESOLVED_CONTEXT_REASON)],
            ),
        )
