"""Generated public-interface regressions for document migration and synthesis."""

import json
from datetime import timedelta
from itertools import combinations, combinations_with_replacement, permutations, product
from math import gcd
from types import SimpleNamespace
from typing import get_args

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_cross_doc_migration import _wave4_mention, audit_statements, narrative, statement
from test_document_snapshots import kb as kb
from test_semantic_extract import TARGET, batch, claim, source
from test_semantic_reduce import reduce as reduce_v1
from test_semantic_wire_v3 import frozen_source
from test_stage1_obligation_repair import claim as repair_claim
from test_stage1_p04_p05 import policy, sample
from test_stage1_semantic_v2 import Gateway
from test_stage2_semantic_v2 import ScriptedGateway, setup, stage2_request
from test_wave_f_reduce_and_preview import Journal, rule

from semantica_agent.modules.distillation import budget_ledger, semantic_batches, synthesis_records
from semantica_agent.modules.distillation.evidence_identity import classify, semantic_fingerprint
from semantica_agent.modules.distillation.native_plan import Claim, NativePlan
from semantica_agent.modules.distillation.semantic_extract import (
    _independent_rules,
    validate_extract,
)
from semantica_agent.modules.distillation.semantic_reduce import (
    ReduceBudgetError,
    ReducerProtocolError,
    reduce_rules_v2,
)
from semantica_agent.modules.documents import migrator, semantic_migration, semantic_repair
from semantica_agent.modules.documents.batches import Piece
from semantica_agent.modules.documents.semantic_extraction import Stage1ExtractResponse
from semantica_agent.modules.documents.semantic_spans import group_spans, partition, subdivide_spans
from semantica_agent.modules.documents.statements import (
    MarkdownTables,
    exploratory_filter_table_row,
    preserves_qualifiers,
    table_cells,
    table_header_for_row,
    validate_statement_route,
    wave3_exploratory_filter_table_row,
)
from semantica_agent.semantic_audit.contracts import (
    AdvisoryDefectCode,
    RelationKind,
    SubstantiveDefectCode,
)
from semantica_agent.semantic_audit.quarantine import (
    stage1_entry_quarantinable,
    stage2_reason_quarantinable,
)


@pytest.mark.parametrize("legacy", [False, True])
def test_conflicts_and_sent_pairs_partition_each_group_independently_of_input_order(legacy):
    # 385377d / e402ce9 / 52c023c. Each item has a distinct assertion. Only the
    # tiled protocol treats the two sums as equal and isolates different grains.
    rows = [
        rule(i, statement_type="formula", formula=f"SUM({expr})", grain=grain)
        for i, (expr, grain) in enumerate(
            [("a+b", "日"), ("b+a", "日"), ("b-a", "日"), ("b-a", "月")]
        )
    ]
    conflicts = {(0, 2), (1, 2)} | ({(0, 1), (0, 3), (1, 3)} if legacy else set())
    for size in range(2, len(rows) + 1):
        for ids in combinations(range(len(rows)), size):
            pairs = set(combinations(ids, 2))
            blocked_ids = {str(i) for pair in pairs & conflicts for i in pair}
            expected_pairs = sorted(
                sorted(semantic_fingerprint(rows[i]) for i in pair) for pair in pairs - conflicts
            )
            history = []
            for order in (ids, reversed(ids)):
                journal = Journal(legacy=legacy)
                sources = {str(i): [rows[i]] for i in order}
                reps, blocked = reduce_rules_v2(sources, journal=journal)
                assert reps == {semantic_fingerprint(rows[i]): rows[i] for i in ids}
                assert blocked == dict.fromkeys(blocked_ids, "规则存在冲突，需回读双方原文")
                expected = [expected_pairs] * (3 if expected_pairs else 0)
                assert [entry[2]["pairs"] for entry in journal.requests] == expected
                history.append(journal.requests)
            assert history[0] == history[1]


def test_proven_conflict_requires_the_same_branch_and_ignores_column_qualifiers():
    # 5c02222. These intervals all overlap. Changing one endpoint still changes scope.
    branches = (
        {},
        {"conditions": ["境内"]},
        {"exceptions": ["退票"]},
        {"effective_to": "2026-01-01"},
    )
    pairs = (
        (rule(assertion="金额>50"), rule(assertion="金额≤10"), True),
        (rule(assertion="金额>50", conditions=["金额≤10"]), rule(1, conditions=["金额≤10"]), False),
        *(
            (
                rule(statement_type="formula", formula="SUM(t.amount)"),
                rule(1, statement_type="formula", formula=f"{op}({column})"),
                op != "SUM",
            )
            for op, column in product(("SUM", "AVG"), ("amount", "b.Amount"))
        ),
    )
    for legacy, update, (left, right, conflict) in product((True, False), branches, pairs):
        right = right.model_copy(update=update)
        journal = Journal(legacy=legacy)
        _, blocked = reduce_rules_v2({"a": [left], "b": [right]}, journal=journal)
        if conflict and not update:
            assert blocked == dict.fromkeys("ab", "规则存在冲突，需回读双方原文")
            assert not journal.requests
        else:
            assert not blocked and len(journal.requests) == 3


