"""Offline Stage 1 microbenchmarks. Run from backend with PYTHONPATH=src."""

import argparse
from functools import partial
from hashlib import sha256
from itertools import batched

from bench_common import measure
from semantica_agent.modules.documents import semantic_extraction, semantic_repair
from semantica_agent.modules.documents import semantic_wire as wire
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.semantic_spans import group_spans
from semantica_agent.semantic_audit.contracts import QuorumDecision
from semantica_agent.semantic_audit.wire import EvidenceIndex


def components(size, repeat, paired):
    """One defect per claim, with disjoint anchors or overlapping pairs."""
    lines = [
        {"line_no": n, "section_id": f"s{(n - 1) // 128}", "text": f"数量 {n}"}
        for n in range(1, size + 1)
    ]
    spans = group_spans(Piece(lines, []), 1)
    index = EvidenceIndex(spans)
    sources = []
    for span in spans:
        claims = []
        for n in range(span.start_line, span.end_line + 1):
            start = n - 1 if paired and n % 2 == 0 else n
            claims.append(
                wire.WireClaim(
                    term="数量",
                    type="definition",
                    claim=f"数量 {n + 1}",
                    lines=[start, n],
                )
            )
        sources.append(wire.WireSource(source_id=span.source_id, claims=claims))
    original = wire.materialize_extract_v3(
        wire.Stage1ExtractWireV3(sources=sources),
        version_id="v",
        spans=spans,
        evidence=index,
    )
    defects = {
        row.source_id: [
            semantic_extraction.defect("UNSUPPORTED_CLAIM", claim_id=m) for m in row.mention_ids
        ]
        for row in original.source_coverage
    }
    decision = QuorumDecision(
        frozenset(), frozenset(defects), frozenset(), defects, {k: [] for k in defects}
    )
    plan = semantic_repair.build_repair_plan(
        piece_number=1,
        spans=spans,
        extraction=original,
        inventories={},
        votes={},
        decision=decision,
        writable_source_ids=defects,
        evidence=index,
    )
    assert len(plan.targets) == size

    def verify(groups):
        for group, targets in zip(groups, batched(plan.targets, 2 if paired else 1), strict=True):
            assert group.targets == targets and not group.readonly_dependencies
            assert group.writable_records == frozenset().union(*(t.records for t in targets))
        return [group.component_id for group in groups]

    kind = "paired" if paired else "disjoint"
    measure(
        f"stage1/repair/components/{kind}/{size}",
        partial(semantic_repair.repair_components, plan, original, index),
        samples=repeat,
        batch=max(1, 512 // size),
        result=verify,
    )


def duplicates(size, repeat):
    """Stress repeated unresolved records in a materialized receipt, outside model I/O."""
    coverage = semantic_extraction.Stage1SpanCoverage(
        source_id="s", disposition="UNRESOLVED", start_line=1, end_line=1
    )
    records = [{"source_id": "s", "reason": "口径待确认"} for _ in range(size)]
    original = semantic_extraction.Stage1ExtractResponse(
        mentions=[], candidates=[], source_coverage=[coverage], unresolved_items=records
    )
    key = sha256(original.unresolved_items[0].model_dump_json().encode()).hexdigest()

    def verify(items):
        assert list(items) == [key, *(f"{key}:{i}" for i in range(1, size))]
        assert all(a is b for a, b in zip(items.values(), original.unresolved_items, strict=True))
        return list(items)

    measure(
        f"stage1/repair/duplicate-reasons/{size}",
        original.unresolved_index,
        samples=repeat,
        batch=max(1, 512 // size),
        result=verify,
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, nargs="+", default=[1, 16, 128, 2048])
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--duplicate-reasons", action="store_true", help=duplicates.__doc__)
    args = parser.parse_args()
    if min(args.size) < 1 or args.repeat < 1:
        parser.error("Specify positive sizes and repeat count")
    if not args.duplicate_reasons and max(args.size) > 2048:
        parser.error("At most 16 sources with 128 claims each")
    for count in args.size:
        if args.duplicate_reasons:
            duplicates(count, args.repeat)
        else:
            components(count, args.repeat, False)
            if count > 1:
                components(count, args.repeat, True)
