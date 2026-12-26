"""S04/S16 #85. Exercise both stages' public audit functions on varying receipts."""

from dataclasses import replace
from itertools import combinations, pairwise, product
from typing import get_args

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from test_semantic_wire_v3 import frozen_source

from semantica_agent.modules.distillation.semantic_wire import Stage2EvidenceIndex
from semantica_agent.modules.documents.semantic_spans import SpanUnit
from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import (
    AuditDefect,
    ObligationItem,
    PhysicalEvidenceItem,
    SemanticAuditResponse,
    SourceObligationInventory,
    SubstantiveDefectCode,
)
from semantica_agent.semantic_audit.coverage import index_sources
from semantica_agent.semantic_audit.diagnostics import (
    classify_validation_error,
    extract_usage_metrics,
    is_repair_correction_code,
)
from semantica_agent.semantic_audit.grounding import (
    extract_numeric_facts,
    physical_identifiers,
    validate_public_content,
)
from semantica_agent.semantic_audit.planning import (
    Calibration,
    Capacity,
    CapacityExceeded,
    SourceInterval,
    bisect_codepoint_range,
    estimate_stage,
    pack_units,
    prediction_fits,
    verify_subdivision_disjoint,
)
from semantica_agent.semantic_audit.policy import evaluate_quorum
from semantica_agent.semantic_audit.public_text import contains_sql_predicate_or_expression
from semantica_agent.semantic_audit.quarantine import (
    HARD_BLOCKER_CODES,
    spans_overlap,
    stage1_entry_quarantinable,
    stage2_reason_quarantinable,
    valid_span,
)
from semantica_agent.semantic_audit.wire import (
    AuditWireV3,
    EvidenceIndex,
    EvidencePointer,
    IndexedPointer,
    InventoryWireV3,
    ResolvedEvidence,
    Verdict,
    materialize_audit_v3,
    materialize_inventory_v3,
    restore_inventory_evidence,
)


@settings(derandomize=True)
@given(st.integers(0, 4096), st.integers(128, 32768))
def test_subdivision_requires_a_known_and_exact_parent_range(start, length):
    parent = SourceInterval("p", 1, 1, start, start + length)
    left, right = (
        SourceInterval(key, 1, 1, a, b)
        for key, (a, b) in zip("lr", bisect_codepoint_range(start, start + length), strict=True)
    )
    verify_subdivision_disjoint([parent], [left], [right])
    for invalid in (None, parent.end_offset - 1, parent.end_offset + 1):
        owner = (
            SourceInterval("p", 1, 1) if invalid is None else replace(parent, end_offset=invalid)
        )
        with pytest.raises(ValueError, match="INVALID_SUBDIVISION"):
            verify_subdivision_disjoint([owner], [left], [right])


def test_group_subdivision_requires_distinct_sources_and_valid_coordinates():
    # Distinct documents can share line numbers. Equality alone admits True as line 1.
    a, b, c = (SourceInterval(key, 1, 1) for key in "abc")
    verify_subdivision_disjoint([a, b, c], [a, b], [c])
    for first in (replace(a, start_line=True), replace(a, end_line=0), replace(a, start_offset=0)):
        with pytest.raises(ValueError, match="INVALID_SUBDIVISION"):
            verify_subdivision_disjoint([first, b], [first], [b])
    with pytest.raises(ValueError, match="INVALID_SUBDIVISION"):
        verify_subdivision_disjoint([a, a, c], [a, a], [c])
    with pytest.raises(ValueError, match="INVALID_SUBDIVISION"):
        verify_subdivision_disjoint([a, b], [replace(a, start_line=True)], [b])


