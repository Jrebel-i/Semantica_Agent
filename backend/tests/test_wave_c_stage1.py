import json
from decimal import Decimal
from hashlib import sha256
from itertools import permutations
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_stage1_obligation_repair import A, claim, mixed, resume, run, stop_after_retry
from test_stage1_semantic_v2 import MODELS, second
from test_stage1_semantic_v2 import env as env

import semantica_agent.modules.documents.semantic_extraction as extraction
from semantica_agent.modules.documents import semantic_migration as migration
from semantica_agent.modules.documents import semantic_repair as repair
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.checkpoints import (
    STAGE1_BEHAVIORAL_REVISION,
    _repair_retry_reason,
)
from semantica_agent.modules.documents.migrator import serialize_semantic_request
from semantica_agent.modules.documents.models import ZoneAMigrationCall, ZoneAMigrationTask
from semantica_agent.modules.documents.semantic_migration import (
    _LEGACY_KNOWLEDGE_PROMPTS,
    _LEGACY_PROMPTS,
    _PATCH_PROMPTS,
    PROMPTS,
    _decide,
)
from semantica_agent.modules.documents.semantic_spans import group_spans
from semantica_agent.modules.documents.semantic_wire import (
    Stage1ExtractWireV3,
    materialize_extract_v3,
)
from semantica_agent.semantic_audit.contracts import (
    ObligationDisposition,
    ObligationItem,
    SourceAuditVerdict,
    SourceObligationInventory,
)
from semantica_agent.semantic_audit.diagnostics import _PATCH_DIAGNOSTICS
from semantica_agent.semantic_audit.wire import EvidenceIndex, ResolvedEvidence

FROZEN_LEGACY_PROMPT_HASHES = {
    "audit": "279bf7e2c09669dc181e3dfe08bc9b117f2cf1ba21e0c6bd1442add7e94f0e61",
    "cross_piece_audit": "2407d3ce96a7fca87623e26c6cf66d72b26d023f425a3486c5e2f225facc7041",
    "extract": "2a28762958a3972be9018f589ab7ad71710b9b87095edefc670df560fa2922a4",
    "inventory": "abbff1e86e6caa006942216088ddee8a30d93711c9e26a1fb57c5abf9aabd98a",
    "repair": "4c926619bd18111d2faadea956288bf34a298f3cc7ee7e447604d47671472938",
}
FROZEN_LEGACY_KNOWLEDGE_HASHES = {
    "audit": "279bf7e2c09669dc181e3dfe08bc9b117f2cf1ba21e0c6bd1442add7e94f0e61",
    "cross_piece_audit": "2407d3ce96a7fca87623e26c6cf66d72b26d023f425a3486c5e2f225facc7041",
    "extract": "bfee04a2037af1e92eb08fdb3b64c4934f3aafa2df03a2ba35e3e04c87a97a87",
    "inventory": "abbff1e86e6caa006942216088ddee8a30d93711c9e26a1fb57c5abf9aabd98a",
    "repair": "16befb39c24ab71814defd2f8d5bfa74159a59c8afd0979d21ff657a263d889c",
}


def _obligation(
    identifier,
    source_span,
    value_or_operator=None,
    kind="FORMULA",
    polarity="REQUIRED",
):
    text = source_span.text if hasattr(source_span, "text") else source_span
    return ObligationItem(
        id=identifier,
        kind=kind,
        polarity=polarity,
        source_span=text,
        value_or_operator=value_or_operator,
    )


def _claim(text, *, effective_from=None, effective_to=None, statement_type="formula"):
    return SimpleNamespace(
        summary_claim=text,
        conditions=[],
        exceptions=[],
        applicable_scope="",
        effective_from=effective_from,
        effective_to=effective_to,
        statement_type=statement_type,
    )


def _disposition(identifier, claim_ids=("c1",)):
    return ObligationDisposition(
        obligation_id=identifier,
        disposition="COVERED",
        claim_ids=list(claim_ids),
    )


