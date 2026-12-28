"""Offline Wave G1 admission through the pinned proof and routing interfaces."""

from dataclasses import FrozenInstanceError

import pytest

from semantica_agent.modules.distillation.metric_admission import (
    MISSING_PHYSICAL_CODES,
    PENDING_DEGRADATION_CODES,
    AdmissionOutcome,
    ObligationDisposition,
    evaluate_metric_admission,
)
from semantica_agent.modules.distillation.sql_variant_admission import (
    AdmissionBlocker,
    PhysicalOutcome,
    PinnedZoneBCatalog,
    SqlVariantProofResult,
    prove_sql_variant,
)


def prove(*, sources=("dw.orders",), candidates=(("id",),), extra=(), **changes):
    table = dict(
        table_fqn="lake.dw.orders",
        columns=["id", "amount", "state", "col"],
        grain_candidates=[list(row) for row in candidates],
    )
    catalog = PinnedZoneBCatalog.from_tables([table, *extra], b_snapshot_ref="snapshot")
    evidence = dict(
        domain="sales",
        metric_name="revenue",
        formula="SUM(amount)",
        source_tables=list(sources),
        grain_columns=["id"],
    )
    return prove_sql_variant(evidence | changes, catalog)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"sources": []}, "SOURCE_UNSPECIFIED"),
        ({"sources": ["订单明细"]}, "SOURCE_LOGICAL_ONLY"),
        ({"sources": ["业务.订单"]}, "SOURCE_LOGICAL_ONLY"),
        ({"sources": ["orders"]}, "SOURCE_LOGICAL_ONLY"),
        ({"sources": ["Sales details"]}, "SOURCE_LOGICAL_ONLY"),
        ({"sources": ["订单明细指标表"]}, "SOURCE_LOGICAL_ONLY"),
        ({"sources": ["lake.dw.absent"]}, "TABLE_NOT_FOUND"),
        ({"formula": "SUM(absent)"}, "COLUMN_NOT_FOUND"),
        ({"required_filters": ["absent = 1"]}, "COLUMN_NOT_FOUND"),
        ({"grain_columns": ["absent"]}, "COLUMN_NOT_FOUND"),
        ({"grain_columns": []}, "GRAIN_UNSPECIFIED"),
        ({"grain_columns": []}, "GRAIN_UNPROVEN"),
        ({"candidates": []}, "B_GRAIN_MISSING"),
    ],
)
def test_missing_metadata_is_pending(changes, code):
    proof = prove(**changes)
    decision = evaluate_metric_admission(proof)
    assert proof.outcome is PhysicalOutcome.MISSING_METADATA
    assert code in decision.missing_metadata_codes
    assert code in MISSING_PHYSICAL_CODES
    assert decision.outcome is AdmissionOutcome.PENDING
    assert decision.requires_knowledge_refs and not decision.sql_eligible
    assert not decision.blocking_codes


@pytest.mark.parametrize(
    "source",
    [
        "orders;",
        "订单--",
        "orders/*x*/",
        "'orders'",
        '"orders"',
        "`orders`",
        "dw..orders",
        "a.b.c.d",
        "dw.orders o",
        "SELECT orders",
        "orders\u200b",
        "orders()",
    ],
)
def test_malformed_sources_never_degrade(source):
    decision = evaluate_metric_admission(prove(sources=["订单", source]))
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert decision.blocking_codes == ("SOURCE_REJECTED",)


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        ({"grain_columns": ["state"]}, "GRAIN_MISMATCH"),
        ({"grain_columns": ["state"], "sources": ["dw.orders", "订单"]}, "GRAIN_MISMATCH"),
        ({"grain_columns": ["state"], "formula": "MEDIAN(amount)"}, "GRAIN_MISMATCH"),
        ({"formula": "MEDIAN(amount)", "required_filters": ["state = 1 --"]}, "FILTER_REJECTED"),
        ({"sources": ["dw.orders", "dw.returns"], "formula": "SUM(amount);"}, "FORMULA_REJECTED"),
        ({"grain_columns": ["state", "absent"]}, "GRAIN_MISMATCH"),
        ({"grain_columns": ["id + 1"]}, "GRAIN_REJECTED"),
        ({"candidates": [["bad column"]], "grain_columns": []}, "GRAIN_MISMATCH"),
        ({"extra": [dict(table_fqn="other.dw.orders", columns=["id"])]}, "TABLE_AMBIGUOUS"),
        ({"sources": [], "formula": "SUM(amount);"}, "FORMULA_REJECTED"),
        ({"sources": ["订单"], "required_filters": ["state = 1 --"]}, "FILTER_REJECTED"),
    ],
)
def test_integrity_errors_dominate_pending(changes, code):
    proof = prove(**changes)
    assert proof.outcome is PhysicalOutcome.UNSAFE_OR_AMBIGUOUS
    decision = evaluate_metric_admission(proof, exceptions=["exception"])
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert code in decision.blocking_codes
    assert not decision.sql_eligible and not decision.requires_knowledge_refs