def test_subdivision_matches_concatenation_for_every_order_of_six_endpoints():
    # Map closed lines [i,j] to [i-1,j). Ranking the six endpoints preserves order
    # and equality, so every possible shared boundary, gap and overlap is represented.
    ranges = [tuple(range(i, j)) for i in range(5) for j in range(i + 1, 6)]
    for parent, left, right in product(ranges, repeat=3):
        rows = [
            (key, seq[0], seq[-1] + 1)
            for key, seq in zip("plr", (parent, left, right), strict=True)
        ]
        for spans in (
            [SourceInterval(k, a + 1, b) for k, a, b in rows],
            [SourceInterval(k, 1, 1, a, b) for k, a, b in rows],
        ):
            try:
                verify_subdivision_disjoint(*([s] for s in spans))
            except ValueError as exc:
                assert str(exc) == "INVALID_SUBDIVISION" and left + right != parent
            else:
                assert left + right == parent


@settings(derandomize=True)
@given(st.lists(st.integers(1, 15), max_size=30), st.integers(1, 12))
def test_pack_preserves_order_and_never_rebuilds_singleton(weights, limit):
    # 9b0cc66. Oversized indivisible units have one prediction and one fallback.
    checked = set()

    def build(group):
        assert tuple(group) not in checked
        checked.add(tuple(group))
        if sum(weights[i] for i in group) > 10:
            raise CapacityExceeded
        return group

    ids = list(range(len(weights)))
    groups = pack_units(ids, max_units=limit, build_group=build, build_singleton=lambda i: [i])
    assert [i for group in groups for i in group] == ids
    for group in groups:
        assert 1 <= len(group) <= limit
        assert len(group) == 1 or sum(weights[i] for i in group) <= 10
    for group, following in pairwise(groups):
        assert len(group) == limit or sum(weights[i] for i in (*group, following[0])) > 10


def test_each_output_limit_is_independent_at_the_calibration_threshold():
    # 29fc30a, 9b0cc66. The 20th complete sample switches both prediction and admission.
    families = [
        f"stage{s}_{t}" for s in (1, 2) for t in ("extract", "inventory", "audit", "repair")
    ]
    for family, (count, reserve) in product([*families, "cross_piece_audit"], ((19, 41), (20, 73))):
        calibration = Calibration(reasoning_reserve_tokens=73, sample_count=count)
        p = estimate_stage(family, sources=2, reasoning_reserve=41, calibration=calibration)
        assert p.wire_bytes == 2048 + 2 * p.content_bytes + 4 * reserve
        for visible, content, wire in product((-1, 0, 1), repeat=3):
            limits = Capacity(
                4096,
                p.visible_tokens + reserve + visible,
                p.content_bytes + content,
                p.wire_bytes + wire,
                41,
            )
            assert prediction_fits(p, limits, calibration=calibration) is (
                min(visible, content, wire) >= 0
            )


def test_schema_diagnostic_paths_are_closed_under_truncation():
    # 2f85732, cbaa7b1. Only whole schema field names may reach a correction prompt.
    for blank in (" ", "\t", "\u3000"):
        item = dict(
            kind="FACT", polarity="NEUTRAL", evidence=dict(lines=1), value_or_operator=blank
        )
        row = dict(obligation_id=blank, disposition="MISSING")
        for schema, payload in (
            (InventoryWireV3, dict(inventories=[dict(source_id="s", obligations=[item])])),
            (AuditWireV3, dict(verdicts=[dict(source_id="s", verdict="PASS", dispositions=[row])])),
        ):
            with pytest.raises(ValueError) as error:
                schema(**payload)
            code = classify_validation_error(error.value)
            assert code.startswith("schema:string_pattern_mismatch:") and len(code) <= 64
            assert is_repair_correction_code(code), code
            assert not is_repair_correction_code(code + ".untrusted")


def test_usage_prefers_valid_nonnegative_nested_counts():
    for nested, flat in product([None, True, -1, 0, 5, 7.5, "1"], repeat=2):
        usage = dict(reasoning_tokens=flat, completion_tokens_details=dict(reasoning_tokens=nested))
        expected = [v for v in (nested, flat) if type(v) is int and v >= 0]
        assert extract_usage_metrics(usage, finish_reason="unknown") == (
            {"reasoning_tokens": expected[0]} if expected else {}
        )


