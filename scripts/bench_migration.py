"""Run from backend with PYTHONPATH=src:tests. Uses the offline Wave F model fixture."""

import argparse
from functools import partial
from hashlib import sha256

from bench_common import measure
from semantica_agent.modules.distillation.semantic_reduce import reduce_rules_v2
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.semantic_migration import plan_digest_v3
from semantica_agent.modules.operations.model_policy import (
    ModelSpec,
    ResolvedModelPolicy,
)
from semantica_agent.request_budget import ModelBudget
from test_wave_f_reduce_and_preview import Journal, rule


def benchmark(size, variants, repeat):
    sources = {
        f"doc-{i}": [rule(i, statement_type="formula", formula=f"SUM(amount_{i % variants})")]
        for i in range(size)
    }
    expected = dict.fromkeys(sources, "规则存在冲突，需回读双方原文") if variants > 1 else {}
    journal = None

    def prepare():
        nonlocal journal
        journal = Journal()

    def validate(value):
        representatives, blocked = value
        if len(representatives) != size:
            raise AssertionError("Missing rules")
        if blocked != expected or bool(journal.requests) != (variants < size):
            raise AssertionError("Unexpected conflict reason or model calls")
        return [
            {k: v.model_dump() for k, v in representatives.items()},
            blocked,
            journal.requests,
        ]

    measure(
        f"stage2/reduce/{size}/formulas/{variants}",
        lambda: reduce_rules_v2(sources, journal=journal),
        samples=repeat,
        prepare=prepare,
        result=validate,
    )


def plans(repeat):
    """Each plan has its own document. The warm-up includes the initial schema calculation."""
    window = ModelBudget(window=64000, output=8000, margin=500, audit_output=4000)
    primary, *verifiers = [
        ModelSpec(role, role, window, False, 1_000_000)
        for role in ("primary", "verifier_1", "verifier_2")
    ]
    policy = ResolvedModelPolicy(
        "https://fixture.invalid",
        1,
        "",
        primary,
        tuple(verifiers),
        2,
        "semantic_v2",
        "offline",
    )
    inventory = []
    for i in range(40):
        text = f"销售额按已完成订单汇总，排除测试单。区域{i}"
        piece = Piece([{"line_no": 1, "section_id": "s", "text": text}], [])
        inventory.append((sha256(text.encode()).hexdigest(), piece))

    def identities(protocol):
        return [
            plan_digest_v3(
                policy,
                "v2",
                digest,
                "knowledge_only",
                [piece],
                repair_protocol=protocol,
            )
            for digest, piece in inventory
        ]

    for protocol in ("obligation-patch-v1", "replacement-v1"):
        identifiers = measure(
            f"stage1/plans/{len(inventory)}/{protocol}",
            lambda protocol=protocol: identities(protocol),
            samples=repeat,
        )
        assert len(set(identifiers)) == len(inventory)


def audit_table(size, repeat):
    """Audit one generated and one verified mention per physical data row."""
    from test_cross_doc_migration import _wave4_mention, audit_statements

    rows = [f"| 机票业绩月报 | {i} | 2026-08-19 |" for i in range(1, size + 1)]
    text = "\n".join(["| 看板 | 查询次数 | 最近使用 |", "|---|---|---|", *rows])
    mentions = [_wave4_mention(row, i, scope="来源频次") for i, row in enumerate(rows, 3)]
    result = measure(
        f"stage1/frequency-table/{size}",
        lambda: audit_statements(text, mentions, mentions),
        samples=repeat,
    )
    assert len(result["verified_mentions"]) == size and not result["verification_diffs"]


def navigation(repeat):
    """Replay physical-v1 receipts recorded with 5cfc21b."""
    from semantica_agent.modules.documents import batches
    from test_document_batches import _wave5_plan_args

    def output(result):
        models, (source, pieces, digest), recover = result
        wires = []
        for piece in pieces:
            payload = piece.payload(source)
            for stage, model in zip(("generate", "verify"), models, strict=True):
                if stage == "verify":
                    payload["generated_payload"] = batches.EMPTY
                request = batches.serialize_request(stage, model.name, model.budget, **payload)
                wires.append(request.decode())
        return [
            digest,
            recover,
            [(m.name, m.policy, m.budget.model_dump()) for m in models],
            [piece.anchor() for piece in pieces],
            wires,
        ]

    receipts = {
        "compact": "443d2e3ebd3a09f6767fa5666c0044d5bd80df315061b64df8557e3a5d305bfb",
        "scoped": "c12d0d47728aa95206507fba37aea6ac6492b9248ed21e71d7de429d985ff47d",
        "navigation": "5dc6ca767130b2881b34f068421af85ae41d4fd654a0451613829ce53e60c136",
        "limited": "361b2ad36af9e7c1d68396eeda6f97bdfb8f37c5913b08a36a7b0630c5335b00",
        "overrides": "c9eb899b49313e4abead4027314b5ac71b86499f93aa19072134a5440c87249d",
    }
    scenarios = (
        ("compact", 1, 8000, None),
        ("scoped", 1, 65536, None),
        ("navigation", 12, 65536, None),
        ("limited", 16, 65536, 250),
        ("overrides", 3, 65536, None),
    )
    for label, count, window, limit in scenarios:
        rows = [
            "标题",
            *(f"第{i}组订单的计价规则包含已付款的订单金额" for i in range(2, count + 1)),
        ]
        args = _wave5_plan_args(rows, window=window, limit=limit)
        settings, _, source = args[:3]
        settings.zone_a_navigation_context = label in ("navigation", "limited")
        if label == "navigation":
            source["review_notices"] = [{"code": "NAVIGATION_PREVIEW", "start_line": 1}]
        if label in ("overrides", "limited"):
            settings.zone_a_disable_thinking_models = ("v",)
        if label == "overrides":
            settings.zone_a_model_budgets = settings.platform_model_budgets.copy()
        frozen = receipts[label]
        value = measure(
            f"stage1/physical-replay/{label}",
            partial(batches.migration_plan, *args, frozen, False),
            samples=repeat,
            result=output,
        )
        if value[0] != frozen:
            raise AssertionError(f"Receipt changed for {label}")