DENIED = dict(table_fqn="lake.dw.excluded", query_policy="excluded")


@pytest.mark.parametrize("sources", [[], ["订单明细指标表"]])
@pytest.mark.parametrize(
    "changes",
    [
        {"formula": "SUM(dw.excluded.amount)"},
        {"formula": "SUM(excluded.amount)"},
        {"required_filters": ["dw.excluded.state = 1"]},
        {"dimension_columns": ["dw.excluded.state"]},
        {"grain_columns": ["dw.excluded.id"]},
    ],
)
def test_qualifiers_enforce_policy_without_a_declared_physical_source(sources, changes):
    proof = prove(sources=sources, extra=[DENIED], **changes)
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert proof.blockers[0].code == "TABLE_POLICY_DENIED"
    assert decision.missing_metadata_codes == (
        "SOURCE_LOGICAL_ONLY" if sources else "SOURCE_UNSPECIFIED",
    )


def test_ambiguous_qualifier_requires_review_without_declared_source():
    other = dict(table_fqn="other.dw.orders", columns=["id"])
    proof = prove(sources=[], formula="SUM(dw.orders.amount)", extra=[other])
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert decision.blocking_codes == ("TABLE_AMBIGUOUS",)


def test_multiple_qualifiers_preserve_independent_review_reasons():
    other = dict(table_fqn="other.dw.orders", columns=["id"])
    proof = prove(
        sources=[],
        extra=[other, DENIED],
        formula="SUM(dw.excluded.amount)",
        dimension_columns=["dw.orders.state"],
    )
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert decision.blocking_codes == ("TABLE_POLICY_DENIED", "TABLE_AMBIGUOUS")
    assert decision.missing_metadata_codes == ("SOURCE_UNSPECIFIED",)


def test_policy_denial_precedes_missing_table_and_is_deduplicated():
    proof = prove(
        sources=["dw.absent", "dw.excluded"], extra=[DENIED], formula="SUM(dw.excluded.amount)"
    )
    assert evaluate_metric_admission(proof).outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert [b.code for b in proof.blockers] == ["TABLE_POLICY_DENIED", "TABLE_NOT_FOUND"]


def test_multi_source_checks_grain_and_partition_on_each_resolved_table():
    returns = dict(table_fqn="lake.dw.returns", columns=["id"], partition_columns=["absent"])
    proof = prove(
        sources=["dw.orders", "dw.absent", "dw.returns"],
        extra=[returns],
        grain_columns=["dw.orders.state", "dw.returns.id"],
    )
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert set(decision.blocking_codes) == {"GRAIN_MISMATCH", "COLUMN_NOT_FOUND"}
    assert set(decision.missing_metadata_codes) == {"B_GRAIN_MISSING", "TABLE_NOT_FOUND"}
    assert "MULTI_SOURCE_UNSUPPORTED" in decision.reason_codes
    assert any(b.location == "partition" for b in proof.blockers)


@pytest.mark.parametrize(
    "changes",
    [
        {"grain_columns": ["orders.state"]},
        {"candidates": [["bad column"]]},
        {"candidates": [["unknown"]]},
        {"candidates": [["id", "id"]]},
    ],
)
def test_missing_second_table_cannot_hide_grain_errors(changes):
    proof = prove(sources=["dw.orders", "dw.absent"], **changes)
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert decision.blocking_codes == ("GRAIN_MISMATCH",)


