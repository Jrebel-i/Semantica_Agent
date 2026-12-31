"""Conditional obligations and quarantine decisions over the same two PASS votes."""

from types import SimpleNamespace

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session
from test_document_snapshots import kb as kb
from test_evidence_ledger import rule
from test_stage2_semantic_v2 import setup
from test_synthesis_checkpoints import dispatch
from test_wave_f_stage2_quarantine_barrier import LocalDefect

from semantica_agent.modules.distillation import evidence_ledger as ledger
from semantica_agent.modules.distillation import (
    semantic_decision,
    semantic_pipeline,
    synthesis_records,
)
from semantica_agent.modules.distillation import synthesis_quarantine as quarantine
from semantica_agent.modules.distillation.semantic_verify import BatchSemanticExtractV2
from semantica_agent.modules.distillation.synthesis_records import digest
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.wire import EvidenceIndex, ResolvedEvidence

EXCLUDED = "SUM(CASE WHEN NOT col IN ('A', 'B') THEN metric ELSE 0 END)"
POSITIVE = "SUM(CASE WHEN col = 'A' THEN metric ELSE 0 END)"
PREDICATE = "col IN ('A', 'B')"
ROLES = [(1, "verifier_1"), (2, "verifier_2")]


def check(
    source,
    exceptions,
    *,
    candidate=None,
    excluded=False,
    polarity=None,
    expected=None,
    conditions=(),
):
    expression = candidate or source
    claim = rule(
        statement_type="formula",
        formula=expression,
        assertion=expression,
        conditions=list(conditions),
        exceptions=exceptions,
        effective_from=None,
    )
    batch = BatchSemanticExtractV2(
        formulas_and_grains=[
            dict(id="r", source_id="s", mention_ids=["m"], quote=source, rule=claim)
        ],
        core_definitions=[],
        filters_and_exclusions=[],
        exceptions_and_boundaries=[],
        source_coverage=[dict(source_id="s", rule_ids=["r"])],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
    )
    obl_polarity = polarity or ("EXCLUDED" if excluded else "REQUIRED")
    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[
            dict(
                id=value,
                source_span=source,
                kind="FACT",
                value_or_operator=value,
                polarity=obl_polarity,
            )
            for value in ("AB" if excluded and "'B'" in source else "A")
        ],
    )
    vote = SourceAuditVerdict(
        source_id="s",
        verdict="PASS",
        dispositions=[
            dict(obligation_id=o.id, disposition="COVERED", claim_ids=["r"])
            for o in inventory.obligations
        ],
    )
    index = EvidenceIndex(())
    inventories, votes, receipts = {}, {}, {}
    stored = batch.subset(["s"])

    def record(stage, role, turn, result):
        receipts[stage, role, turn] = SimpleNamespace(
            stage=stage,
            inputs=["s"],
            run_id="run",
            state="verified",
            result=result,
            digest=digest(result),
            checksum=digest(result),
            candidate_digest=digest(stored),
            request_ids=[stage],
        )

    for number, role in ROLES:
        for o in inventory.obligations:
            index.obligation_evidence[role, "s", o.id] = ResolvedEvidence(
                "s", "", 1, 1, None, None, source
            )
        inventories[role], votes[role] = [inventory], [vote]
        record(f"inv_{number}", role, 0, dict(inventories=[inventory.model_dump()]))
        for turn in (0, 1):
            record(f"audit_{number}", role, turn, dict(verdicts=[vote.model_dump()]))
    for turn, stage in enumerate(("extract", "repair")):
        record(stage, "primary", turn, stored)
    decision, _ = semantic_decision.evaluate_sources(
        [dict(id="s", text=source)], batch, inventories, votes, list(votes), index, []
    )
    codes = {d.code for d in decision.defects_by_source["s"]}
    assert ("s" in decision.accepted_source_ids) == (expected is None), codes
    item = SimpleNamespace(fingerprint="s", reason="核验未通过 · " + ", ".join(sorted(codes)))
    if expected:
        assert expected in codes
        assert quarantine._proof(item, receipts, ROLES)
    else:
        item.reason += "FORMULA_OR_UNIT_DRIFT" if excluded else "NEGATION_INVERSION"
        with pytest.raises(ValueError):
            quarantine._proof(item, receipts, ROLES)
        # A separate substantive vote must replay with exactly its own reason.
        # This also proves the rejection above wasn't due to malformed receipts.
        item.reason = "核验未通过 · UNSUPPORTED_CLAIM"
        for turn in (0, 1):
            audit = receipts["audit_2", "verifier_2", turn]
            audit.result["verdicts"][0].update(
                verdict="FAIL_REPAIRABLE",
                defects=[
                    dict(
                        code="UNSUPPORTED_CLAIM", severity="SUBSTANTIVE", quote=source, claim_id="r"
                    )
                ],
            )
            audit.checksum = digest(audit.result)
        assert quarantine._proof(item, receipts, ROLES)