def test_all_required_partitions_each_source_by_the_strongest_defect():
    # 3bca982, 8d642f6. A failed source cannot suppress another source's repair.
    states = [None, *get_args(Verdict)]
    inventory = SourceObligationInventory(source_id="s", obligations=[])
    defect = AuditDefect(code="SCOPE_DRIFT", severity="SUBSTANTIVE")
    presence = product((False, True), repeat=2)
    for a, b, present, origin in product(states, states, presence, (None, "deterministic", 0, 1)):
        votes = {}
        for role, vote in enumerate((a, b)):
            rows = [dict(source_id="t", verdict="FAIL_REPAIRABLE")]
            if vote:
                rows.append(
                    dict(source_id="s", verdict=vote, defects=[defect] if origin == role else [])
                )
            votes[role] = SemanticAuditResponse(verdicts=rows)
        result = evaluate_quorum(
            ["s", "t"],
            votes,
            required_verifiers=(0, 1),
            inventories_by_verifier={r: [inventory] for r, exists in enumerate(present) if exists},
            deterministic_defects_by_source={"s": [defect]} if origin == "deterministic" else {},
        )
        blocked = present[0] != present[1] or bool({a, b} & {None, "FAIL_BLOCKING", "INCOMPLETE"})
        repair = not blocked and (origin is not None or "FAIL_REPAIRABLE" in (a, b))
        assert result.blocking_source_ids == ({"s"} if blocked else set())
        assert result.repairable_source_ids == ({"s", "t"} if repair else {"t"})
        assert result.accepted_source_ids == (set() if repair or blocked else {"s"})


def test_source_index_is_independent_of_order_and_single_pass_allowlists():
    keys = ("s", "t", "u")
    expected = {k: SourceObligationInventory(source_id=k, obligations=[]) for k in keys}
    for order in product(keys, repeat=len(keys)):
        rows = [expected[k] for k in order]
        if len(set(order)) == len(keys):
            assert index_sources(iter(rows), iter(keys)) == expected
            assert index_sources(rows[:-1], iter(keys), complete=False) == {
                k: expected[k] for k in order[:-1]
            }
        else:
            with pytest.raises(ValueError):
                index_sources(rows, iter(keys))
            with pytest.raises(ValueError):
                index_sources([rows[0]], iter(order), complete=False)


def test_inventory_replay_requires_owned_sources_even_without_obligations():
    source = frozen_source("已出票")
    key = source["id"]
    item = dict(kind="FACT", polarity="REQUIRED", evidence=dict(lines=7))
    for obligations in ([], [item]):
        index = Stage2EvidenceIndex([source])
        wire = InventoryWireV3(inventories=[dict(source_id=key, obligations=obligations)])
        with pytest.raises(ValueError, match="来源缺失、重复或越界"):
            materialize_inventory_v3(wire, role="v", sources=index, expected_source_ids=[key, key])
        assert not index.obligation_evidence
        args = dict(role="v", expected_source_ids=(key,))
        receipt = materialize_inventory_v3(wire, sources=index, **args)
        with pytest.raises(ValueError, match="UNKNOWN_SOURCE"):
            restore_inventory_evidence(receipt, sources=EvidenceIndex([]), **args)