@pytest.mark.parametrize(
    ("formula", "code"),
    [
        ("SUM(", "FORMULA_REJECTED"),
        ("SUM('unclosed)", "FORMULA_REJECTED"),
        ("SUM(amount,)", "FORMULA_REJECTED"),
        ("SUM(amount) OR 1 = 1", "FORMULA_REJECTED"),
        ("SUM(CASE WHEN state = 1 amount ELSE 0 END)", "FORMULA_REJECTED"),
        ("SUM(amount) -- comment", "FORMULA_REJECTED"),
        ("SUM(amount); DROP TABLE t", "FORMULA_REJECTED"),
        ("DELETE FROM t WHERE id = 1", "FORMULA_REJECTED"),
        ("SUM((SELECT x FROM t))", "FORMULA_REJECTED"),
        ("COUNT(DISTINCT wrong_tbl.x)", "TABLE_MISMATCH"),
        ("SUM(amount) OVER (PARTITION BY wrong_tbl.state)", "TABLE_MISMATCH"),
        ("COUNT(DISTINCT dw.excluded.amount)", "TABLE_POLICY_DENIED"),
    ],
)
def test_invalid_formula_never_counts_as_a_compiler_limitation(formula, code):
    proof = prove(formula=formula, extra=[DENIED])
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert code in decision.blocking_codes
    assert "FORMULA_UNSUPPORTED" not in decision.reason_codes


@pytest.mark.parametrize(
    "source",
    [
        "orders ORDER BY state",
        "Order details",
        "a; DROP TABLE b",
        "dw․excluded",
        "ｄｗ．ｅｘｃｌｕｄｅｄ",
    ],
)
def test_sql_and_compatibility_names_cannot_be_logical_sources(source):
    decision = evaluate_metric_admission(prove(sources=[source], extra=[DENIED]))
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert decision.blocking_codes == ("SOURCE_REJECTED",)


@pytest.mark.parametrize("policy", ["queryable", "excluded"])
def test_unicode_dotted_label_cannot_casefold_to_a_catalog_table(policy):
    row = dict(table_fqn="lake.dw.strasse", columns=["id"], query_policy=policy)
    decision = evaluate_metric_admission(prove(sources=["dw.straße"], extra=[row]))
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert decision.blocking_codes == ("SOURCE_REJECTED",)


@pytest.mark.parametrize("expression", ["SUM(", "SUM(unknown)", "SELECT 1"])
def test_invalid_admitted_expression_requires_review_even_without_obligations(expression):
    proof = prove()
    proof.admitted.logical_formula = expression
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert decision.blocking_codes == ("INVALID_PHYSICAL_PROOF",)


@pytest.mark.parametrize("other", [[], ["订单"], ["dw.orders"], ["dw.absent"]])
def test_denied_sources_block_even_with_other_missing_or_unsupported_sources(other):
    decision = evaluate_metric_admission(prove(sources=[*other, "dw.excluded"], extra=[DENIED]))
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert "TABLE_POLICY_DENIED" in decision.blocking_codes


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"formula": "MEDIAN(amount)"}, "FORMULA_UNSUPPORTED"),
        ({"formula": "COUNT(DISTINCT col)"}, "FORMULA_UNSUPPORTED"),
        ({"formula": "SUM(amount) OVER (ORDER BY id)"}, "FORMULA_UNSUPPORTED"),
        ({"formula": "SUM(amount) OVER (PARTITION BY state)"}, "FORMULA_UNSUPPORTED"),
        ({"formula": "SUM(amount) / COUNT(id)"}, "FORMULA_UNSUPPORTED"),
        (
            {
                "sources": ["dw.orders", "dw.returns"],
                "extra": [
                    dict(table_fqn="lake.dw.returns", columns=["id"], grain_candidates=[["id"]])
                ],
            },
            "MULTI_SOURCE_UNSUPPORTED",
        ),
    ],
)
def test_compiler_limits_are_pending_but_are_not_missing_metadata(changes, reason):
    decision = evaluate_metric_admission(prove(**changes))
    assert decision.outcome is AdmissionOutcome.PENDING
    assert decision.reason_codes == (reason,)
    assert not decision.missing_metadata_codes
    assert reason in PENDING_DEGRADATION_CODES
    assert PENDING_DEGRADATION_CODES.isdisjoint(
        {"SOURCE_REJECTED", "FORMULA_REJECTED", "FILTER_REJECTED"}
    )


