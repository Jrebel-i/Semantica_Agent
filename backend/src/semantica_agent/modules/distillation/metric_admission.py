"""Pure routing of verified metric claims. No asset creation or catalog access."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum

import sqlglot
from sqlglot import exp

from semantica_agent.modules.semantics.scoped import _check_dataset_expression

from .sql_variant_admission import (
    COMPILER_LIMIT_CODES,
    AdmittedSqlVariant,
    SqlVariantProofResult,
    is_missing_metadata,
)
from .sql_variant_admission import MISSING_PHYSICAL_CODES as MISSING_PHYSICAL_CODES

PENDING_DEGRADATION_CODES = MISSING_PHYSICAL_CODES | COMPILER_LIMIT_CODES

# Never copy arbitrary diagnostic text or unknown provider codes into a decision.
_REVIEW_CODES = frozenset(
    {
        "SOURCE_REJECTED",
        "TABLE_AMBIGUOUS",
        "TABLE_POLICY_DENIED",
        "TABLE_MISMATCH",
        "COLUMN_AMBIGUOUS",
        "FORMULA_REJECTED",
        "FILTER_REJECTED",
        "DIMENSION_REJECTED",
        "GRAIN_MISMATCH",
        "GRAIN_REJECTED",
        "LOGICAL_FIELD_COLLISION",
        "FIELD_CONFLICT",
        "CATALOG_CORRUPT",
        "SOURCE_DENIED",
    }
)


class AdmissionOutcome(StrEnum):
    EXECUTABLE = "executable"
    PENDING = "pending"
    CONFLICT = "conflict"
    REVIEW_REQUIRED = "review_required"


class ObligationDisposition(StrEnum):
    COMPILED_EXPRESSION = "compiled_expression"
    COMPILED_REQUIRED_FILTER = "compiled_required_filter"
    NON_EXECUTING_EXPLANATION = "non_executing_explanation"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True)
class SemanticObligation:
    """Identify the original claim by field and position without echoing its text."""

    kind: str
    index: int = 0
    disposition: ObligationDisposition = ObligationDisposition.UNRESOLVED

    @property
    def compiled(self) -> bool:
        return self.disposition in (
            ObligationDisposition.COMPILED_EXPRESSION,
            ObligationDisposition.COMPILED_REQUIRED_FILTER,
        )


@dataclass(frozen=True, slots=True)
class MetricAdmissionDecision:
    outcome: AdmissionOutcome
    reason_codes: tuple[str, ...]
    proven_constraints: tuple[SemanticObligation, ...]
    uncovered_obligations: tuple[SemanticObligation, ...]
    missing_metadata_codes: tuple[str, ...]
    blocking_codes: tuple[str, ...]
    dependencies: tuple[str, ...]

    @property
    def sql_eligible(self) -> bool:
        return self.outcome is AdmissionOutcome.EXECUTABLE

    @property
    def requires_knowledge_refs(self) -> bool:
        return self.outcome is AdmissionOutcome.PENDING


def _expression_constraints(admitted: AdmittedSqlVariant) -> tuple[str | None, str | None]:
    """Only whole-measure CASE and exact outer ROUND can discharge obligations."""
    _check_dataset_expression(
        admitted.logical_formula, admitted.logical_fields.values(), "expression.sql"
    )
    node = sqlglot.parse_one(admitted.logical_formula, read="presto").unnest()
    rounding = None
    if isinstance(node, exp.Round) and node.args.get("decimals") is not None:
        rounding = node.sql(dialect="presto")
        node = node.this.unnest()
    if isinstance(node, exp.Sum) and isinstance(node.this, exp.Case):
        case = node.this
        if (
            case.this is None
            and len(case.args["ifs"]) == 1
            and case.args.get("default") == exp.Literal.number(0)
        ):
            return case.args["ifs"][0].this.sql(dialect="presto"), rounding
    return None, rounding


def evaluate_metric_admission(
    proof: SqlVariantProofResult | None,
    *,
    conditions: Sequence[str] = (),
    exceptions: Sequence[str] = (),
    effective_from: str | None = None,
    effective_to: str | None = None,
    precision: str | None = None,
    unrecoverable_filter: bool = False,
    sibling_ambiguous: bool = False,
    explicit_grain_invalid: bool = False,
    business_conflict: bool = False,
    public_text_unsafe: bool = False,
    dependencies: Sequence[str] = (),
) -> MetricAdmissionDecision:
    """Route verified claims. None means no source evidence, never a failed catalog read.

    Conditions must match the admitted logical SQL exactly. Precision requires the
    equivalent full ROUND expression. Dependencies are caller-resolved metric refs.
    """
    missing = []
    blocking = []
    pending = []
    if business_conflict:
        blocking.append("BUSINESS_CONFLICT")
    if sibling_ambiguous:
        blocking.append("AMBIGUOUS_SIBLING_OWNER")
    if explicit_grain_invalid:
        blocking.append("GRAIN_REJECTED")
    if public_text_unsafe:
        blocking.append("PUBLIC_TEXT_UNSAFE")

    admitted = None
    if proof is None:
        missing.append("SOURCE_UNSPECIFIED")
    elif proof.is_admitted:
        admitted = proof.admitted
    else:
        if not proof.blockers or proof.admitted is not None:
            blocking.append("INVALID_PHYSICAL_PROOF")
        for blocker in proof.blockers:
            code = blocker.code
            if is_missing_metadata(blocker):
                missing.append(code)
            elif code in MISSING_PHYSICAL_CODES:
                # A missing partition column, for example, invalidates the catalog.
                blocking.append(code)
            elif code in PENDING_DEGRADATION_CODES:
                pending.append(code)
            else:
                blocking.append(code if code in _REVIEW_CODES else "INVALID_PHYSICAL_PROOF")

    obligations = []
    case_condition = rounding = None
    has_precision = precision not in (None, "", "不适用")
    if admitted is not None:
        try:
            case_condition, rounding = _expression_constraints(admitted)
        except (ValueError, sqlglot.errors.SqlglotError, RecursionError):
            blocking.append("INVALID_PHYSICAL_PROOF")
    for index, condition in enumerate(conditions):
        disposition = ObligationDisposition.UNRESOLVED
        if admitted and condition in admitted.required_filters:
            disposition = ObligationDisposition.COMPILED_REQUIRED_FILTER
        elif case_condition is not None and condition == case_condition:
            disposition = ObligationDisposition.COMPILED_EXPRESSION
        obligations.append(SemanticObligation("condition", index, disposition))
    if has_precision:
        disposition = (
            ObligationDisposition.COMPILED_EXPRESSION
            if precision == rounding
            else ObligationDisposition.UNRESOLVED
        )
        obligations.append(SemanticObligation("precision", disposition=disposition))
    obligations.extend(SemanticObligation("exception", i) for i in range(len(exceptions)))
    if effective_from:
        obligations.append(SemanticObligation("effective_from"))
    if effective_to:
        obligations.append(SemanticObligation("effective_to"))
    if unrecoverable_filter:
        obligations.append(SemanticObligation("unrecoverable_filter"))

    uncovered = tuple(item for item in obligations if not item.compiled)
    pending.extend(f"UNRESOLVED_{item.kind.upper()}" for item in uncovered)
    if business_conflict:
        outcome = AdmissionOutcome.CONFLICT
    elif blocking:
        outcome = AdmissionOutcome.REVIEW_REQUIRED
    elif missing or pending:
        outcome = AdmissionOutcome.PENDING
    else:
        outcome = AdmissionOutcome.EXECUTABLE
    return MetricAdmissionDecision(
        outcome=outcome,
        reason_codes=tuple(dict.fromkeys(blocking + missing + pending)),
        proven_constraints=tuple(item for item in obligations if item.compiled),
        uncovered_obligations=uncovered,
        missing_metadata_codes=tuple(dict.fromkeys(missing)),
        blocking_codes=tuple(dict.fromkeys(blocking)),
        dependencies=tuple(dict.fromkeys(dependencies)),
    )