@settings(derandomize=True, max_examples=60)
@given(st.lists(st.integers(7, 10), min_size=1, max_size=16), st.integers(1, 9999))
def test_replay_recovers_repeated_lines_and_literal_aliases_atomically(lines, value):
    # 6047d5e, a642fc3, 7086768. Equal text can have distinct anchors and multiplicities.
    source = frozen_source("\n".join([f"金额 >= {value}"] * 4))
    key = source["id"]
    index, replay = Stage2EvidenceIndex([source]), Stage2EvidenceIndex([source])
    args = dict(role="v", expected_source_ids=(key,))
    items = [
        dict(
            kind="FACT" if i % 2 else "CONDITION",
            polarity="REQUIRED",
            evidence=dict(lines=line),
            value_ref=f"l{(line - 6) * 2}",
        )
        for i, line in enumerate(lines)
    ]
    wire = InventoryWireV3(inventories=[dict(source_id=key, obligations=items)])
    receipt = materialize_inventory_v3(wire, sources=index, **args)
    wire.inventories[0].obligations[-1].value_ref = "l2" if lines[-1] != 7 else "l4"
    with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
        materialize_inventory_v3(wire, sources=replay, **args)
    assert not replay.obligation_evidence
    for item in wire.inventories[0].obligations:
        item.value_ref = None
        item.value_or_operator = str(value)
    assert materialize_inventory_v3(wire, sources=index, **args) == receipt
    assert [e.start_line for e in index.obligation_evidence.values()] == lines
    restore_inventory_evidence(receipt, sources=replay, **args)
    assert index.obligation_evidence == replay.obligation_evidence
    receipt.inventories[0].obligations[-1].id = "unowned"
    other = Stage2EvidenceIndex([source])
    with pytest.raises(ValueError, match="INVALID_EVIDENCE"):
        restore_inventory_evidence(receipt, sources=other, **args)
    assert not other.obligation_evidence


def test_replay_rejects_gaps_reversal_and_duplicate_occurrences():
    source = frozen_source("金额 >= 1\n金额 >= 1")
    key = source["id"]
    # Each (line, kind) has its own ordinal prefix, even when the text is identical.
    streams = ((7, "FACT"), (8, "FACT"), (7, "CONDITION"))
    symbols = list(product(streams, range(3)))
    items = [
        dict(kind=kind, polarity="REQUIRED", evidence=dict(lines=line))
        for (line, kind), _ in symbols
    ]
    args = dict(role="v", expected_source_ids=(key,))
    wire = InventoryWireV3(inventories=[dict(source_id=key, obligations=items)])
    index = Stage2EvidenceIndex([source])
    receipt = materialize_inventory_v3(wire, sources=index, **args)
    row = receipt.inventories[0]
    by_symbol = dict(zip(symbols, row.obligations, strict=True))
    replay = Stage2EvidenceIndex([source])
    materialize_inventory_v3(wire, sources=replay, role="prior", expected_source_ids=(key,))
    for length, prior in product(range(4), ({}, replay.obligation_evidence.copy())):
        for order in product(symbols, repeat=length):
            replay.obligation_evidence = prior.copy()
            row.obligations = [by_symbol[s] for s in order]
            projections = ([n for a, n in order if a == stream] for stream in streams)
            if all(seq == list(range(len(seq))) for seq in projections):
                restore_inventory_evidence(receipt, sources=replay, **args)
                ids = [("v", key, item.id) for item in row.obligations]
                expected = {i: index.obligation_evidence[i] for i in ids}
                assert replay.obligation_evidence == prior | expected, order
            else:
                with pytest.raises(ValueError, match="INVALID_EVIDENCE"):
                    restore_inventory_evidence(receipt, sources=replay, **args)
                assert replay.obligation_evidence == prior, order