def test_reduce_quorum_requires_unanimity_only_for_collapsing_two_rules():
    # e402ce9. Exhaust the closed relation vocabulary for each of the three roles.
    roles = ("primary", "verifier_1", "verifier_2")
    sources = {"a": [rule()], "b": [rule(1)]}
    originals = {semantic_fingerprint(r): r for (r,) in sources.values()}
    merged = dict.fromkeys(originals, originals[min(originals)])
    for legacy, votes in product((True, False), product(get_args(RelationKind), repeat=3)):
        journal = Journal(legacy=legacy)
        ballot = dict(zip(roles, votes, strict=True))
        journal.verdict = lambda a, b, role, ballot=ballot: ballot[role]
        reps, blocked = reduce_rules_v2(sources, journal=journal)
        assert tuple(row[0] for row in journal.requests) == roles
        assert reps == (merged if votes == ("EQUIVALENT",) * 3 else originals), votes
        if votes == ("CONTRADICTORY",) * 3:
            assert blocked == dict.fromkeys(sources, "规则存在冲突，需回读双方原文"), votes
        elif "CONTRADICTORY" in votes or "INSUFFICIENT_EVIDENCE" in votes:
            assert blocked == dict.fromkeys(sources, "归并结果待回读核实"), votes
        else:
            assert not blocked, votes


def test_reduce_rechecks_every_replayed_pair_before_counting_verifier_votes():
    # 52c023c. The replay journal may return a stored result without rerunning validate.
    class Replay(Journal):
        def run_call(self, **spec):
            reply = super().run_call(**spec)
            if spec["role"] != self.role:
                return reply
            rows = reply[0]["relations"]
            if self.damage == "missing_vote":
                return None
            if self.damage == "missing_pair":
                rows.pop()
            elif self.damage == "duplicate":
                rows[1] = rows[0]
            else:
                rows.reverse()
            return reply

        def run_calls_parallel(self, specs):
            return [reply for reply in super().run_calls_parallel(specs) if reply is not None]

    sources = {str(i): [rule(i)] for i in range(3)}
    for legacy, role, damage in product(
        (True, False),
        ("primary", "verifier_1", "verifier_2"),
        ("missing_vote", "missing_pair", "duplicate", "reordered"),
    ):
        if role == "primary" and damage == "missing_vote":
            continue  # Only verifier replies arrive as a variable-length list.
        journal = Replay(legacy=legacy)
        journal.role, journal.damage = role, damage
        journal.verdict = lambda *args: "EQUIVALENT"
        # A missing or corrupt reply is a technical failure, never a business vote.
        with pytest.raises(ReducerProtocolError):
            reduce_rules_v2(sources, journal=journal)


def _pending_owner():
    path = "ontology/flight.ontology.yaml"
    owner = dict(version="0.3.0.dev0", name="flight", description="机票", ontology=[])
    return {path: owner}


def test_pending_business_formula_preserves_the_sentence_and_reuses_only_exact_content():
    # 2da9efb. A final Chinese full stop belongs to the source sentence.
    docs = _pending_owner()
    for target, rhs, stop in product(
        ("GMV", "利润率"), ("订单金额", "订单利润/订单金额", "收入 - 成本"), ("", "。")
    ):
        formula = f"{target}={rhs}"
        text = formula + stop
        metric = rule(target=target, statement_type="formula", formula=formula, assertion=text)
        source = SimpleNamespace(anchor=frozen_source(text)["anchor"])
        first = Claim(metric, [source])
        plan = NativePlan(docs, [first], True)
        assert plan.build() and first.destination == "pending_metrics"
        (doc,) = plan.docs.values()
        (pending,) = doc["annotations"]["semantica"]["pending_metrics"]
        assert pending["business_formula"] == text
        replay = Claim(metric, [source])
        assert not NativePlan(plan.docs, [replay], True).build()
        assert replay.destination == "reuse" and replay.ref == first.ref
        matches = plan._pending_formula_matches
        for suffix in ("。。", "，仅限境内。", "。另扣税", "！", "。 ", " + 税"):
            changed = formula + suffix
            other = metric.model_copy(update=dict(assertion=changed))
            assert not matches(changed, other, allow_business_equation=True)
        for other in (formula + " + 税", formula.replace("=", "=税+"), "其他=成本"):
            changed = metric.model_copy(update=dict(formula=other))
            assert not matches(text, changed, allow_business_equation=True)
        assert not matches(text + "。", metric, allow_business_equation=True)
        if stop:
            assert not matches(text, metric, allow_business_equation=False)
        raw = f"{target}=zone-a/private.md"
        unsafe = metric.model_copy(update=dict(assertion=raw + "。", formula=raw))
        assert not matches(unsafe.assertion, unsafe, allow_business_equation=True)


def test_unproven_sql_cannot_leak_into_a_pending_formula_by_adding_prose():
    # 2da9efb / S17. Neither a trailing caption nor an empty evidence list proves binding.
    physical = ("SUM(pay_amount)", "AVG(Amount)", "orders.paid")
    for rhs, tail, owner, explicit in product(
        (*physical, "收入 - 成本", "订单金额"),
        ("", "。", "，按订单统计。"),
        (False, True),
        (False, True),
    ):
        formula = f"实收={rhs}"
        text = formula + tail
        metric = rule(target="实收", statement_type="formula", formula=formula, assertion=text)
        source = SimpleNamespace(anchor=frozen_source(text)["anchor"])
        if explicit:
            source.rules = [dict(fingerprint=semantic_fingerprint(metric), physical_evidence=[])]
        claim = Claim(metric, [source])
        docs = _pending_owner() if owner else {}
        plan = NativePlan(docs, [claim], True)
        if rhs in ("SUM(pay_amount)", "AVG(Amount)"):
            assert plan.build() and claim.destination == "pending_metrics"
            asset = plan.assets[claim.ref]
            assert not asset.sql_eligible and not plan.physical
            assert not asset.payload.get("knowledge_refs") and rhs not in str(plan.docs)
        elif rhs == "orders.paid":
            with pytest.raises(ValueError, match="物理"):
                plan.build()
            assert not plan.unassigned and plan.docs == docs and not claim.destination
        else:
            plan.build()
            assert claim.destination == ("pending_metrics" if owner else "unassigned")