def test_two_part_resolution_and_exact_filter_coverage_ignore_optional_dimensions():
    proof = prove(required_filters=["state = 'A'"], dimension_columns=["absent"])
    assert proof.admitted.source_table_fqn == "lake.dw.orders"
    decision = evaluate_metric_admission(
        proof, conditions=["state = 'A'"], precision="不适用", dependencies=["metric:sales__base"]
    )
    assert decision.outcome is AdmissionOutcome.EXECUTABLE
    assert decision.sql_eligible and not decision.reason_codes
    assert decision.dependencies == ("metric:sales__base",)
    assert (
        decision.proven_constraints[0].disposition is ObligationDisposition.COMPILED_REQUIRED_FILTER
    )
    with pytest.raises(FrozenInstanceError):
        decision.outcome = AdmissionOutcome.PENDING


def test_only_the_exact_compiled_case_predicate_counts():
    proof = prove(formula="SUM(CASE WHEN state = 'A' THEN amount ELSE 0 END)")
    assert proof.is_admitted
    decision = evaluate_metric_admission(proof, conditions=["state = 'A'"])
    assert decision.sql_eligible
    assert decision.proven_constraints[0].disposition is ObligationDisposition.COMPILED_EXPRESSION
    assert not evaluate_metric_admission(proof, conditions=["state = 'a'"]).sql_eligible


def test_precision_requires_the_full_equivalent_rounded_expression():
    # Exercise the admitted result interface independently of the G1c parser expansion.
    proof = prove()
    expression = "ROUND(SUM(amount), 2)"
    proof.admitted.logical_formula = expression
    assert evaluate_metric_admission(proof, precision=expression).sql_eligible
    assert not evaluate_metric_admission(proof, precision="ROUND(SUM(amount), 3)").sql_eligible


@pytest.mark.parametrize(
    ("kwargs", "kind"),
    [
        ({"conditions": ["state = 'a'"]}, "condition"),
        ({"exceptions": ["state = 'A'"]}, "exception"),
        ({"effective_from": "2026-01-01"}, "effective_from"),
        ({"effective_to": "2026-12-31"}, "effective_to"),
        ({"precision": "两位小数"}, "precision"),
        ({"unrecoverable_filter": True}, "unrecoverable_filter"),
    ],
)
def test_notes_and_unrelated_filters_never_cover_mandatory_obligations(kwargs, kind):
    proof = prove(required_filters=["state = 'A'"], explanatory_notes=["state = 'a'"])
    decision = evaluate_metric_admission(proof, **kwargs)
    assert decision.outcome is AdmissionOutcome.PENDING
    assert [item.kind for item in decision.uncovered_obligations] == [kind]
    assert not decision.proven_constraints


@pytest.mark.parametrize(
    "flag", ["public_text_unsafe", "sibling_ambiguous", "explicit_grain_invalid"]
)
def test_conflict_dominates_review_and_missing_preserving_independent_reasons(flag):
    proof = prove(sources=["dw.absent"])
    review = evaluate_metric_admission(proof, **{flag: True})
    assert review.outcome is AdmissionOutcome.REVIEW_REQUIRED
    conflict = evaluate_metric_admission(
        proof, business_conflict=True, exceptions=["private detail"], **{flag: True}
    )
    assert conflict.outcome is AdmissionOutcome.CONFLICT
    assert conflict.blocking_codes == ("BUSINESS_CONFLICT", *review.blocking_codes)
    assert conflict.missing_metadata_codes == ("TABLE_NOT_FOUND",)
    assert conflict.uncovered_obligations[0].kind == "exception"
    assert all(text not in repr(conflict) for text in ("private detail", "dw.absent", "snapshot"))


def test_invalid_expression_proof_never_hides_a_business_conflict():
    proof = prove()
    proof.admitted.logical_formula = "SUM("
    decision = evaluate_metric_admission(proof, conditions=["state = 'A'"], business_conflict=True)
    assert decision.outcome is AdmissionOutcome.CONFLICT
    assert "INVALID_PHYSICAL_PROOF" in decision.blocking_codes


def test_absent_proof_differs_from_invalid_or_corrupt_proof():
    assert evaluate_metric_admission(None).outcome is AdmissionOutcome.PENDING
    proof = SqlVariantProofResult()
    assert evaluate_metric_admission(proof).outcome is AdmissionOutcome.REVIEW_REQUIRED
    for code in ("COLUMN_NOT_FOUND", "CATALOG_CORRUPT", "untrusted value"):
        proof.blockers = [
            AdmissionBlocker(code=code, location="partition", message="private detail")
        ]
        decision = evaluate_metric_admission(proof)
        assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
        assert "private detail" not in repr(decision) and "untrusted value" not in repr(decision)