@settings(derandomize=True, max_examples=36)
@given(st.integers(1, 128), st.sampled_from(("m", "r")))
def test_defects_bind_to_their_own_obligations_in_either_alias_namespace(count, prefix):
    # 5c02222, 6047d5e, a642fc3. Dispositions and defects can arrive in different orders.
    source = frozen_source("已出票")
    key = source["id"]
    index = Stage2EvidenceIndex([source])
    item = dict(kind="FACT", polarity="REQUIRED", evidence=dict(lines=7))
    inventory = InventoryWireV3(inventories=[dict(source_id=key, obligations=[item] * count)])
    receipt = materialize_inventory_v3(
        inventory, sources=index, role="v", expected_source_ids=iter([key])
    )
    ids = range(1, count + 1)
    aliases = {f"{prefix}{i}": f"claim-{i}" for i in ids}
    rows = [
        dict(obligation_id=f"o{i}", disposition="DISTORTED", claim_ids=[f"{prefix}{i}"])
        for i in reversed(ids)
    ]
    defects = [dict(code="SCOPE_DRIFT", obligation_id=f"o{i}") for i in ids]
    vote = dict(source_id=key, verdict="FAIL_REPAIRABLE", dispositions=rows, defects=defects)
    wire = AuditWireV3(verdicts=[vote])
    args = dict(
        role="v",
        sources=index,
        inventories={key: receipt.inventories[0]},
        claim_aliases={key: aliases},
    )
    materialize_audit_v3(wire, **args)
    prior = index.bindings.copy()
    for i, binding, obligation in zip(ids, prior, receipt.inventories[0].obligations, strict=True):
        assert binding.obligation_id == obligation.id and binding.claim_ids == (f"claim-{i}",)
        assert binding.evidence == index.obligation_evidence["v", key, obligation.id]
    wire.verdicts[0].defects[-1].obligation_id = f"o{count + 1}"
    with pytest.raises(ValueError, match="UNKNOWN_ALIAS"):
        materialize_audit_v3(wire, **args)
    assert index.bindings == prior


def test_quarantine_accepts_only_local_nonblocking_mixtures_at_both_stages():
    # 025ec87. An otherwise recoverable finding cannot mask a blocker or foreign source.
    codes = get_args(SubstantiveDefectCode)
    for a, b in product(codes, [*codes, *HARD_BLOCKER_CODES, "", "unknown"]):
        allowed = a != "PHYSICAL_LEAK" and b in codes and b != "PHYSICAL_LEAK"
        entry = dict(source_id="s", code=a, findings=[dict(source_id="s", code=b)])
        assert stage1_entry_quarantinable(entry) is allowed
        for prefix in ("核验未通过", "修复未通过"):
            assert stage2_reason_quarantinable(f"{prefix} · {a}, {b}") is allowed
        entry["findings"][0]["source_id"] = "t"
        assert not stage1_entry_quarantinable(entry)


def test_frozen_sources_and_evidence_reject_equal_noninteger_coordinates():
    # True and 1.0 compare and hash like line 1. Neither can own a frozen line.
    text = "票" * 253 + ">=10"
    row = dict(line_no=1, text=text, start_offset=0, end_offset=len(text))
    span = SpanUnit("s", "p", 1, 1, 0, len(text), text, (row,))
    index = EvidenceIndex([span])
    # The operator fits the first fragment. The number straddles both fragments.
    index.payload("s")["literals"][0][-1] = "changed"
    for pointer in (EvidencePointer(lines=1), IndexedPointer(ref="e1"), IndexedPointer(ref="e2")):
        evidence = index.resolve("s", pointer)
        assert index.contains("s", evidence)
        for ref, start, end in (("l1", 253, 255), ("l2", 255, 257)):
            if evidence.start_offset <= start and end <= evidence.end_offset:
                assert index.resolve_literal("s", ref, evidence) == text[start:end]
            else:
                with pytest.raises(ValueError, match="UNGROUNDED_LITERAL"):
                    index.resolve_literal("s", ref, evidence)
        for field in ("start_line", "end_line", "start_offset", "end_offset"):
            value = getattr(evidence, field)
            for bad in [bool(value), float(value)] if value <= 1 else [float(value)]:
                assert not index.contains("s", replace(evidence, **{field: bad}))
    for field, value in (("start_line", True), ("end_line", 1.0), ("start_offset", False)):
        with pytest.raises(ValueError, match="INVALID_SOURCE|INVALID_FRAGMENT"):
            EvidenceIndex([replace(span, **{field: value})])
    for field, value in (("line_no", True), ("start_offset", False), ("end_offset", 257.0)):
        with pytest.raises(ValueError, match="INVALID_SOURCE|INVALID_FRAGMENT"):
            EvidenceIndex([replace(span, lines=({**row, field: value},))])


