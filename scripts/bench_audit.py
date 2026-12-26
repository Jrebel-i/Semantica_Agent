"""Run with PYTHONPATH=backend/src against either checkout. No gateway or database."""

import argparse
from types import SimpleNamespace

from bench_common import measure
from semantica_agent.semantic_audit.binding import SemanticClaimView, validate_semantic_binding
from semantica_agent.semantic_audit.contracts import ObligationItem
from semantica_agent.semantic_audit.planning import CapacityExceeded, pack_units
from semantica_agent.semantic_audit.public_text import contains_sql_predicate_or_expression
from semantica_agent.semantic_audit.wire import (
    EvidenceIndex,
    InventoryWireV3,
    ResolvedEvidence,
    canonical_bytes,
    materialize_inventory_v3,
    restore_inventory_evidence,
)


def bind(size, symbolic=False, changed=False):
    rows = [f"金额{i}>=下限{i}" if symbolic else f"金额{i}>={i}" for i in range(size)]
    text = "；".join(rows)
    evidence = ResolvedEvidence("s", "p", 1, 1, None, None, text)
    obligation = ObligationItem(id="o", kind="FACT", polarity="REQUIRED", source_span=text)
    claims = [
        SemanticClaimView("boundary", "；".join(rows[i : i + 64])) for i in range(0, size, 64)
    ]
    if symbolic:
        claims = [
            SemanticClaimView("boundary", c.assertion.replace("金额", "总金额")) for c in claims
        ]
    if changed:
        claims[-1] = SemanticClaimView("boundary", claims[-1].assertion.replace("金额", "数量"))

    def check():
        errors = validate_semantic_binding(obligation, claims, evidence)
        assert bool(errors) == changed, errors
        return [e.model_dump() for e in errors]

    return check


def replay(size, repeated=False, materialize=False, fragmented=False):
    prefix = "票" * 256 if fragmented else ""
    lines = tuple(
        dict(line_no=n, text="已出票" if repeated else f"{prefix}金额>={n}")
        for n in range(1, size + 1)
    )
    span = SimpleNamespace(
        source_id="s",
        section_id="p",
        start_line=1,
        end_line=size,
        start_offset=None,
        end_offset=None,
        lines=lines,
        text="\n".join(r["text"] for r in lines),
    )
    obligations = [
        dict(
            kind="FACT",
            polarity="REQUIRED",
            evidence=dict(ref=f"e{2 * n}") if fragmented else dict(lines=n),
        )
        for n in range(size, max(0, size - 128), -1)
    ]
    wire = InventoryWireV3(inventories=[dict(source_id="s", obligations=obligations)])
    frozen = EvidenceIndex([span])
    args = dict(role="v", expected_source_ids=("s",))
    receipt = materialize_inventory_v3(wire, sources=frozen, **args)

    def create():
        index = EvidenceIndex([span])
        response = materialize_inventory_v3(wire, sources=index, **args)
        return [index.payload("s"), response.model_dump()]

    def restore():
        index = EvidenceIndex([span])
        restore_inventory_evidence(receipt, sources=index, **args)
        assert index.obligation_evidence == frozen.obligation_evidence
        return [(k, index.pointer(v)) for k, v in index.obligation_evidence.items()]

    return create if materialize else restore


def partition(size):
    def check(group):
        if sum(group) > 32:
            raise CapacityExceeded
        return group

    weights = [1 + n % 9 for n in range(size)]
    return lambda: pack_units(weights, max_units=16, build_group=check)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--size", type=int, nargs="+", default=[1, 64, 1024])
    args = parser.parse_args()
    if min(args.size) < 1 or args.repeat < 1:
        parser.error("size and repeat must be positive")
    for n in args.size:
        table = "| 订单 | 已出票 |\n" * n
        for name, run in (
            ("numeric", bind(n)),
            ("numeric_drift", bind(n, changed=True)),
            ("symbolic", bind(n, True)),
            ("materialize", replay(n, materialize=True)),
            ("restore", replay(n)),
            ("restore_repeated", replay(n, True)),
            ("restore_fragments", replay(n, fragmented=True)),
            ("pack", partition(n)),
            ("markdown", lambda text=table: contains_sql_predicate_or_expression(text)),
        ):
            # Average short operations within each sample to limit clock and scheduler noise.
            batch = max(1, (4096 if name == "pack" else 64) // n)
            measure(
                f"audit_{name}_{n}", run, samples=args.repeat, batch=batch, result=canonical_bytes
            )