@pytest.mark.parametrize(
    ("sources", "formula"),
    [
        (["dw.returns"], "SUM(dw.returns.amount)"),
        (["dw.returns", "dw.absent"], "SUM(dw.returns.amount)"),
        ([], "SUM(dw.returns.amount)"),
        (["dw.returns"], "MEDIAN(dw.returns.amount)"),
    ],
)
def test_ambiguous_columns_require_review_regardless_of_sources_or_compiler(sources, formula):
    dup = dict(
        table_fqn="lake.dw.returns",
        columns=["id", "amount", "AMOUNT"],
        grain_candidates=[["id"]],
    )
    proof = prove(sources=sources, extra=[dup], formula=formula)
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert "COLUMN_AMBIGUOUS" in decision.blocking_codes


@pytest.mark.parametrize("formula", ["SUM(,amount)", "COUNT(amount,,id)", "COUNT(DISTINCT)"])
def test_malformed_empty_argument_formulas_rejected_not_pending(formula):
    proof = prove(formula=formula)
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert "FORMULA_REJECTED" in decision.blocking_codes
    assert "FORMULA_UNSUPPORTED" not in decision.reason_codes


@pytest.mark.parametrize(
    "label",
    [
        "SHOW TABLES",
        "orders FOR SHARE",
        "START TRANSACTION",
        "RESET ROLE",
        "RESET 角色",
        "SAVEPOINT sp",
        "DISCARD PLANS",
        "CHECKPOINT",
        "ANALYSE orders",
        "FLUSH PRIVILEGES",
        "SHUTDOWN",
        "dw.ex\u0441luded",
    ],
)
def test_sql_fragments_and_homoglyph_spoofs_rejected_not_logical(label, caplog):
    with caplog.at_level("WARNING", logger="sqlglot"):
        proof = prove(sources=[label])
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert "SOURCE_REJECTED" in decision.blocking_codes
    assert "SOURCE_LOGICAL_ONLY" not in decision.reason_codes
    assert not caplog.records


@pytest.mark.parametrize(
    "sources", [["dw.returns"], ["dw.returns", "dw.absent"], ["dw.returns", "dw.other"], []]
)
@pytest.mark.parametrize("col", ["dw.returns.amount", "amount"])
@pytest.mark.parametrize("loc", ["dimension_columns", "grain_columns"])
def test_ambiguous_dimension_and_grain_columns_require_review_across_all_source_modes(
    sources, col, loc
):
    dup = dict(
        table_fqn="lake.dw.returns",
        columns=["id", "amount", "AMOUNT"],
        grain_candidates=[["id"]],
    )
    other = dict(
        table_fqn="lake.dw.other",
        columns=["id"],
        grain_candidates=[["id"]],
    )
    proof = prove(
        sources=sources,
        extra=[dup, other],
        formula="MEDIAN(dw.returns.id)",
        **{loc: [col]},
    )
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is AdmissionOutcome.REVIEW_REQUIRED
    assert "COLUMN_AMBIGUOUS" in decision.blocking_codes


@pytest.mark.parametrize(
    ("returns_cols", "grain_cols", "expected_outcome"),
    [
        (["id"], ["state"], AdmissionOutcome.REVIEW_REQUIRED),
        (["id", "state"], ["state"], AdmissionOutcome.REVIEW_REQUIRED),
        (["id", "return_id"], ["id"], AdmissionOutcome.PENDING),
    ],
)
def test_unqualified_grain_conflicts_detected_across_two_resolved_tables(
    returns_cols, grain_cols, expected_outcome
):
    returns = dict(
        table_fqn="lake.dw.returns",
        columns=returns_cols,
        grain_candidates=[["id"]],
    )
    proof = prove(
        sources=["dw.orders", "dw.returns"],
        extra=[returns],
        grain_columns=grain_cols,
    )
    decision = evaluate_metric_admission(proof)
    assert decision.outcome is expected_outcome
    if expected_outcome is AdmissionOutcome.REVIEW_REQUIRED:
        assert "GRAIN_MISMATCH" in decision.blocking_codes