def test_fragment_ranges_are_half_open_and_verbatim_evidence_is_bounded():
    # 8c5005d, 52c023c. Source offsets count Unicode codepoints.
    for width, start in product((256, 257, 512, 513, 4097, 32768, 32769), (0, 17)):
        text = "票🧾" * (width // 2) + "票" * (width % 2)
        source = frozen_source(text, offset=start)
        key = source["id"]
        index = Stage2EvidenceIndex([source])
        spans = [
            dict(section_id="s", start_line=n, end_line=n, start_offset=a, end_offset=b)
            for _, n, a, b in index.payload(key).get("refs", [])
        ]
        assert len(spans) == ((width + 255) // 256 if width > 256 else 0)
        for i, span in enumerate(spans):
            assert valid_span(span)
            assert (span["start_offset"], span["end_offset"]) == (
                start + 256 * i,
                start + min(256 * (i + 1), width),
            )
        for a, b in product(spans, repeat=2):
            assert spans_overlap(a, b) == (a == b)
        if spans:
            args = dict(role="v", expected_source_ids=(key,))
            items = [
                dict(kind="FACT", polarity="REQUIRED", evidence=dict(ref=f"e{i}"))
                for i in (len(spans), 1)
            ]
            wire = InventoryWireV3(inventories=[dict(source_id=key, obligations=items)])
            receipt = materialize_inventory_v3(wire, sources=index, **args)
            replay = Stage2EvidenceIndex([source])
            restore_inventory_evidence(receipt, sources=replay, **args)
            assert replay.obligation_evidence == index.obligation_evidence
        obligation = dict(id="o", kind="FACT", polarity="REQUIRED", source_span=text)
        if width <= 32768:
            assert ObligationItem(**obligation).source_span == text
        else:
            with pytest.raises(ValueError):
                ObligationItem(**obligation)


def _defects(original, candidate, *, kind="FACT", claim_type="boundary", **kwargs):
    obligation = ObligationItem(id="o", kind=kind, polarity="REQUIRED", source_span=original)
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
    claim = SemanticClaimView(claim_type, candidate, **kwargs)
    return [d.code for d in validate_semantic_binding(obligation, [claim], evidence)]


@settings(derandomize=True, max_examples=64)
@given(st.integers(0, 9999), st.sampled_from(("不低于", "大于或等于", "至少", "≥")))
def test_equivalent_bounds_preserve_subject_polarity_and_direction(value, op):
    # 88aebe3. An equal bag of numbers is insufficient when the subjects are swapped.
    original = f"金额>={value}；数量>={value + 1}"
    equivalent = f"数量>={value + 1}；金额{op}+{value}"
    assert not _defects(original, equivalent)
    assert _defects(original, equivalent.replace("金额", "重量")) == ["FORMULA_OR_UNIT_DRIFT"]
    assert _defects(original, equivalent.replace(op, "<")) == ["FORMULA_OR_UNIT_DRIFT"]
    assert _defects(original, original, exceptions=(original,)) == ["NEGATION_INVERSION"]


def test_equal_thresholds_require_both_local_and_joint_subject_coverage():
    # 88aebe3. Equal thresholds do not allow one subject to replace another.
    terms = ("应收金额>=10", "应付金额>=10", "退款金额>=10")
    original = "；".join(terms)
    obligation = ObligationItem(id="o", kind="FACT", polarity="REQUIRED", source_span=original)
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, original)
    groups = [(t,) for t in terms] + list(combinations(terms, 2))
    for a, b in product(groups, repeat=2):
        claims = [SemanticClaimView("boundary", "；".join(group)) for group in (a, b)]
        expected = [] if set(a + b) == set(terms) else ["FORMULA_OR_UNIT_DRIFT"]
        for linked in (claims, claims[:1]):
            defects = validate_semantic_binding(obligation, linked, evidence, related_claims=claims)
            assert [d.code for d in defects] == expected, (a, b, linked)

    # A related claim cannot cover an unrelated local assertion on its own.
    claims = [SemanticClaimView("boundary", text) for text in ("数量>=10", original)]
    defects = validate_semantic_binding(obligation, claims[:1], evidence, related_claims=claims)
    assert [d.code for d in defects] == ["FORMULA_OR_UNIT_DRIFT"]


@settings(derandomize=True, max_examples=20)
@given(st.integers(1, 30))
def test_reference_binding_keeps_nested_destinations_per_label(depth):
    path = "a" + "(" * depth + "原" + ")" * depth + ".md"
    original = f"详见[甲]({path})和[乙](b.md)"
    args = dict(kind="REFERENCE", claim_type="reference")
    assert not _defects(original, f"[乙](b.md)和[甲]({path})", **args)
    assert _defects(original, f"[甲](b.md)和[乙]({path})", **args) == ["MISSING_OBLIGATION"]


def test_reference_only_covers_neutral_descriptions_and_real_references():
    # 2d80af6. A reference cannot stand in for a condition, exclusion, or required fact.
    text = "详见附录甲"
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, text)
    claim = SemanticClaimView("reference", text)
    for kind, polarity in product(
        ("FACT", "REFERENCE", "CONDITION"), ("NEUTRAL", "REQUIRED", "EXCLUDED")
    ):
        item = ObligationItem(id="o", kind=kind, polarity=polarity, source_span=text)
        rejected = (
            kind == "CONDITION"
            or polarity == "EXCLUDED"
            or (kind == "FACT" and polarity == "REQUIRED")
        )
        assert bool(validate_semantic_binding(item, [claim], evidence)) is rejected


