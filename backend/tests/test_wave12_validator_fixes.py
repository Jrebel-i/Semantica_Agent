"""Stage 2 decisions must agree with reconstruction from frozen receipts."""

from types import SimpleNamespace

import pytest
from test_evidence_ledger import rule

from semantica_agent.modules.distillation.semantic_decision import evaluate_sources
from semantica_agent.modules.distillation.semantic_verify import BatchSemanticExtractV2
from semantica_agent.modules.distillation.synthesis_quarantine import _proof
from semantica_agent.modules.distillation.synthesis_records import digest
from semantica_agent.semantic_audit.contracts import SourceAuditVerdict, SourceObligationInventory
from semantica_agent.semantic_audit.wire import EvidenceIndex, ResolvedEvidence

ROLES = [(1, "verifier_1"), (2, "verifier_2")]
TEST = "col = 'x'"
CASE = f"CASE WHEN {TEST} THEN metric ELSE 0 END"
CALL = "STR_TO_TIME('x', '%Y-%m-%d')"
NOTE = "时间筛选(值仅示例)"
ROW = f"| col <= {CALL} | {NOTE} |"


def check(source, claim, obligations, expected=None, *, spans=None, applies_to=None):
    spans = spans or {}
    groups = dict(core_definitions=[], formulas_and_grains=[], filters_and_exclusions=[])
    group = "formulas_and_grains" if claim["formula"] else "filters_and_exclusions"
    groups[group].append(dict(id="r", source_id="s", mention_ids=["m"], quote=source, rule=claim))
    batch = BatchSemanticExtractV2(
        **groups,
        exceptions_and_boundaries=[],
        source_coverage=[dict(source_id="s", rule_ids=["r"])],
        intra_batch_conflicts=[],
        unresolved_subterms=[],
    )
    inventory = SourceObligationInventory(
        source_id="s",
        obligations=[
            dict(
                id=kind, kind=kind, source_span=spans.get(kind, source),
                value_or_operator=value, polarity=polarity,
                **({"applies_to": applies_to} if applies_to is not None else {}),
            )
            for kind, value, polarity in obligations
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
            stage=stage, inputs=["s"], run_id="run", state="verified", result=result,
            digest=digest(result), checksum=digest(result), candidate_digest=digest(stored),
            request_ids=[stage],
        )

    for number, role in ROLES:
        inventories[role], votes[role] = [inventory], [vote]
        for o in inventory.obligations:
            index.obligation_evidence[role, "s", o.id] = ResolvedEvidence(
                "s", "", 1, 1, None, None, o.source_span
            )
        record(f"inv_{number}", role, 0, dict(inventories=[inventory.model_dump()]))
        for turn in (0, 1):
            record(f"audit_{number}", role, turn, dict(verdicts=[vote.model_dump()]))
    for turn, stage in enumerate(("extract", "repair")):
        record(stage, "primary", turn, stored)
    decision, _ = evaluate_sources(
        [dict(id="s", text=source)], batch, inventories, votes, list(votes), index, []
    )
    codes = {d.code for d in decision.defects_by_source["s"]}
    item = SimpleNamespace(fingerprint="s", reason="核验未通过 · " + ", ".join(sorted(codes)))
    if expected:
        assert expected in codes
        assert "s" not in decision.accepted_source_ids
        assert _proof(item, receipts, ROLES)
        return
    assert not codes
    assert "s" in decision.accepted_source_ids
    item.reason += "EXCEPTION_OMISSION" if claim["formula"] else "FORMULA_OR_UNIT_DRIFT"
    with pytest.raises(ValueError):
        _proof(item, receipts, ROLES)
    # A real independent defect must still produce exactly its own quarantine reason.
    item.reason = "核验未通过 · UNSUPPORTED_CLAIM"
    for turn in (0, 1):
        audit = receipts["audit_2", "verifier_2", turn]
        audit.result["verdicts"][0].update(
            verdict="FAIL_REPAIRABLE",
            defects=[
                dict(code="UNSUPPORTED_CLAIM", severity="SUBSTANTIVE", quote=source, claim_id="r")
            ],
        )
        audit.checksum = digest(audit.result)
    assert _proof(item, receipts, ROLES)


def formula(expression=CASE, condition=TEST, exceptions=("ELSE 0",)):
    return rule(
        statement_type="formula", assertion=expression, formula=expression,
        conditions=[condition], exceptions=list(exceptions), effective_from=None,
    )


@pytest.mark.parametrize("value", ["0", "ELSE 0", "否则为0", "otherwise 0"])
@pytest.mark.parametrize("polarity", ["REQUIRED", "EXCLUDED"])
@pytest.mark.parametrize("predicate", [TEST, "NOT col IN ('x', 'y')"])
def test_explicit_fallback(predicate, polarity, value):
    source = CASE.replace(TEST, predicate)
    check(source, formula(source, predicate), [("EXCEPTION", value, polarity)])


@pytest.mark.parametrize("kind,value", [("FACT", "x"), ("FORMULA", CASE)])
def test_ordinary_obligations_share_the_same_claim(kind, value):
    check(CASE, formula(), [(kind, value, "REQUIRED"), ("EXCEPTION", "0", "REQUIRED")])


def test_condition_bound_to_the_predicate_span():
    check(
        CASE,
        formula(),
        [("CONDITION", TEST, "REQUIRED"), ("EXCEPTION", "0", "REQUIRED")],
        spans={"CONDITION": TEST},
    )


def test_condition_and_exception_bind_distinct_values():
    predicate = "col = 2"
    source = CASE.replace(TEST, predicate)
    check(
        source, formula(source, predicate),
        [("CONDITION", predicate, "REQUIRED"), ("EXCEPTION", "0", "REQUIRED")],
    )


@pytest.mark.parametrize(
    "fallback,value",
    [("NULL", "otherwise null"), ("-1.5", "否则取-1.50"), ("'other'", "otherwise OTHER")],
)
def test_other_fallback_literals(fallback, value):
    source = CASE.replace("ELSE 0", f"ELSE {fallback}")
    claim = formula(source, exceptions=[f"ELSE {fallback}"])
    check(source, claim, [("EXCEPTION", value, "REQUIRED")])


def test_ambiguous_bare_fallback_and_type_and_owner_fail_closed():
    # Ambiguous bare 0 when 0 also appears inside THEN NULLIF(metric, 0).
    ambig = f"CASE WHEN {TEST} THEN NULLIF(metric, 0) ELSE 0 END"
    check(ambig, formula(ambig), [("EXCEPTION", "0", "REQUIRED")], "EXCEPTION_OMISSION")
    # Explicit ELSE 0 still resolves unambiguously to the ELSE branch.
    check(ambig, formula(ambig), [("EXCEPTION", "ELSE 0", "REQUIRED")])
    # Quoted 'NULL' must never match bare SQL NULL.
    quoted_null = f"CASE WHEN {TEST} THEN NULL ELSE 'NULL' END"
    check(
        quoted_null,
        formula(quoted_null, exceptions=("ELSE 'NULL'",)),
        [("EXCEPTION", "NULL", "REQUIRED")],
        "EXCEPTION_OMISSION",
    )
    # Contradictory applies_to (including shared generic object noun) must fail closed.
    check(
        CASE,
        formula(),
        [("EXCEPTION", "0", "REQUIRED")],
        "EXCEPTION_OMISSION",
        applies_to="unrelated",
    )
    check(
        CASE,
        formula(),
        [("EXCEPTION", "0", "REQUIRED")],
        "EXCEPTION_OMISSION",
        applies_to="无效订单",
    )
    # Compatible applies_to containing target passes.
    check(
        CASE,
        formula(),
        [("EXCEPTION", "0", "REQUIRED")],
        applies_to=f"{formula()['target']}条件未成立时的取值",
    )


def test_missing_conditions_duplicates_partial_span_and_no_else_case_fail_closed():
    # Empty conditions must not unlock fallback_exception.
    no_cond = formula()
    no_cond["conditions"] = []
    check(CASE, no_cond, [("EXCEPTION", "0", "REQUIRED")], "EXCEPTION_OMISSION")
    # Duplicate ELSE exceptions must not unlock fallback_exception.
    check(
        CASE,
        formula(exceptions=("ELSE 0", "ELSE 0")),
        [("EXCEPTION", "0", "REQUIRED")],
        "EXCEPTION_OMISSION",
    )
    # Partial span 'ELSE 0' with empty conditions, duplicate, or unrelated owner fails closed.
    check(
        CASE,
        no_cond,
        [("EXCEPTION", "0", "REQUIRED")],
        "EXCEPTION_OMISSION",
        spans={"EXCEPTION": "ELSE 0"},
    )
    check(
        CASE,
        formula(exceptions=("ELSE 0", "ELSE 0")),
        [("EXCEPTION", "0", "REQUIRED")],
        "EXCEPTION_OMISSION",
        spans={"EXCEPTION": "ELSE 0"},
    )
    check(
        CASE,
        formula(),
        [("EXCEPTION", "0", "REQUIRED")],
        "EXCEPTION_OMISSION",
        spans={"EXCEPTION": "ELSE 0"},
        applies_to="无效订单",
    )
    # Partial span 'ELSE 0' with mutated ELSE 1 in formula must still fail closed.
    check(
        CASE,
        formula(CASE.replace("ELSE 0", "ELSE 1")),
        [("EXCEPTION", "0", "REQUIRED")],
        "FORMULA_OR_UNIT_DRIFT",
        spans={"EXCEPTION": "ELSE 0"},
    )
    # Partial span ordinary FACT preserves exact HEAD replay defect set ({NEGATION_INVERSION}).
    multi_case = CASE.replace(" ELSE 0 END", "\nELSE 0\nEND")
    p_index = EvidenceIndex(())
    for _, role in ROLES:
        p_index.obligation_evidence[role, "s", "o1"] = ResolvedEvidence(
            "s", "", 2, 2, None, None, "ELSE 0"
        )
    p_dec, _ = evaluate_sources(
        [dict(id="s", text=multi_case)],
        BatchSemanticExtractV2(
            core_definitions=[],
            formulas_and_grains=[
                dict(
                    id="r",
                    source_id="s",
                    mention_ids=["m"],
                    quote=multi_case,
                    rule=formula(multi_case.replace("ELSE 0", "ELSE 1")),
                )
            ],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            source_coverage=[dict(source_id="s", rule_ids=["r"])],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
        ),
        {
            role: [
                SourceObligationInventory(
                    source_id="s",
                    obligations=[
                        dict(
                            id="o1",
                            kind="FACT",
                            source_span="ELSE 0",
                            value_or_operator="0",
                            polarity="REQUIRED",
                        )
                    ],
                )
            ]
            for _, role in ROLES
        },
        {
            role: [
                SourceAuditVerdict(
                    source_id="s",
                    verdict="PASS",
                    dispositions=[dict(obligation_id="o1", disposition="COVERED", claim_ids=["r"])],
                )
            ]
            for _, role in ROLES
        },
        [role for _, role in ROLES],
        p_index,
        [],
    )
    assert {d.code for d in p_dec.defects_by_source["s"]} == {"NEGATION_INVERSION"}
    # CASE without ELSE cannot fabricate exceptions=['ELSE 0'].
    no_else = f"CASE WHEN {TEST} THEN 0 END"
    check(
        no_else,
        formula(no_else, exceptions=("ELSE 0",)),
        [("EXCEPTION", "0", "REQUIRED")],
        "FORMULA_OR_UNIT_DRIFT",
    )


def test_ordinary_obligation_preserves_exact_defect_set_on_mutated_else():
    # Preserve historical HEAD defect set ({NEGATION_INVERSION} only, no extra drift)
    # for ordinary FACT obligation when exceptions=['ELSE 1'].
    index = EvidenceIndex(())
    for _, role in ROLES:
        index.obligation_evidence[role, "s", "o1"] = ResolvedEvidence(
            "s", "", 1, 1, None, None, CASE
        )
    decision, _ = evaluate_sources(
        [dict(id="s", text=CASE)],
        BatchSemanticExtractV2(
            core_definitions=[],
            formulas_and_grains=[
                dict(
                    id="r",
                    source_id="s",
                    mention_ids=["m"],
                    quote=CASE,
                    rule=formula(exceptions=("ELSE 1",)),
                )
            ],
            filters_and_exclusions=[],
            exceptions_and_boundaries=[],
            source_coverage=[dict(source_id="s", rule_ids=["r"])],
            intra_batch_conflicts=[],
            unresolved_subterms=[],
        ),
        {
            role: [
                SourceObligationInventory(
                    source_id="s",
                    obligations=[
                        dict(
                            id="o1",
                            kind="FACT",
                            source_span=CASE,
                            value_or_operator="x",
                            polarity="REQUIRED",
                        )
                    ],
                )
            ]
            for _, role in ROLES
        },
        {
            role: [
                SourceAuditVerdict(
                    source_id="s",
                    verdict="PASS",
                    dispositions=[dict(obligation_id="o1", disposition="COVERED", claim_ids=["r"])],
                )
            ]
            for _, role in ROLES
        },
        [role for _, role in ROLES],
        index,
        [],
    )
    assert {d.code for d in decision.defects_by_source["s"]} == {"NEGATION_INVERSION"}


@pytest.mark.parametrize("value", [
    "exclude cancelled orders", "1", "otherwise 0 or 1", "0 + 0", "exclude 0", "otherwise 0%",
])
def test_unrelated_exception(value):
    check(CASE, formula(), [("EXCEPTION", value, "REQUIRED")], "EXCEPTION_OMISSION")


@pytest.mark.parametrize("claim, code", [
    (formula(CASE.replace("ELSE 0", "ELSE 1")), "FORMULA_OR_UNIT_DRIFT"),
    (formula(CASE.replace(" ELSE 0", "")), "FORMULA_OR_UNIT_DRIFT"),
    (formula(condition="col = 'y'"), "FORMULA_OR_UNIT_DRIFT"),
    (formula(exceptions=("ELSE 0", "col = 'y'")), "NEGATION_INVERSION"),
])
def test_unproved_fallback(claim, code):
    check(CASE, claim, [("EXCEPTION", "0", "REQUIRED")], code)


def test_excluded_obligation_cannot_hide_an_invented_exception():
    claim = formula(exceptions=("ELSE 0", "col = 'y'"))
    check(CASE, claim, [("EXCEPTION", "0", "EXCLUDED")], "FORMULA_OR_UNIT_DRIFT")


def check_filter(source, assertion, conditions, call, expected=None):
    claim = rule(
        statement_type="filter", assertion=assertion, conditions=conditions, effective_from=None
    )
    check(source, claim, [("FORMULA", call, "REQUIRED")], expected)


def test_separate_annotation_in_assertion_and_split_conditions():
    check_filter(ROW, f"col <= {CALL} | {NOTE}", [f"col <= {CALL}", "值仅示例"], CALL)
    check_filter(ROW, f"col <= {CALL}", [f"col <= {CALL}"], CALL)


@pytest.mark.parametrize("candidate", [
    NOTE,
    ROW.replace("<=", "<"),
    ROW.replace("<=", ">="),
    ROW.replace("'x'", "'y'"),
    ROW.replace("%Y", "%y"),
    ROW + " NOW()",
    ROW + " COALESCE(x, 0)",
    f"col <= {CALL} || {NOTE} || x=1",
    ROW + " `extra`(x)",
    ROW.replace("时间", "其他"),
    ROW.replace("示例", "参考"),
    ROW.replace(" | 时间", " + 时间"),
    ROW.replace(CALL, f"{CALL} + {NOTE}"),
])
def test_changed_filter(candidate):
    check_filter(ROW, candidate, [candidate], CALL, "FORMULA_OR_UNIT_DRIFT")


def test_dropped_sibling_predicate_and_malformed_sql_fail_closed():
    multi = f"| flag = 'x' | col <= {CALL} | {NOTE} |"
    check_filter(
        multi, f"col <= {CALL} | {NOTE}", [f"col <= {CALL}"], CALL, "FORMULA_OR_UNIT_DRIFT"
    )
    check_filter(
        multi,
        f"flag = 'x' | col <= {CALL} | {NOTE}",
        ["flag = 'x'", f"col <= {CALL}"],
        CALL,
    )
    # Compound AND and IS NOT NULL sibling predicates must also fail closed when dropped.
    compound = f"| a = 1 AND b = 2 | col <= {CALL} | {NOTE} |"
    check_filter(
        compound, f"col <= {CALL} | {NOTE}", [f"col <= {CALL}"], CALL, "FORMULA_OR_UNIT_DRIFT"
    )
    not_null = f"| status IS NOT NULL | col <= {CALL} | {NOTE} |"
    check_filter(
        not_null, f"col <= {CALL} | {NOTE}", [f"col <= {CALL}"], CALL, "FORMULA_OR_UNIT_DRIFT"
    )
    malformed = f"| col <= {CALL} AND | {NOTE} |"
    check_filter(malformed, malformed, [malformed], CALL, "FORMULA_OR_UNIT_DRIFT")