def _quorum_decision(
    source_text,
    candidate_text,
    *,
    literal=None,
    kind="FORMULA",
    effective_from=None,
    effective_to=None,
    legacy=False,
):
    spans = group_spans(Piece([dict(line_no=1, section_id="s", text=source_text)], []), 1)
    span = spans[0]
    index = EvidenceIndex(spans)
    claim_wire = dict(
        term="Metric",
        claim=candidate_text,
        type="formula" if kind == "FORMULA" else "definition",
        lines=[1, 1],
    )
    if effective_from is not None:
        claim_wire["effective_from"] = effective_from
    if effective_to is not None:
        claim_wire["effective_to"] = effective_to
    result = materialize_extract_v3(
        Stage1ExtractWireV3(sources=[dict(source_id=span.source_id, claims=[claim_wire])]),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    mid = result.mentions[0].mention_id
    ev = ResolvedEvidence(
        span.source_id, "s", 1, 1, span.start_offset, span.end_offset, source_text
    )
    inventories = {}
    votes = {}
    for role in ("verifier_1", "verifier_2"):
        index.obligation_evidence[role, span.source_id, "o1"] = ev
        inventories[role] = {
            span.source_id: SourceObligationInventory(
                source_id=span.source_id,
                obligations=[_obligation("o1", ev, value_or_operator=literal, kind=kind)],
            )
        }
        votes[role] = {
            span.source_id: SourceAuditVerdict(
                source_id=span.source_id,
                verdict="PASS",
                dispositions=[_disposition("o1", (mid,))],
            )
        }
    return span.source_id, _decide(spans, result, inventories, votes, evidence=index, legacy=legacy)


@pytest.mark.parametrize("code", ["7C", "8B", "123X"])
def test_numeric_facts_reject_codes_and_preserve_legacy_behavior(code):
    facts = extraction._literals("CASE WHEN x IN ('7C', '8B') THEN 8B (otherwise 0) >= -1.25%")

    assert (Decimal("7"), "") not in facts
    assert (Decimal("8"), "") not in facts
    assert (Decimal("8"), "%") not in facts
    assert (Decimal("-1.25"), "%") in facts
    assert extraction._literals("2024-03-07") == {"2024-03-07"}

    sid_modern, dec_modern = _quorum_decision(code, "value", kind="FACT", legacy=False)
    assert sid_modern in dec_modern.accepted_source_ids

    sid_legacy, dec_legacy = _quorum_decision(code, "value", kind="FACT", legacy=True)
    assert sid_legacy not in dec_legacy.accepted_source_ids
    assert any(d.code == "MISSING_OBLIGATION" for d in dec_legacy.defects_by_source[sid_legacy])


@pytest.mark.parametrize("count", [1, 2, 24])
def test_24_obligations_case_in_deduplicates_without_false_drift(monkeypatch, count):
    source_text = "CASE WHEN x IN ('7C', '8B') THEN 1 ELSE 0 END"
    evidence = ResolvedEvidence("source", "section", 1, 1, 0, len(source_text), source_text)
    inventory = SourceObligationInventory(
        source_id="source",
        obligations=[_obligation(f"o{i}", evidence, kind="FACT") for i in range(count)],
    )
    vote = SourceAuditVerdict(
        source_id="source",
        verdict="PASS",
        dispositions=[_disposition(f"o{i}") for i in range(count)],
    )
    claims = {"c1": _claim("7C or 8B (otherwise 0)", statement_type="definition")}
    calls = []
    original = extraction.structured_defects

    def counted(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(extraction, "structured_defects", counted)
    found = list(
        extraction.trace_defects(
            inventory,
            vote,
            claims,
            evidence_by_id={f"o{i}": evidence for i in range(count)},
            role="verifier_1",
        )
    )

    assert len(calls) == 1
    assert not any(d.code == "FORMULA_OR_UNIT_DRIFT" for d in found)


@pytest.mark.parametrize(
    ("source_text", "candidate_text", "literal", "expected_code"),
    [
        ("ROUND(SUM(x), 2)", "ROUND(AVG(x), 2)", "2", "FORMULA_OR_UNIT_DRIFT"),
        ("SUM(x) >= 10", "SUM(y) >= 10", "10", "FORMULA_OR_UNIT_DRIFT"),
        ("x NOT IN (1,2)", "x IN (1,2)", "1", "NEGATION_INVERSION"),
        ("x >= 10 plus 2", "x > 10 plus 2", "2", "FORMULA_OR_UNIT_DRIFT"),
        ("x >= 5% plus 2", "x >= 5 plus 2", "2", "FORMULA_OR_UNIT_DRIFT"),
        (
            "2025-01-01 to 2025-05-01",
            "2025-05-01 to 2025-01-01",
            "2025-01-01",
            "TEMPORAL_DRIFT",
        ),
    ],
)
def test_narrow_literal_never_suppresses_complete_evidence_drift(
    source_text, candidate_text, literal, expected_code
):
    sid, decision = _quorum_decision(source_text, candidate_text, literal=literal, kind="FACT")

    assert sid not in decision.accepted_source_ids
    assert any(d.code == expected_code for d in decision.defects_by_source[sid])


@pytest.mark.parametrize(
    "start,end",
    [("2025-02-01", "2025-02-02"), ("2025-01-01", "2025-04-30"), ("2025-01-02", "2025-05-01")],
)
def test_effective_interval_drift_is_caught_without_literal(start, end):
    sid, decision = _quorum_decision(
        "2025-01-01 to 2025-05-01",
        "2025-01-01 to 2025-05-01",
        literal=None,
        kind="PERIOD",
        effective_from=start,
        effective_to=end,
    )

    assert sid not in decision.accepted_source_ids
    assert any(d.code == "TEMPORAL_DRIFT" for d in decision.defects_by_source[sid])


@pytest.mark.parametrize("order", [("o1", "o2", "o3"), ("o2", "o1", "o3")])
def test_distinct_literal_checks_do_not_collide_or_depend_on_order(order):
    ev = ResolvedEvidence("source", "s", 1, 1, 0, 15, "F(x) and G(y)")
    obligations = {
        "o1": _obligation("o1", ev, value_or_operator="F(x)", kind="FACT"),
        "o2": _obligation("o2", ev, value_or_operator="G(y)", kind="FACT"),
        "o3": _obligation("o3", ev, value_or_operator=None, kind="FACT"),
    }
    dispositions = {
        "o1": _disposition("o1", ("c1",)),
        "o2": _disposition("o2", ("c1",)),
        "o3": _disposition("o3", ("c2",)),
    }
    inventory = SourceObligationInventory(
        source_id="source", obligations=[obligations[k] for k in order]
    )
    vote = SourceAuditVerdict(
        source_id="source",
        verdict="PASS",
        dispositions=[dispositions[k] for k in order],
    )
    claims = {"c1": _claim("F(x)"), "c2": _claim("G(y)")}
    found = list(
        extraction.trace_defects(
            inventory,
            vote,
            claims,
            evidence_by_id={"o1": ev, "o2": ev, "o3": ev},
            role="verifier_1",
        )
    )
    drift = [d for d in found if d.code == "FORMULA_OR_UNIT_DRIFT"]

    assert [d._binding for d in drift] == [("verifier_1", "source", "o2", ("c1",))]


@pytest.mark.parametrize("order", [("o1", "o2"), ("o2", "o1")])
def test_period_dispositions_are_order_independent(order):
    spans = group_spans(
        Piece([dict(line_no=1, section_id="s", text="2025-01-01 to 2025-05-01")], []), 1
    )
    span = spans[0]
    index = EvidenceIndex(spans)
    result = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=span.source_id,
                    claims=[
                        dict(
                            term="PeriodStart",
                            claim="Starts 2025-01-01",
                            type="definition",
                            lines=[1, 1],
                        ),
                        dict(
                            term="PeriodEnd",
                            claim="Ends 2025-05-01",
                            type="definition",
                            lines=[1, 1],
                        ),
                    ],
                )
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    c1, c2 = [m.mention_id for m in result.mentions]
    ev = ResolvedEvidence(span.source_id, "s", 1, 1, span.start_offset, span.end_offset, span.text)
    ob_map = {
        "o1": _obligation("o1", ev, value_or_operator="2025-01-01", kind="PERIOD"),
        "o2": _obligation("o2", ev, value_or_operator="2025-05-01", kind="PERIOD"),
    }
    disp_map = {
        "o1": _disposition("o1", (c1,)),
        "o2": _disposition("o2", (c2,)),
    }
    inventories = {}
    votes = {}
    for role in ("verifier_1", "verifier_2"):
        index.obligation_evidence[role, span.source_id, "o1"] = ev
        index.obligation_evidence[role, span.source_id, "o2"] = ev
        inventories[role] = {
            span.source_id: SourceObligationInventory(
                source_id=span.source_id,
                obligations=[ob_map[k] for k in order],
            )
        }
        votes[role] = {
            span.source_id: SourceAuditVerdict(
                source_id=span.source_id,
                verdict="PASS",
                dispositions=[disp_map[k] for k in order],
            )
        }
    decision = _decide(spans, result, inventories, votes, evidence=index)

    assert span.source_id in decision.accepted_source_ids
    assert not any(d.code == "TEMPORAL_DRIFT" for d in decision.defects_by_source[span.source_id])


def test_deduplication_preserves_all_obligation_bindings_and_coordinate_independence(monkeypatch):
    first = ResolvedEvidence("source", "section", 1, 1, 0, 10, "SUM(x)")
    second = ResolvedEvidence("source", "section", 1, 1, 20, 30, "SUM(x)")
    inventory = SourceObligationInventory(
        source_id="source",
        obligations=[
            _obligation("o1", first, kind="FACT"),
            _obligation("o2", first, kind="FACT"),
            _obligation("o3", second, kind="FACT"),
        ],
    )
    vote = SourceAuditVerdict(
        source_id="source",
        verdict="PASS",
        dispositions=[
            _disposition("o1", ("c1",)),
            _disposition("o2", ("c1",)),
            _disposition("o3", ("c2",)),
        ],
    )
    claims = {"c1": _claim("AVG(x)"), "c2": _claim("SUM(x)")}
    calls = []
    original = extraction.structured_defects

    def counted(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(extraction, "structured_defects", counted)
    bindings = set()
    for role in ("verifier_1", "verifier_2"):
        found = list(
            extraction.trace_defects(
                inventory,
                vote,
                claims,
                evidence_by_id={"o1": first, "o2": first, "o3": second},
                role=role,
            )
        )
        drift = [d for d in found if d.code == "FORMULA_OR_UNIT_DRIFT"]
        bindings.update(d._binding for d in drift)

    assert len(calls) == 4
    assert bindings == {
        ("verifier_1", "source", "o1", ("c1",)),
        ("verifier_1", "source", "o2", ("c1",)),
        ("verifier_2", "source", "o1", ("c1",)),
        ("verifier_2", "source", "o2", ("c1",)),
    }

    same_claim_calls = []
    monkeypatch.setattr(
        extraction,
        "structured_defects",
        lambda *args, **kwargs: (
            same_claim_calls.append((args, kwargs)) or original(*args, **kwargs)
        ),
    )
    same_claim_inv = SourceObligationInventory(
        source_id="source",
        obligations=[
            _obligation("o1", first, kind="FACT"),
            _obligation("o2", second, kind="FACT"),
        ],
    )
    same_claim_vote = SourceAuditVerdict(
        source_id="source",
        verdict="PASS",
        dispositions=[_disposition("o1", ("c2",)), _disposition("o2", ("c2",))],
    )
    list(
        extraction.trace_defects(
            same_claim_inv,
            same_claim_vote,
            claims,
            evidence_by_id={"o1": first, "o2": second},
            role="verifier_1",
        )
    )
    assert len(same_claim_calls) == 2


def test_identical_literal_and_complete_check_runs_once(monkeypatch):
    ev = ResolvedEvidence("source", "section", 1, 1, 0, 6, "SUM(x)")
    inventory = SourceObligationInventory(
        source_id="source",
        obligations=[_obligation("o1", ev, value_or_operator="SUM(x)", kind="FACT")],
    )
    vote = SourceAuditVerdict(
        source_id="source", verdict="PASS", dispositions=[_disposition("o1", ("c1",))]
    )
    calls = []
    original = extraction.structured_defects

    def counted(*args, **kwargs):
        calls.append((args, kwargs))
        return original(*args, **kwargs)

    monkeypatch.setattr(extraction, "structured_defects", counted)
    list(
        extraction.trace_defects(
            inventory, vote, {"c1": _claim("SUM(x)")}, evidence_by_id={"o1": ev}, role="verifier_1"
        )
    )

    assert len(calls) == 1


@pytest.mark.parametrize(
    "source,candidate",
    [
        ("时间筛选(值仅示例)", "时间筛选；值仅示例"),
        ("业务默认筛选(≥90%固定)", "业务默认筛选，>= 90%固定"),
        ("来源（查询次数累计，消歧③频率排序数据源）", "来源，查询次数累计，消歧3频率排序数据源"),
    ],
)
def test_trace_defects_preserves_inventory_prose_fragment_through_claim_binding(source, candidate):
    sid, decision = _quorum_decision(
        source,
        candidate,
        literal=source,
        kind="CONDITION",
    )
    assert sid in decision.accepted_source_ids
    assert not decision.defects_by_source[sid]


@pytest.mark.parametrize(
    "source,candidate,kind",
    [
        ("汇总金额(交易收入) + F(x)", "汇总金额，交易收入 + F(x)", "FORMULA"),
        ("时间筛选(值仅示例)", "时间筛选其他；值仅示例", "CONDITION"),
        ("时间筛选(值仅示例)", "时间筛选；地区筛选，值仅示例", "CONDITION"),
        ("时间筛选(值仅示例)", "时间筛选；地区筛选；值仅示例", "CONDITION"),
        ("时间筛选(值仅示例)", "时间筛选；并非：值仅示例", "CONDITION"),
        ("时间筛选(值仅示例)", "时间筛选：已排除；值仅示例", "CONDITION"),
        ("时间筛选(值仅示例)", "时间筛选；排除 值仅示例", "CONDITION"),
        ("时间筛选(值仅示例)", "时间筛选；no 值仅示例", "CONDITION"),
        ("代码限定(ID)", "代码限定，ıd", "CONDITION"),
    ],
)
def test_trace_defects_rejects_prose_formula_boundary_negation_and_unicode_drift(
    source, candidate, kind
):
    sid, decision = _quorum_decision(source, candidate, literal=source, kind=kind)
    assert sid not in decision.accepted_source_ids
    assert decision.defects_by_source[sid]


@pytest.mark.parametrize("order", [("o1", "o2"), ("o2", "o1")])
def test_shared_anchor_complete_evidence_uses_related_claim_scope(order):
    source = "country IN ('A','B')；分组说明(仅为示例，必须复核)"
    spans = group_spans(Piece([dict(line_no=1, section_id="s", text=source)], []), 1)
    span = spans[0]
    index = EvidenceIndex(spans)
    result = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=span.source_id,
                    claims=[
                        dict(
                            term="MetricA",
                            claim="country IN ('A','B')",
                            type="filter",
                            lines=[1, 1],
                        ),
                        dict(
                            term="MetricB",
                            claim="分组说明，仅为示例，必须复核",
                            type="definition",
                            lines=[1, 1],
                        ),
                    ],
                )
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    m_a, m_b = result.mentions[0].mention_id, result.mentions[1].mention_id
    ev = ResolvedEvidence(span.source_id, "s", 1, 1, span.start_offset, span.end_offset, source)
    ob_map = {
        "o1": _obligation("o1", ev, kind="FACT"),
        "o2": _obligation(
            "o2", ev, value_or_operator="分组说明(仅为示例，必须复核)", kind="CONDITION"
        ),
    }
    disp_map = {
        "o1": _disposition("o1", (m_a,)),
        "o2": _disposition("o2", (m_b,)),
    }
    inventories = {}
    votes = {}
    for role in ("verifier_1", "verifier_2"):
        index.obligation_evidence[role, span.source_id, "o1"] = ev
        index.obligation_evidence[role, span.source_id, "o2"] = ev
        inventories[role] = {
            span.source_id: SourceObligationInventory(
                source_id=span.source_id,
                obligations=[ob_map[k] for k in order],
            )
        }
        votes[role] = {
            span.source_id: SourceAuditVerdict(
                source_id=span.source_id,
                verdict="PASS",
                dispositions=[disp_map[k] for k in order],
            )
        }
    decision = _decide(spans, result, inventories, votes, evidence=index)
    assert span.source_id in decision.accepted_source_ids
    assert not decision.defects_by_source[span.source_id]


def test_trace_defects_rejects_cross_claim_split_parenthetical():
    source = "时间筛选(值仅示例)"
    spans = group_spans(Piece([dict(line_no=1, section_id="s", text=source)], []), 1)
    span = spans[0]
    index = EvidenceIndex(spans)
    result = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=span.source_id,
                    claims=[
                        dict(term="MetricA", claim="时间筛选", type="filter", lines=[1, 1]),
                        dict(term="MetricB", claim="值仅示例", type="filter", lines=[1, 1]),
                    ],
                )
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    mids = tuple(m.mention_id for m in result.mentions)
    ev = ResolvedEvidence(span.source_id, "s", 1, 1, span.start_offset, span.end_offset, source)
    inventories = {}
    votes = {}
    for role in ("verifier_1", "verifier_2"):
        index.obligation_evidence[role, span.source_id, "o1"] = ev
        inventories[role] = {
            span.source_id: SourceObligationInventory(
                source_id=span.source_id,
                obligations=[_obligation("o1", ev, value_or_operator=source, kind="CONDITION")],
            )
        }
        votes[role] = {
            span.source_id: SourceAuditVerdict(
                source_id=span.source_id,
                verdict="PASS",
                dispositions=[_disposition("o1", mids)],
            )
        }
    decision = _decide(spans, result, inventories, votes, evidence=index)
    assert span.source_id not in decision.accepted_source_ids
    assert decision.defects_by_source[span.source_id]