def expressions(size, repeat):
    """Vary the number of occurrences in one source. Include negative evidence."""
    from semantica_agent.modules.distillation.semantic_verify import (
        _grounded_filter_expression,
        _grounded_formula_expression,
    )

    formula = _grounded_formula_expression
    predicate = _grounded_filter_expression
    for kind, verify, term, clause, expected in (
        ("formula", formula, "SUM(Amt)", "金额按 SUM(Amt) 计算 /*金额*/", True),
        ("filter", predicate, "state=1", "条件按 state=1 计算 /*状态*/", True),
        ("negated", predicate, "state=1", "NOT (/*状态*/ state=1)", False),
    ):
        span = "；".join([clause] * size)
        value = measure(
            f"stage2/expressions/{size}/{kind}",
            partial(verify, term, span),
            batch=max(1, 16 // size),
            samples=repeat,
        )
        if value is not expected:
            raise AssertionError(f"Unexpected grounding result for {kind}")


def evidence(size, repeat):
    """Validate repeated references and harvest identifiers before wire validation."""
    from semantica_agent.modules.distillation.semantic_verify import (
        Stage2EvidenceIndex,
        harvest_wire_physical,
        materialize_stage2_extract_v3,
    )
    from test_evidence_ledger import rule as claim_rule
    from test_semantic_wire_v3 import frozen_source

    for rows in (32, 1024):
        lines = [f"已出票订单第{i}组" for i in range(rows)]
        source = frozen_source("\n".join(lines))
        claim = {"source_id": source["id"], "lines": 7, "rule": claim_rule()}
        offsets = [[(i * 8 + j) % rows for j in range(8)] for i in range(size)]
        claims = [
            dict(claim, source_evidence_refs=[{"lines": 7 + k} for k in group]) for group in offsets
        ]
        result = measure(
            f"stage2/evidence/{size}/references/{rows}",
            partial(materialize_stage2_extract_v3, "有效订单", [source], {"claims": claims}),
            samples=repeat,
            result=lambda value: value.model_dump(),
        )
        spans = [item["source_evidence_spans"] for item in result["core_definitions"]]
        assert spans == [[lines[k] for k in group] for group in offsets]

    source = frozen_source("SUM(amount)\npaid=1")
    index = Stage2EvidenceIndex([source])
    claim = {"source_id": source["id"], "rule": {"formula": "SUM(amount)"}}
    item = {
        "evidence": {"lines": 7},
        "filters": [{"kind": "REQUIRED", "expression": "paid=1", "evidence": {"lines": 8}}],
    }
    for mode, owners in (("known", range(size)), ("unknown", [-1] * size)):
        physical = [dict(item, claim_index=i) for i in owners]
        raw = {"claims": [claim] * size, "physical_evidence": physical}
        names = measure(
            f"stage2/evidence/{size}/harvest/{mode}",
            partial(harvest_wire_physical, raw, sources=index),
            samples=repeat,
            result=sorted,
        )
        assert names == ["amount", "paid"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--size", type=int, nargs="+")
    parser.add_argument("--repeat", type=int, default=3)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--plans-only", action="store_true", help="Stage 1 frozen plan identities")
    mode.add_argument("--tables-only", action="store_true", help="Stage 1 frequency table audit")
    mode.add_argument("--expressions-only", action="store_true", help="Stage 2 evidence grounding")
    mode.add_argument("--navigation-only", action="store_true", help="Stage 1 physical plan replay")
    mode.add_argument(
        "--evidence-only",
        action="store_true",
        help="Stage 2 pointers and raw identifiers",
    )
    args = parser.parse_args()
    if args.size is None:
        args.size = [1, 8, 32, 128] if args.evidence_only else [32, 128, 300]
    if args.evidence_only and max(args.size) > 128:
        parser.error("Stage 2 accepts at most 128 claims per response")
    minimum = 1 if args.expressions_only or args.evidence_only else 2
    if min(args.size) < minimum or args.repeat < 1:
        parser.error(f"Specify sizes >= {minimum} and repeat >= 1")
    if args.plans_only:
        plans(args.repeat)
    elif args.navigation_only:
        navigation(args.repeat)
    elif args.evidence_only:
        for n in args.size:
            evidence(n, args.repeat)
    elif args.tables_only or args.expressions_only:
        run = audit_table if args.tables_only else expressions
        for n in args.size:
            run(n, args.repeat)
    else:
        for n, variants in [(12, 1), (36, 6), *((n, n) for n in args.size)]:
            benchmark(n, variants, args.repeat)