@pytest.mark.parametrize(
    "predicate, exception",
    [
        ("NOT " + PREDICATE, PREDICATE),
        ("col NOT IN ('A', 'B')", PREDICATE),
        ("NOT (" + PREDICATE + ")", PREDICATE),
        ("col != 'A'", "col = 'A'"),
    ],
)
def test_excluded_literals_do_not_own_fallback(predicate, exception):
    check(EXCLUDED.replace("NOT " + PREDICATE, predicate), [exception], excluded=True)


def test_unwrapped_case_with_signed_fallback():
    check(EXCLUDED[4:-1].replace("ELSE 0", "ELSE -1.5"), [PREDICATE], excluded=True)


@pytest.mark.parametrize(
    "source",
    [
        EXCLUDED[:-4],
        EXCLUDED + " extra syntax",
        EXCLUDED.replace("THEN metric", "THEN metric WHEN x THEN y"),
    ],
)
def test_unparsed_or_ambiguous_tree_keeps_drift(source):
    check(source, [PREDICATE], excluded=True, expected="FORMULA_OR_UNIT_DRIFT")


def test_inverted_condition_is_not_a_restatement():
    check(POSITIVE, ["ELSE 0"], conditions=["NOT col = 'A'"], expected="NEGATION_INVERSION")


@pytest.mark.parametrize("exception", ["ELSE 0", "else 0"])
def test_exception_only_fallback(exception):
    check(POSITIVE, [exception])


@pytest.mark.parametrize(
    "candidate, exceptions",
    [
        (POSITIVE, ["col = 'A'"]),
        (POSITIVE, ["ELSE 1"]),
        (POSITIVE, ["other = 'Z'"]),
        (POSITIVE, ["ELSE 0", "other = 'Z'"]),
        (POSITIVE.replace("metric ELSE 0", "0 ELSE metric"), ["ELSE 0"]),
        (POSITIVE.replace("col =", "col !="), ["ELSE 0"]),
    ],
)
def test_positive_branch_cannot_be_reinterpreted(candidate, exceptions):
    check(POSITIVE, exceptions, candidate=candidate, expected="NEGATION_INVERSION")


@pytest.mark.parametrize(
    "before, after",
    [("ELSE 0", "ELSE 1"), ("ELSE 0", ""), (" IN ", " = "), ("SUM", "AVG"), ("metric", "other")],
)
def test_changed_tree_stays_blocked(before, after):
    check(
        EXCLUDED,
        [PREDICATE],
        candidate=EXCLUDED.replace(before, after),
        excluded=True,
        expected="FORMULA_OR_UNIT_DRIFT",
    )


def test_changed_exception_cannot_supply_the_predicate():
    check(EXCLUDED, ["other IN ('A', 'B')"], excluded=True, expected="FORMULA_OR_UNIT_DRIFT")


def test_predicate_quantity_cannot_disappear():
    check(
        EXCLUDED.replace("WHEN ", "WHEN amount > 100 AND "),
        [PREDICATE],
        candidate=EXCLUDED,
        excluded=True,
        expected="FORMULA_OR_UNIT_DRIFT",
    )


def test_contradictory_conditions_blocked_on_both_exemptions():
    check(POSITIVE, ["ELSE 0"], conditions=["col = 'B'"], expected="NEGATION_INVERSION")
    check(
        EXCLUDED,
        [PREDICATE],
        conditions=[PREDICATE],
        excluded=True,
        expected="FORMULA_OR_UNIT_DRIFT",
    )


def test_extra_aggregate_argument_and_malformed_branches_blocked():
    check(
        "MAX_BY(CASE WHEN NOT col IN ('A', 'B') THEN metric ELSE 0 END, 0)",
        [PREDICATE],
        excluded=True,
        expected="FORMULA_OR_UNIT_DRIFT",
    )
    for bad in ("*", "()"):
        check(
            f"SUM(CASE WHEN NOT col IN ('A', 'B') THEN {bad} ELSE 0 END)",
            [PREDICATE],
            excluded=True,
            expected="FORMULA_OR_UNIT_DRIFT",
        )