def test_trace_defects_supports_string_fallback_and_vote_without_source_id():
    inventory = SimpleNamespace(
        obligations=[_obligation("o1", "SUM(x)", kind="FACT")],
    )
    vote = SimpleNamespace(dispositions=[_disposition("o1", ("c1",))])
    found = list(extraction.trace_defects(inventory, vote, {"c1": _claim("AVG(x)")}))

    assert any(d.code == "FORMULA_OR_UNIT_DRIFT" for d in found)


@pytest.mark.parametrize("order", list(permutations(range(3))))
def test_write_groups_use_public_aliases_transitive_connectivity_and_decode_round_trip(order):
    spans = group_spans(
        Piece(
            [
                dict(line_no=1, section_id="s", text="rule alpha"),
                dict(line_no=2, section_id="s", text="rule beta"),
                dict(line_no=3, section_id="s", text="rule gamma"),
            ],
            [],
        ),
        1,
    )
    index = EvidenceIndex(spans)
    original = materialize_extract_v3(
        Stage1ExtractWireV3(
            sources=[
                dict(
                    source_id=A,
                    claims=[
                        claim("rule alpha", 1),
                        claim("rule beta", 2),
                        claim("rule gamma", 3),
                    ],
                )
            ]
        ),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    m1, m2, m3 = [m.mention_id for m in original.mentions]
    ev1 = index.full_line(1)
    ev2 = index.full_line(2)
    ev3 = index.full_line(3)
    base = repair.digest(original.model_dump())
    t_a = repair.RepairTarget(
        "t_internal_a", A, ("FORMULA_OR_UNIT_DRIFT",), (), (m1,), (), (), (ev1,), (), base
    )
    t_b = repair.RepairTarget(
        "t_internal_b", A, ("FORMULA_OR_UNIT_DRIFT",), (), (m1, m2), (), (), (ev1, ev2), (), base
    )
    t_c = repair.RepairTarget(
        "t_internal_c", A, ("CONDITION_OMISSION",), (), (m2,), (), (), (ev2,), (), base
    )
    t_overlap_only = repair.RepairTarget(
        "t_internal_d",
        A,
        ("MISSING_OBLIGATION",),
        (),
        (m3,),
        (),
        (),
        (ev2, ev3),
        (),
        base,
    )
    related = (t_a, t_b, t_c)
    component = repair.RepairComponent(
        "comp_1",
        (*(related[i] for i in order), t_overlap_only),
        frozenset({m1, m2, m3}),
        (),
    )

    payload, decode = repair.repair_request([component], original, index)

    assert payload["write_groups"] == [
        {
            "source_id": A,
            "component_id": "comp_1",
            "target_ids": ["t1", "t2", "t3"],
            "shared_mentions": ["m1", "m2"],
        }
    ]
    advertised_ids = payload["write_groups"][0]["target_ids"]
    decoded = decode(
        dict(
            patches=[
                dict(source_id=A, target_ids=advertised_ids, remove_mentions=["m1"]),
                dict(source_id=A, target_ids=["t4"], remove_mentions=["m3"]),
            ]
        ),
        True,
    )
    assert len(decoded.patches) == 2

    with pytest.raises(repair.PatchValidationError) as exc:
        decode(
            dict(
                patches=[
                    dict(
                        source_id=A,
                        target_ids=[t_a.target_id, t_b.target_id, t_c.target_id],
                    ),
                    dict(source_id=A, target_ids=[t_overlap_only.target_id]),
                ]
            ),
            True,
        )
    assert exc.value.diagnostic_code == "patch_target_coverage"


def test_stage1_guidance_frozen_legacy_hashes_and_revision():
    for kind, expected_hash in FROZEN_LEGACY_PROMPT_HASHES.items():
        assert sha256(_LEGACY_PROMPTS[kind].encode()).hexdigest() == expected_hash
    for kind, expected_hash in FROZEN_LEGACY_KNOWLEDGE_HASHES.items():
        assert sha256(_LEGACY_KNOWLEDGE_PROMPTS[kind].encode()).hexdigest() == expected_hash

    assert "INVENTORY_LITERAL_GUIDANCE" not in PROMPTS["inventory"]
    assert "registered literals" in PROMPTS["inventory"]
    assert "Return an empty inventory" in PROMPTS["inventory"]
    assert "Use process, scenario, reference, and skip" not in PROMPTS["inventory"]
    assert "candidate" not in PROMPTS["inventory"].lower()

    for stage_kind in ("extract", "repair"):
        assert "Use process, scenario, reference, and skip" in PROMPTS[stage_kind]
        assert "Return an empty inventory" not in PROMPTS[stage_kind]

    for prompt in _PATCH_PROMPTS.values():
        assert "Use process, scenario, reference, and skip" in prompt
        assert "Return an empty inventory" not in prompt
        assert "Emit one patch per target" not in prompt

    assert STAGE1_BEHAVIORAL_REVISION == {
        "grounding_binding": "stage1-wave-c-v3",
        "repair_planning_application": "stage1-wave-c-v1",
        "audit_materialization": "stage1-wave-c-v1",
        "public_projection_attribution": "stage1-wave-c-v1",
        "capacity_estimation": "stage1-wave-b-v2",
    }


def test_retry_reasons_are_allowlisted_and_legacy_gated():
    def data(reason):
        return {"diagnostic": {"reason": reason}}

    for code in _PATCH_DIAGNOSTICS:
        assert _repair_retry_reason("repair", "MODEL_RESPONSE_INVALID", data(code)) == code
    assert _repair_retry_reason("repair", "MODEL_RESPONSE_INVALID", data("raw secret")) is None
    assert (
        _repair_retry_reason("inventory_w1", "MODEL_RESPONSE_INVALID", data("ungrounded_literal"))
        == "ungrounded_literal"
    )
    assert (
        _repair_retry_reason(
            "inventory_w1", "MODEL_RESPONSE_INVALID", data("ungrounded_literal"), legacy=True
        )
        is None
    )
    assert (
        _repair_retry_reason("inventory_w1", "MODEL_RESPONSE_INVALID", data("raw secret")) is None
    )


@pytest.mark.parametrize("index", [0, -1])
def test_inventory_ungrounded_literal_retry_preserves_execution_and_replays(
    env, monkeypatch, index
):
    seen = []
    recorded_inv = []
    gateway = env[2]
    original_call = gateway.call_semantic_stage

    def spy_call(*, stage, model, payload, **kwargs):
        if stage == "inventory_w1" and model == MODELS[1]:
            body = serialize_semantic_request(
                model=model,
                payload=payload,
                budget=kwargs["budget"],
                system_prompt=kwargs["system_prompt"],
                disable_thinking=kwargs["disable_thinking"],
                audit=kwargs.get("audit", False),
                execution=kwargs.get("execution"),
            )
            recorded_inv.append(
                dict(
                    payload=payload,
                    execution=kwargs.get("execution"),
                    system_prompt=kwargs["system_prompt"],
                    body=body,
                )
            )
        return original_call(stage=stage, model=model, payload=payload, **kwargs)

    monkeypatch.setattr(gateway, "call_semantic_stage", spy_call)

    def transform(stage, model, payload, answer):
        if stage == "inventory_w1" and model == MODELS[1]:
            seen.append(payload)
            if len(seen) == 1:
                entries = answer["inventories"]
                assert len(entries) > 1
                entries[index]["obligations"][0]["value_or_operator"] = "NOT_IN_SOURCE"

    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, _ = mixed(env, "PASS", transform=transform)

    assert len(seen) == 1
    task, audit = resume(env, task)
    assert audit is not None, task
    assert len(seen) == 2

    first, second = seen
    assert "correction" not in first
    assert second["correction"] == {
        "failure_code": "ungrounded_literal",
        "instruction": (
            "Use an in-evidence registered literal reference or an exact contiguous "
            "source substring. Preserve every obligation."
        ),
    }

    with Session(env[0].app.state.engine) as db:
        rows = db.scalars(
            select(ZoneAMigrationCall)
            .filter_by(task_id=task["task_id"], stage="inventory_w1", model_name=MODELS[1])
            .order_by(ZoneAMigrationCall.created_at)
        ).all()
        assert len(rows) == 2
        first_meta, second_meta = [json.loads(r.response_json) for r in rows]
        assert first_meta["kind"] == "validation_retry"
        assert first_meta["diagnostic"] == {"reason": "ungrounded_literal"}
        assert second_meta["kind"] == "success"
        assert rows[0].request_sha256 != rows[1].request_sha256

    assert len(recorded_inv) == 2
    assert recorded_inv[0]["execution"] == recorded_inv[1]["execution"]
    assert recorded_inv[1]["execution"] is not None
    assert [r.request_sha256 for r in rows] == [sha256(c["body"]).hexdigest() for c in recorded_inv]

    task_replayed, audit_replayed = resume(env, task)
    assert audit_replayed is not None, task_replayed
    assert len(seen) == 2


def test_legacy_inventory_ungrounded_literal_keeps_legacy_retry_and_replay(env, monkeypatch):
    client, _, gateway = env
    second(client)
    seen = []
    recorded_inv = []
    original_call = gateway.call_semantic_stage

    def spy_call(*, stage, model, payload, **kwargs):
        answer = original_call(stage=stage, model=model, payload=payload, **kwargs)
        if stage == "inventory_w1" and model == MODELS[1]:
            seen.append(payload)
            recorded_inv.append(
                dict(
                    execution=kwargs.get("execution"),
                    system_prompt=kwargs["system_prompt"],
                )
            )
            if len(seen) == 1:
                answer["inventories"][0]["obligations"][0]["value_or_operator"] = "NOT_IN_SOURCE"
        return answer

    monkeypatch.setattr(gateway, "call_semantic_stage", spy_call)

    with monkeypatch.context() as patch:
        patch.setitem(migration.EXECUTION_V3, "repair", "replacement-v1")
        stop_after_retry(patch)
        task, _ = run(env)

    assert len(seen) == 1
    assert migration.EXECUTION_V3["repair"] == "obligation-patch-v1"
    task, audit = resume(env, task)
    assert audit is not None, task
    assert task["stage"] == "staged_candidate"
    assert len(seen) == 2

    first, second_payload = seen
    assert "correction" not in first
    assert "correction" not in second_payload
    assert len(recorded_inv) == 2
    assert recorded_inv[0]["execution"] == recorded_inv[1]["execution"]
    assert recorded_inv[0]["execution"] is not None
    assert recorded_inv[0]["system_prompt"] == _LEGACY_PROMPTS["inventory"]
    assert recorded_inv[1]["system_prompt"] == _LEGACY_PROMPTS["inventory"]

    with Session(client.app.state.engine) as db:
        row_task = db.get(ZoneAMigrationTask, task["task_id"])
        assert (
            json.loads(row_task.batches[0].anchor_json)["_execution"]["repair"] == "replacement-v1"
        )
        rows = db.scalars(
            select(ZoneAMigrationCall)
            .filter_by(task_id=task["task_id"], stage="inventory_w1", model_name=MODELS[1])
            .order_by(ZoneAMigrationCall.created_at)
        ).all()
        assert len(rows) == 2
        assert rows[0].request_sha256 == rows[1].request_sha256


@pytest.mark.parametrize("copies", [2, 3])
def test_repair_retry_emits_correction_instruction_for_patch_duplicate_question(
    env, monkeypatch, copies
):
    seen = []

    def transform(stage, model, payload, answer):
        if stage == "repair":
            seen.append(payload)
            if len(seen) == 1:
                sid = answer["patches"][0]["source_id"]
                rows = next(s["rows"] for s in payload["sources"] if s["id"] == sid)
                answer["patches"][0]["add_questions"] = [
                    dict(
                        category="condition",
                        question="Which rule applies?",
                        impact="Scope",
                        left_line=rows[0][0],
                        right_line=rows[-1][0],
                    )
                ] * copies

    with monkeypatch.context() as patch:
        stop_after_retry(patch)
        task, _ = mixed(
            env,
            "PASS",
            text="# Alpha\na2\n# Beta\nb2\n# Gamma\nc2\n# Delta\nd2",
            transform=transform,
        )

    assert len(seen) == 1
    task, audit = resume(env, task)
    assert audit is not None, task
    assert len(seen) == 2
    assert "correction_instruction" not in seen[0]
    assert seen[1]["correction"]["failure_code"] == "patch_duplicate_question"
    assert "duplicate questions" in seen[1]["correction_instruction"]


@pytest.mark.parametrize("stop_path", ["L", "R"])
def test_inventory_correction_overflow_splits_and_replays_after_interruption(
    env, monkeypatch, stop_path
):
    from semantica_agent.modules.documents.checkpoints import Checkpoints, Superseded
    from semantica_agent.modules.documents.migrator import DualModelCallError

    client, _, gateway = env
    second(client)
    seen_paths = []
    original_request = migration._request
    original_call = gateway.call_semantic_stage
    original_send = Checkpoints._send
    interrupted = False

    def overflow_corrected(model, kind, payload, **kwargs):
        if (
            kind == "inventory"
            and model.model == MODELS[1]
            and "correction" in payload
            and len(payload["sources"]) == 4
        ):
            raise DualModelCallError(
                stage=kwargs.get("stage") or "inventory",
                code="MODEL_WINDOW_EXCEEDED",
                message="corrected inventory exceeds window",
            )
        return original_request(model, kind, payload, **kwargs)

    def interrupt_split(self, session, task, number, stage, role, model, digest, reservation=None):
        nonlocal interrupted
        if (
            stage == "inventory_w1"
            and model == MODELS[1]
            and reservation
            and reservation.get("path") == stop_path
            and not interrupted
        ):
            interrupted = True
            raise Superseded
        return original_send(
            self, session, task, number, stage, role, model, digest, reservation=reservation
        )

    def spy_call(*, stage, model, payload, **kwargs):
        execution = kwargs.get("execution") or {}
        path = execution.get("path", "")
        if stage == "inventory_w1" and model == MODELS[1]:
            seen_paths.append(path)
        answer = original_call(stage=stage, model=model, payload=payload, **kwargs)
        if stage == "inventory_w1" and model == MODELS[1] and path == "":
            answer["inventories"][0]["obligations"][0]["value_or_operator"] = "NOT_IN_SOURCE"
        return answer

    monkeypatch.setattr(migration, "_request", overflow_corrected)
    monkeypatch.setattr(Checkpoints, "_send", interrupt_split)
    monkeypatch.setattr(gateway, "call_semantic_stage", spy_call)

    task, audit = run(env, "# Alpha\n# Beta\n# Gamma\n# Delta")
    assert audit is None
    assert interrupted
    assert seen_paths == ([""] if stop_path == "L" else ["", "L"])

    task, audit = resume(env, task)
    assert audit is not None, task
    assert task["stage"] == "staged_candidate"
    assert seen_paths == ["", "L", "R"]