def test_unknown_formula_never_masks_a_legacy_bound_or_creates_a_tiled_conflict():
    # #82 52dbac1 / 52c023c. Exhaust the truth table on two formulas. Unknown
    # expressions may independently require reference review, never a false conflict.
    unknown = "SUM(...)"
    expressions = ("SUM(amount)", "SUM(cost)", unknown)
    for legacy, same, disjoint, left, right in product(
        (False, True), (False, True), (False, True), expressions, expressions
    ):
        journal = Journal(legacy=legacy)
        sources = {
            "a": [rule(statement_type="formula", formula=left, assertion="金额>10")],
            "b": [
                rule(
                    statement_type="formula",
                    formula=right,
                    assertion="金额<5" if disjoint else "金额>8",
                    unit="元" if same else "万元",
                )
            ],
        }
        _, blocked = reduce_rules_v2(sources, journal=journal)
        known = unknown not in (left, right)
        conflict = same and ((legacy and disjoint) or (known and (disjoint or left != right)))
        flagged = {
            key for key, reason in blocked.items() if reason == "规则存在冲突，需回读双方原文"
        }
        assert flagged == ({"a", "b"} if conflict else set())
        assert bool(journal.requests) != conflict


def test_frozen_verify_v3_window_failure_stops_only_pre_tile_executions():
    # 385377d / 52c023c. A frozen run must keep its original dispatch boundary.
    sources = {
        "a": [rule()],
        "b": [rule(1, conditions=["长" * 1900] * 3)],
        "c": [rule(target="后续", effective_from="2025-01-01")],
        "d": [rule(1, target="后续", effective_from="2025-01-01")],
    }
    expected = dict.fromkeys(("a", "b"), "规则组超出归并窗口，需人工核实")
    policy_v2 = SimpleNamespace(protocol_version="semantic_v2", policy_digest="p", escalation=None)
    for legacy, verification in product((True, False), (None, policy_v2)):
        journal = Journal(legacy=legacy)
        journal.calls.run.config = synthesis_records.configuration(
            journal.calls.models,
            policy=verification,
            reducer_revision=journal.calls.run.config.get("reducer_revision"),
        )
        if verification and legacy:
            with pytest.raises(ReduceBudgetError) as error:
                reduce_rules_v2(sources, journal=journal)
            assert error.value.blocked == expected and not journal.requests
        else:
            assert reduce_rules_v2(sources, journal=journal)[1] == expected
            assert len(journal.requests) == 3


def test_decimal_divisors_are_independent_of_utf8_prefix_width_and_spacing():
    # c798b39. AST offsets count UTF-8 bytes, whereas token columns count characters.
    journal = Journal()
    denominators = (
        ("0", "1", False),
        ("1", "0", True),
        ("(1.00000000000000000001 - 1)", "0", True),
        ("(9007199254740993.0 - 9007199254740992 - 1)", "1", False),
    )
    for name, spaces, (divisor, tail, valid) in product(
        ("x", "额", "金额", "订单金额"), range(7), denominators
    ):
        expr = f"{name}/{divisor}+{' ' * spaces}{tail}"
        sources = {"s": [rule(statement_type="formula", formula=expr)]}
        assert (not reduce_v1(sources)[1]) == valid, expr
        assert (not reduce_rules_v2(sources, journal=journal)[1]) == valid, expr
    assert not journal.requests