@pytest.mark.parametrize(
    "source, candidate, exceptions",
    [
        (
            "CASE WHEN NOT col IN ('A', 'B', 7) THEN metric ELSE 0 END",
            "CASE WHEN NOT col IN ('A', 'B', 7) THEN metric ELSE 9 END",
            ["col IN ('A', 'B', 7)"],
        ),
        (
            "CASE WHEN NOT col IN ('A', 'B', 7) THEN metric ELSE 0 END",
            "CASE WHEN NOT col IN ('A', 'B', 7) THEN metric END",
            ["col IN ('A', 'B', 7)"],
        ),
        (
            EXCLUDED,
            EXCLUDED,
            ["col IN ('A', 'B') AND other = 0"],
        ),
    ],
)
def test_mutated_else_and_compound_exclusion_fail_closed(source, candidate, exceptions):
    check(
        source,
        exceptions,
        candidate=candidate,
        excluded=True,
        expected="FORMULA_OR_UNIT_DRIFT",
    )


@pytest.mark.parametrize(
    "exceptions", [["NOT col = 'A'"], ["col = 'A'"], ["other = 'Z'"], ["ELSE 1"]]
)
@pytest.mark.parametrize("polarity", ["REQUIRED", "NEUTRAL"])
def test_compound_predicate_with_is_not_null_rejects_bad_exceptions(exceptions, polarity):
    compound = "SUM(CASE WHEN col = 'A' AND y IS NOT NULL THEN metric ELSE 0 END)"
    check(compound, exceptions, polarity=polarity, expected="NEGATION_INVERSION")


def test_compound_predicate_with_is_not_null_accepts_exact_else():
    compound = "SUM(CASE WHEN col = 'A' AND y IS NOT NULL THEN metric ELSE 0 END)"
    check(compound, ["ELSE 0"])
    check(compound, ["ELSE 0"], conditions=["col = 'A'", "y IS NOT NULL"])
    check(compound, ["ELSE 0"], conditions=["col = 'A'", "y IS NOT NULL"], polarity="NEUTRAL")
    check(
        compound,
        ["ELSE 0"],
        conditions=["col = 'A'"],
        expected="FORMULA_OR_UNIT_DRIFT",
    )


def test_local_proof_survives_run_hold_but_requires_receipts(kb):
    kb[1].stage2_partial_quarantine_enabled = False
    engine, settings, run = setup(kb, 3)
    gateway = LocalDefect()
    done = semantic_pipeline.analyze(
        engine, settings, run.run_id, client=gateway, job=dispatch(kb[0], run, "first")
    )
    assert done.phase == "blocked"
    with Session(engine) as db:
        run = db.get(ledger.Run, run.run_id)
        item = db.get(ledger.Evidence, (run.run_id, gateway.bad))
        peer = db.scalar(select(ledger.Evidence).filter_by(run_id=run.run_id, status="MERGED"))
        peer.status, peer.rules = "PENDING", []
        version = run.version
        for reason in ("归并结果待回读核实", "核验未通过 · INCOMPLETE"):
            peer.reason = reason
            issues = {gateway.bad: item.reason, peer.fingerprint: reason}
            assert quarantine.inspect_pending_quarantine_readiness(db, run, issues) == {
                gateway.bad: "ready",
                peer.fingerprint: "ineligible",
            }
            quarantine.quarantine_pending(db, run, "user", issues)
            assert run.version == version and item.status == peer.status == "PENDING"
        receipt = db.scalar(
            select(synthesis_records.BatchRecord).filter_by(
                run_id=run.run_id, stage="audit_2", repair_round=1
            )
        )
        checksum = receipt.checksum
        receipt.checksum = "0" * 64
        assert (
            quarantine.inspect_pending_quarantine_readiness(db, run, issues)[gateway.bad]
            == "invalid_proof"
        )
        receipt.checksum = checksum
        db.delete(receipt)
        db.flush()
        assert (
            quarantine.inspect_pending_quarantine_readiness(db, run, issues)[gateway.bad]
            == "missing_receipt"
        )
        assert run.version == version and item.status == "PENDING"