@settings(derandomize=True, max_examples=48)
@given(st.integers(1, 12), st.integers(1, 28), st.integers(1, 9999))
def test_calendar_dates_and_metric_codes_are_not_quantities(month, day, value):
    # 40b171e, 2d80af6. Keep date and metric identities independent from numeric facts.
    date = f"2026/{month}/{day}"
    code = f"AIR-ORDER-{value}"
    assert not extract_numeric_facts(f"{date} {code}")
    assert not contains_sql_predicate_or_expression(f"{code} {date}")
    assert not _defects(date, f"2026-{month:02d}-{day:02d}")
    assert _defects(date, f"2025-{month:02d}-{day:02d}") == ["FORMULA_OR_UNIT_DRIFT"]


@settings(derandomize=True, max_examples=36)
@given(st.integers(1, 20), st.integers(1, 12), st.sampled_from(("a | b", "x - .5", "SUM(x)")))
def test_markdown_separators_do_not_mask_inline_expressions(height, width, expression):
    # 40b171e. Table separators are text while code spans retain their own operators.
    table = "| 订单 | 已出票 |\n" * height
    assert not contains_sql_predicate_or_expression(table)
    ticks = "`" * width
    assert contains_sql_predicate_or_expression(f"{table}| 含义 | {ticks}{expression}{ticks} |")


@settings(derandomize=True, max_examples=32)
@given(st.integers(1, 9999))
def test_grounded_physical_terms_and_source_paths_have_distinct_boundaries(suffix):
    # 385377d, cdaaea9. Formula columns survive even when source tables are absent.
    name = f"amount_{suffix}"
    formula = f"SUM({name})"
    item = PhysicalEvidenceItem(candidate_id="c", formula=formula, formula_span=formula)
    assert physical_identifiers(item) == {name}
    assert validate_public_content([formula], restricted_identifiers=[name]) == []
    for path in ("a_zone/", "zone-a%2F", "file:///", "https://", "doc_", "\x00"):
        assert validate_public_content({"rules": [formula, path + name]}) == ["PHYSICAL_LEAK"]