def test_decimal_scale_limit_uses_the_reduced_fraction_and_ignores_trailing_zeros():
    # c798b39. A scientific exponent alone does not determine denominator size.
    journal = Journal()
    for coefficient, power in product((0, 1, 25, 100), (0, 1, 616, 617, 618, 819, 2049)):
        denominator = 10**power
        fits = (denominator // gcd(coefficient, denominator)).bit_length() <= 2048
        for zeros, op in product((0, 2, 1500), ("+", "/")):
            expr = f"金额{op}{coefficient}{'0' * zeros}e-{power + zeros}"
            valid = fits and (op == "+" or coefficient != 0)
            sources = {"s": [rule(statement_type="formula", formula=expr)]}
            assert (not reduce_v1(sources)[1]) == valid, expr
            assert (not reduce_rules_v2(sources, journal=journal)[1]) == valid, expr
    assert not journal.requests


def test_numeric_separators_are_rejected_independently_of_other_underscores():
    # c798b39. Ordinary variable names can contain underscores. Digits may not use them.
    journal = Journal()
    for name, digits in product(("额", "x", "gross_total"), ("123", "1.25", "12e-11", "1.2E+03")):
        for i in range(len(digits)):
            if i and not (digits[i - 1].isdigit() and digits[i].isdigit()):
                continue
            number = digits[:i] + "_" + digits[i:] if i else digits
            expr = f"{name} + {number}"
            sources = {"s": [rule(statement_type="formula", formula=expr)]}
            assert bool(reduce_v1(sources)[1]) == bool(i), expr
            assert bool(reduce_rules_v2(sources, journal=journal)[1]) == bool(i), expr
    assert not journal.requests


def test_quarantine_is_closed_under_allowed_codes_and_rejects_mixed_defects():
    # 025ec87. K1 covers every substantive defect except PHYSICAL_LEAK.
    substantive = set(get_args(SubstantiveDefectCode))
    universe = substantive | set(get_args(AdvisoryDefectCode)) | {"INCOMPLETE", "UNKNOWN", ""}
    for a, b in product(sorted(universe), repeat=2):
        allowed = {a, b} <= substantive - {"PHYSICAL_LEAK"}
        entry = dict(source_id="s", code=a, defects=[dict(source_id="s", code=b)])
        assert stage1_entry_quarantinable(entry) is allowed
        assert not stage1_entry_quarantinable(dict(entry, source_id="another"))
        for prefix in ("核验未通过", "修复未通过"):
            assert stage2_reason_quarantinable(f"{prefix} · {a}, {b}") is allowed


@pytest.mark.parametrize("limit,seconds,elapsed", [(30, 120, 8), (30, 40, 19), (90, 30, 29)])
def test_each_retry_recomputes_its_timeout_and_only_one_batch_is_charged(
    kb, monkeypatch, limit, seconds, elapsed
):
    # 385377d. The gateway advances time between validation and the retry.
    engine, config, run = setup(kb)
    config.zone_a_migration_timeout_seconds = limit
    now = budget_ledger._utc_now()
    monkeypatch.setattr(budget_ledger, "_utc_now", lambda: now)
    budget_ledger.Ledger(
        engine,
        run.project_id,
        run.task_id,
        run.run_id,
        "seed",
        concept=budget_ledger.Limits(seconds, 256_000, 32_000, 12, 1),
    )
    gateway = ScriptedGateway({}, {"ok": True})
    calls = semantic_batches.Calls(engine, config, run, gateway)
    journal = synthesis_records.Journal(calls, None)
    spec = stage2_request(calls)

    def validate(reply):
        nonlocal now
        if "ok" not in reply:
            now += timedelta(seconds=elapsed)
            raise ValueError("Missing field")

    assert journal.run_call(**spec, validate=validate) == ({"ok": True}, False)
    assert journal.run_call(**spec, validate=validate) == ({"ok": True}, True)
    assert gateway.timeouts == [min(limit, seconds), min(limit, seconds - elapsed)]
    with Session(engine) as db:
        record = db.scalars(select(synthesis_records.BatchRecord)).one()
        assert record.usage["requests"] == 2 and record.usage["batches"] == 1
        assert [attempt["count_map_batch"] for attempt in record.attempts] == [True, False]


def test_legacy_map_has_a_closed_schema_and_each_model_has_its_own_thinking_policy():
    # 0530b9e f8a4d1e 0611f0a. Request and verifier share a seven-key contract.
    row = source()
    answer = batch(claim(row))
    assert not validate_extract(TARGET, [row], answer)[1]
    for field in answer:
        with pytest.raises(ValueError):
            validate_extract(TARGET, [row], {k: v for k, v in answer.items() if k != field})
    for extra in ("pending_rules", "batch_id", "narratives", "enum_and_values"):
        with pytest.raises(ValueError):
            validate_extract(TARGET, [row], dict(answer, **{extra: None}))
    for flags in product((False, True), repeat=2):
        models = Journal().calls.models[:2]
        for model, flag in zip(models, flags, strict=True):
            model.disable_thinking = flag
        (planned,) = semantic_batches.plan(TARGET, [row], models)
        for flag, raw in zip(flags, (planned.generate, planned.verify), strict=True):
            body = json.loads(raw)
            assert ("thinking" in body) == flag
            if flag:
                assert body["thinking"] == {"type": "disabled"}
            prompt = body["messages"][0]["content"]
            assert "顶层 JSON" in prompt and all(field in prompt for field in answer)


def test_narrative_claims_preserve_the_target_and_cannot_absorb_filters():
    # d8771e0 1785ed3. Narrative claims belong to a specific frozen concept.
    for kind, target, suffix in product(
        ("process", "reference"), ("ADP", "其他"), ("", "仅限会员", "排除退款", "金额>=30")
    ):
        row, answer = narrative("历史说明" + suffix, kind, target)
        _, pending = validate_extract("ADP", [row], answer)
        assert (row["id"] in pending) is (target != "ADP" or bool(suffix))


def test_same_anchor_requires_an_independent_rule_for_each_mention():
    # 4f718e4. With two daily mentions and one constrained to thousandths,
    # three mentions compete for two rules even when a fourth accepts every rule.
    definitions = (
        ("机票", "按日", "千分位"),
        ("火车票", "按日", "百分位"),
        ("动车票", "按月", "百分位"),
        ("船票", "按月", "十分位"),
    )
    clauses = [
        f"{TARGET}{label}{grain}精度{precision}。" for label, grain, precision in definitions
    ]
    row = source("".join(clauses), statement_type="definition")
    (template,) = row["mentions"]
    rules = [
        claim(
            row,
            str(i),
            object=label,
            grain=grain,
            precision=precision,
            assertion=clauses[i],
            exceptions=[],
        )
        for i, (label, grain, precision) in enumerate(definitions)
    ]
    profiles = (
        {},
        {"grain": "按日"},
        {"grain": "按月"},
        {"precision": "千分位"},
        {"precision": "百分位"},
    )
    for fields in combinations_with_replacement(profiles, len(rules)):
        possible = any(
            all(
                profile.items() <= entry["rule"].items()
                for profile, entry in zip(fields, order, strict=True)
            )
            for order in permutations(rules)
        )
        mentions = [
            dict(template, mention_id=str(i), summary_claim=clauses[i], **profile)
            for i, profile in enumerate(fields)
        ]
        for left, right in ((mentions, rules[::-1]), (mentions[::-1], rules)):
            extracted, pending = validate_extract(TARGET, [dict(row, mentions=left)], batch(*right))
            assert (row["id"] not in pending) is possible, fields
            assert len(extracted[row["id"]]) == (len(rules) if possible else 0)


def test_independent_rule_coverage_agrees_with_all_small_assignments():
    # Enumerate all 3-by-4 compatibility graphs, including orphan mentions.
    options = [tuple(i for i in range(4) if mask & (1 << i)) for mask in range(16)]
    for rows in product(options, repeat=3):
        possible = any(
            all(key in row for key, row in zip(order, rows, strict=True))
            for order in permutations(range(4), 3)
        )
        assert _independent_rules(dict(enumerate(rows))) is possible, rows

    # The final mention can displace an entire chain without exhausting the stack.
    chain = {i: [i, i + 1] for i in range(1500)}
    assert _independent_rules({**chain, 1500: [0]})
    assert not _independent_rules({**chain, 1500: [0], 1501: [1500]})


def test_single_legacy_mention_keeps_its_required_kind_and_permits_extra_clauses():
    # An untyped primary_def permits additional clauses if a definition exists.
    for declared, kinds in product(
        (None, "definition", "filter"), (("definition",), ("filter",), ("definition", "filter"))
    ):
        row = source(statement_type=declared)
        core = [claim(row)] if "definition" in kinds else []
        filters = [claim(row, "r2", statement_type="filter")] if "filter" in kinds else []
        payload = batch(*core, *filters) | dict(
            core_definitions=core, filters_and_exclusions=filters
        )
        _, pending = validate_extract(TARGET, [row], payload)
        expected = "definition" in kinds if declared is None else kinds == (declared,)
        assert (row["id"] not in pending) is expected, (declared, kinds)


def test_statement_kinds_have_exclusive_role_and_triage_pairs():
    # 4f718e4 ba9305e. Temporal classification applies only to structured rules.
    roles = {
        "definition": "primary_def",
        "filter": "primary_def",
        "formula": "formula",
        "boundary": "boundary_patch",
        "exception": "boundary_patch",
        "enum": "enum_dict",
        "scenario": "context",
        "reference": "context",
        "process": "context",
        "skip": "note",
    }
    categories = {"context": {"SCENARIO_CONTEXT"}, "note": {"SKIP_DISTILL"}}
    structured = {"DEFINITIONAL", "DISCUSSION_OR_TEMPORAL"}
    for kind, role, category in product(
        roles,
        set(roles.values()) | {"field_source", ""},
        structured | set.union(*categories.values()),
    ):
        item = dict(statement_type=kind, mention_role=role, triage_category=category)
        expected = role == roles[kind] and category in categories.get(role, structured)
        assert validate_statement_route(item, allow_defaults=False)[1] == expected


@settings(derandomize=True, max_examples=45)
@given(st.lists(st.sampled_from(("m1", "rm1", "rm2", "rc1", "x")), min_size=2, max_size=9))
def test_repair_rekeys_collisions_without_repointing_existing_evidence(ids):
    # ba9305e. Incoming IDs can themselves be generated repair IDs.
    rows = [dict(line_no=n, section_id=f"s{n}", text=f"Rule {n}.") for n in range(1, len(ids) + 1)]
    spans = group_spans(Piece(rows, []), 1)
    result = Stage1ExtractResponse(mentions=[], candidates=[], source_coverage=[])
    for key, span in zip(ids, spans, strict=True):
        data = Gateway().extract([span.wire()], "extract")
        data["mentions"][0]["mention_id"] = key
        data["source_coverage"][0]["mention_ids"] = [key]
        data["candidates"] = [
            dict(
                candidate_id=key,
                term="Rule",
                summary=span.text,
                section_id=span.section_id,
                start_line=span.start_line,
                end_line=span.end_line,
            )
        ]
        prior = result
        result = result.merge(Stage1ExtractResponse.model_validate(data))
        assert result.mentions[:-1] == prior.mentions
        assert result.source_coverage[:-1] == prior.source_coverage
    result.validate_sources(spans)
    assert len({c.candidate_id for c in result.candidates}) == len(ids)
    assert [c.mention_ids for c in result.source_coverage] == [
        [m.mention_id] for m in result.mentions
    ]


def test_repair_reserves_future_ids_in_all_three_namespaces():
    # ba9305e. A colliding first row may not steal a later generated-style ID.
    rows = [dict(line_no=n, section_id=f"s{n}", text=f"Rule {n}.") for n in range(1, 4)]
    spans = group_spans(Piece(rows, []), 1)

    def extract(part):
        data = Gateway().extract([s.wire() for s in part], "extract")
        for i, span in enumerate(part):
            key = "rm1" if i else "old"
            data["mentions"][i]["mention_id"] = key
            data["source_coverage"][i]["mention_ids"] = [key]
            data["candidates"].append(
                dict(
                    candidate_id="rc1" if i else "old",
                    term="Rule",
                    summary=span.text,
                    section_id=span.section_id,
                    start_line=span.start_line,
                    end_line=span.end_line,
                )
            )
            data.setdefault("business_questions", []).append(
                dict(
                    question_id="rq1" if i else "old",
                    category="scope",
                    question="覆盖哪一项",
                    impact="范围变化",
                    left_line=1,
                    left_quote="Rule 1.",
                    right_line=2,
                    right_quote="Rule 2.",
                )
            )
        return Stage1ExtractResponse.model_validate(data)

    original, patch = extract(spans[:1]), extract(spans[1:])
    result = original.merge(patch)
    for field, key, prefix in (
        ("mentions", "mention_id", "rm"),
        ("candidates", "candidate_id", "rc"),
        ("business_questions", "question_id", "rq"),
    ):
        ids = [getattr(row, key) for row in getattr(result, field)]
        assert ids == ["old", prefix + "2", prefix + "1"]
        damaged = patch.model_copy(deep=True)
        first, second = getattr(damaged, field)
        setattr(second, key, getattr(first, key))
        with pytest.raises(ValueError, match="重复"):
            original.merge(damaged)
    assert [c.mention_ids for c in result.source_coverage] == [["old"], ["rm2"], ["rm1"]]
    result.validate_sources(spans)


def test_extracted_repair_reasons_do_not_change_owned_claims_or_override_a_conflict():
    # d3a9802 2f85732. Reordering explanations cannot change a materialized result.
    spans, index, original, plan, components = sample(2)
    _, decode = semantic_repair.repair_request(components, original, index)
    for reasons, reverse, disposition in product(
        (("理由甲", "理由乙"), ("一样", "一样"), (None, None)),
        (False, True),
        ("EXTRACTED", "UNRESOLVED"),
    ):
        rows = [
            dict(
                source_id=spans[0].source_id,
                target_ids=[f"t{n}"],
                reason=reason,
                resolution=disposition if n == 2 else "EXTRACTED",
                replace_mentions=[dict(mention_id=f"m{n}", value=repair_claim(f"fixed {n}", n))],
            )
            for n, reason in enumerate(reasons, 1)
        ]
        if reverse:
            rows.reverse()
        args = dict(
            original=original,
            plan=plan,
            spans=spans,
            version_id="v",
            strict=True,
            patches=[decode(dict(patches=rows), True)],
        )
        if disposition != "EXTRACTED":
            with pytest.raises(
                semantic_repair.PatchValidationError, match="patch_conflicting_resolution"
            ):
                semantic_repair.apply_valid_patches(**args)
        else:
            result = semantic_repair.apply_valid_patches(**args)
            assert [m.summary_claim for m in result.extraction.mentions] == ["fixed 1", "fixed 2"]
            assert result.extraction.source_coverage[0].skip_reason is None
            assert not result.unresolved_target_ids
        assert [m.summary_claim for m in original.mentions] == ["1", "2"]


def test_frozen_plans_separate_project_protocol_evidence_and_model_budget():
    # 2f85732 cbacdd8 7086768. Static template reuse cannot turn into plan reuse.
    seen = set()
    for project, protocol, text, output in product(
        ("warehouse", "knowledge_only"),
        ("replacement-v1", "obligation-patch-v1"),
        ("销售额", "净额"),
        (4096, 8192),
    ):
        model = policy()
        model.primary.window = model.primary.window.model_copy(update=dict(output=output))
        piece = Piece([dict(line_no=1, section_id="s", text=text)], [])
        args = (model, "parser", "content", project, [piece])
        digest = semantic_migration.plan_digest_v3(*args, repair_protocol=protocol)
        assert digest not in seen
        seen.add(digest)
        assert digest == semantic_migration.plan_digest_v3(*args, repair_protocol=protocol)


@settings(derandomize=True, max_examples=55)
@given(
    st.lists(
        st.sampled_from(("表格元数据", "| 订单 | 12 |", "汉" * 120, "📄" * 71, "row")),
        min_size=1,
        max_size=42,
    ),
    st.sampled_from((128, 255, 512, 4096)),
)
def test_utf8_pieces_cover_every_codepoint_including_metadata_and_frequency_tables(texts, limit):
    # bd819d0 db16754 2a96a64. Only owned text counts, not context duplicated for verification.
    rows = [dict(line_no=n, section_id=f"s{n}", text=t) for n, t in enumerate(texts, 1)]
    sections = [dict(section_id=r["section_id"]) for r in rows]
    pieces = partition(rows, sections, limit, lambda piece, spans: None)
    recon = [""] * len(texts)
    for i, piece in enumerate(pieces, 1):
        assert len("\n".join(r["text"] for r in piece.lines).encode()) <= limit
        spans = group_spans(piece, i)
        assert 1 <= len(spans) <= 16
        for span in spans:
            index = span.start_line - 1
            assert span.start_line == span.end_line
            assert (span.start_offset or 0) == len(recon[index])
            recon[index] += span.text
            assert (span.end_offset or len(texts[index])) == len(recon[index])
    assert recon == texts


@settings(derandomize=True, max_examples=36)
@given(st.integers(min_value=1, max_value=900), st.sampled_from(("汉", "📄", "é", "x")))
def test_repeated_subdivision_preserves_source_offsets_and_frozen_interval(length, char):
    text = char * length
    source = Piece([dict(line_no=1, section_id="s", text=text)], [])
    (root,) = group_spans(source, 1)
    original = root.interval()
    leaves = []

    def split(span):
        parts = subdivide_spans([span])
        if parts is None:
            leaves.append(span)
            return
        (left,), (right,) = parts
        assert left.text + right.text == span.text
        assert left.start_offset == (span.start_offset or 0)
        assert left.end_offset == right.start_offset
        assert right.end_offset == (span.end_offset or length)
        split(left)
        split(right)

    split(root)
    assert root.interval() == original
    assert original.start_offset is original.end_offset is None
    assert "".join(s.text for s in leaves) == text
    assert len({s.source_id for s in leaves}) == len(leaves)


def test_subject_formatting_can_never_erase_a_real_constraint():
    # 986ec61 440eb14. Formatting and bullet syntax do not introduce new business conditions.
    for decoration, term in product(("{}", "**{}**"), ("有效净利", "有效订单利润")):
        label = decoration.format(term)
        assert preserves_qualifiers(f"| {label} | 已确认 |", "已确认", term=term)
        assert not preserves_qualifiers(f"| {label} | 仅限国内 |", "国内", term=term)
        assert not preserves_qualifiers(f"| {label} | 金额>=10 |", "金额>=9", term=term)
    for bullet, keep in product(("-", "*", "+"), (True, False)):
        condition = "涉及平台 A 时必须区分主平台与子平台"
        exclusion = "渠道角色不能代替平台识别"
        row = source(
            f"{bullet} {condition}；{exclusion}。",
            statement_type="boundary",
            mention_role="boundary_patch",
            normalized_term="平台识别",
        )
        value = claim(
            row,
            target="平台识别",
            statement_type="boundary",
            object="主平台与子平台",
            conditions=[condition] if keep else [],
            exceptions=[exclusion],
        )
        reply = batch(value) | dict(core_definitions=[], exceptions_and_boundaries=[value])
        assert (row["id"] in validate_extract("平台识别", [row], reply)[1]) != keep


def test_cjk_and_backticks_preserve_rather_than_invent_sql_comparisons():
    # d0c1aa6. A literal condition survives a change of punctuation, not of value.
    for value, field, quote, (comma, stop) in product(
        ("Y", "A"), ("is_valid", "status"), ("", "`"), ("，；", ",;")
    ):
        expression = f"{field} = '{value}'"
        doc = f"| 有效条件 | 先生成 `{field}`{comma}再筛选 {quote}{expression}{quote}{stop}说明 |"
        for rhs in (value, "X"):
            claim_text = f"有效条件：先生成 {field}，再筛选 {field} = '{rhs}'；说明。"
            item = _wave4_mention(claim_text, 1, "filter", "有效范围")
            result = audit_statements(doc, [item], [item])
            assert bool(result["verification_diffs"]) == (rhs != value)


def test_sql_filter_multiplicity_allows_shared_summary_and_scope_but_no_invented_copies():
    # c798b39 / d0c1aa6. Matching echoes can describe the same occurrence.
    clauses = ["\n".join(["flag = 'A'"] * n) for n in range(4)]
    for source_count, summary, scope in product(range(4), repeat=3):
        item = dict(summary_claim=clauses[summary], applicable_scope=clauses[scope])
        expected = max(summary, scope) <= source_count <= summary + scope and (
            summary == scope or summary + scope == source_count
        )
        assert (
            migrator._preserves_mention_qualifiers(clauses[source_count], None, item, term=None)
            == expected
        )


def test_sql_delimiters_and_ellipses_inside_quoted_values_are_literal():
    for quote in ("'", '"', "`"):
        literal = f"{quote}a{quote * 2}|,；b{quote}"
        assert migrator._split_table_cells_quote_aware(f"|{literal}|x|") == [literal, "x"]
        call = f"coalesce({literal}, 0)"
        assert migrator._split_clauses_quote_aware(f"{call}；x") == [call, "x"]
    for marker, prefix in product(("…", "...", "⋯"), ("", "/* note */", "\n")):
        assert migrator._has_abbreviated_in(f"x IN {prefix} ('A)', {marker})")
        assert not migrator._has_abbreviated_in(f"x IN {prefix} ('a''{marker}', 2)")
        assert not migrator._has_abbreviated_in(f"x IN {prefix} ('a', 2 /* {marker} */)")


def test_verbatim_sql_with_empty_scope_needs_no_second_parse(monkeypatch):
    def unexpected(text):
        pytest.fail(f"Redundant predicate comparison for {text}")

    monkeypatch.setattr(migrator, "_canonical_sql_predicate", unexpected)
    for text in ("flag = 'A'", "x NOT IN (1, 2, 3, ...)", "y BETWEEN 1 AND 2"):
        item = dict(summary_claim=text, applicable_scope="")
        assert migrator._preserves_mention_qualifiers(text, None, item, term=None)


def test_frequency_slices_preserve_verbatim_rows_but_never_invent_a_default():
    # ced18e8 1785ed3. Legacy review and synthesis must agree on these row-level skips.
    header = "| 看板 | 查询次数 | 最近使用 |"
    for name, count in product(("机票业绩月报", "业务周报"), (1, 5, 70)):
        text = f"| {name} | {count} | 2026-08-19 |"
        doc = f"{header}\n|---|---|---|\n{text}"
        skip = dict(
            statement(text, "skip", "SKIP_DISTILL"),
            mention_role="note",
            start_line=3,
            end_line=3,
            applicable_scope="来源频次",
        )
        assert not audit_statements(doc, [skip], [skip])["verification_diffs"]
        kind = dict(source_kind="OBSERVED_DISTRIBUTION", table_header=header)
        assert classify(skip, text, **kind)[0] == "EXCLUDED"
        wrong = dict(skip, summary_claim=f"{name}为唯一默认值")
        assert audit_statements(doc, [wrong], [wrong])["verification_diffs"]


@settings(derandomize=True, max_examples=120)
@given(
    st.lists(
        st.sampled_from(
            (
                " ",
                "",
                "# 概览",
                "~~~",
                "```",
                "A|B",
                "|---|",
                "| 看板 | 查询次数 |",
                "|---|---|",
                "|:---|---:|",
                "| 注 |",
                "| 日报 | 3 |",
                "| 日报 | 3 | 4 |",
            )
        ),
        max_size=50,
    )
)
def test_table_header_index_agrees_with_independent_backwards_scan(texts):
    rows = [dict(line_no=i, text=t) for i, t in enumerate(texts, 1)]
    actual = MarkdownTables(rows).headers
    expected = {
        i: header for i in range(len(rows) + 2) if (header := table_header_for_row(rows, i))
    }
    assert actual == expected


def test_historical_multirow_mentions_read_each_table_in_linear_work():
    # Track visits instead of timing. A backwards scan per row revisits earlier records.
    class Rows(list):
        reads = 0

        def __getitem__(self, index):
            self.reads += 1
            return super().__getitem__(index)

    for wave, count, typed in product(("wave3", "wave4", "wave5"), (8, 64), (False, True)):
        body = ["| 订单 | 说明 |"] * count
        if typed:
            body[-1] = "| flag = 'A' | 业务筛选(不固定) |"
        text = "\n".join(body)
        data = ["| 条件 | 类型 |", "|---|---|", *body]
        rows = Rows(dict(line_no=i, text=line) for i, line in enumerate(data, 1))
        item = dict(statement(text), start_line=3, end_line=len(rows))
        accepted = migrator._preserves_mention_qualifiers(
            text, None, item, term="订单", lines=rows, policy=wave
        )
        assert accepted is not typed
        assert rows.reads <= 5 * len(rows)


def test_table_cells_preserve_escapes_and_only_strip_paired_frames_in_strict_mode():
    # ced18e8 / a56ca22. A separator inside an escape or code span belongs to the cell.
    atoms = ("", "订单", r"a\|b", "`a|b`", "``a`|b``", r"\`", r"\\")
    for left, right, a, b in product(("", "|"), ("", "|"), atoms, atoms):
        cells = ["x", a, b, "y"]
        text = left + " | ".join(cells) + right
        assert table_cells(text) == cells
        assert table_cells(text, strict=True) == (cells if left == right else [])
    for count in range(1, 6):
        assert table_cells("|" * count) == [""] * max(1, count - 1)
        assert table_cells("|" * count, strict=True) == [""] * (count - 1)
    for text in ("a | b\\", "a | `b", "x\ny | z", "x\ry | z"):
        assert table_cells(text) and not table_cells(text, strict=True)


def test_exact_row_diffs_match_closed_interval_coverage_in_both_stages():
    # c798b39. A cross-row span is a match for coverage, never a valid exact claim.
    texts = [
        "| 项目 | 口径 |",
        "|---|---|",
        "| 数据表 | grp_x.tbl_sample |",
        "| 物理字段 | `col_a` |",
    ]
    rows = [dict(section_id="sec_1", text=text) for text in texts]
    good = {n: _wave4_mention(texts[n - 1], n) for n in (3, 4)}
    spans = [(3, 3), (4, 4), (3, 4), (4, 3), (-1, 7), (1, 2), (True, 4), (3.0, 3), (3, None)]
    for bounds in product(spans, repeat=3):
        items = [dict(good[4 if a == 4 else 3], start_line=a, end_line=b) for a, b in bounds]
        expected = []
        for stage, selected in (("generate", items[:2]), ("verify", items[1:])):
            for n in good:
                covered = [
                    item
                    for item in selected
                    if type(a := item["start_line"]) is int
                    and type(b := item["end_line"]) is int
                    and a <= n <= b
                ]
                if covered != [good[n]]:
                    expected.append((stage, n, "INVALID" if covered else "MISSING"))
        diffs = migrator._exact_row_diffs(rows, dict.fromkeys(good, texts[0]), items[:2], items[1:])
        assert [
            (d["message"].split()[0], d["start_line"], d["code"].split("_")[0]) for d in diffs
        ] == expected


def test_exploratory_rows_keep_the_frozen_wave3_label_set():
    # d0c1aa6. A later policy may admit a new label without changing old plans.
    for header, predicate, label in product(
        ("| 条件 | 类型 |", "| CONDITION | NOTE |", "| filter | kind |"),
        ("amount > 8", "x NOT IN ('A', '乙')"),
        ("时间筛选(值仅示例)", "业务筛选(不固定)", "业务默认筛选(≥90%固定)"),
    ):
        row = f"| {predicate} | {label} |"
        assert exploratory_filter_table_row(row, header) == (predicate, label)
        legacy = None if "默认" in label else (predicate, label)
        assert wave3_exploratory_filter_table_row(row, header) == legacy
        for reader in (exploratory_filter_table_row, wave3_exploratory_filter_table_row):
            assert reader(row + " extra |", header) is None
            assert reader(row, "| 其他 | 类型 |") is None


def test_frequency_rows_reuse_only_identical_cells_of_the_same_document(monkeypatch):
    from semantica_agent.modules.documents import statements

    actual = statements.narrative_restricted
    checked = []

    def review(value, **kwargs):
        checked.append(value)
        return actual(value, **kwargs)

    monkeypatch.setattr(statements, "narrative_restricted", review)
    labels = ["月报", "仅限境内", "月报", "月报", "仅限境内"]
    raw = ["| 看板 | 查询次数 |", "|---|---|", *(f"| {s} | {i} |" for i, s in enumerate(labels))]
    rows = [dict(line_no=n, text=text) for n, text in enumerate(raw, 1)]
    for document in (1, 2):
        index = MarkdownTables(rows)
        for i, label in enumerate(labels):
            tokens = {str(i)} if label == "月报" else set()
            assert index.observed(i + 3, i + 3) == (bool(tokens), tokens)
        for text in ("看板", "查询次数", "月报", "仅限境内"):
            assert checked.count(text) == document


def test_frequency_table_index_never_crosses_a_boundary_or_an_ambiguous_row():
    # ced18e8. Only the selected data rows may supply numeric tokens. Header-only
    # spans carry the full table, while a separator alone has no context.
    table = ["| 看板 | 查询次数 |", "|---|---|", "| 月报 | 5 |", "| 周报 | 8 |"]
    for fence, malformed in product(("", "~~~", "```"), (False, True)):
        first = table + (["| 多出 | 9 | 一列 |"] if malformed else [])
        text = [fence, *first, fence, "", *table, ""]
        rows = [dict(line_no=i, text=t) for i, t in enumerate(text, 1)]
        index = MarkdownTables(rows)
        second = len(text) - 4
        for start, visible in ((2, not (fence or malformed)), (second, True)):
            for left, right, expected in (
                (0, 0, {"5", "8"}),
                (0, 1, {"5", "8"}),
                (1, 1, set()),
                (0, 2, {"5"}),
                (2, 2, {"5"}),
                (2, 3, {"5", "8"}),
                (3, 3, {"8"}),
            ):
                tokens = expected if visible else set()
                assert index.observed(start + left, start + right) == (bool(tokens), tokens)
        for left, right in (
            (0, 2),
            (1, 4),
            (3, second + 2),
            (4, second + 3),
            (len(rows), len(rows) + 1),
        ):
            assert index.observed(left, right) == (False, set())
