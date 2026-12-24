"""Closed diagnostic vocabularies for semantic model calls."""

import re
from typing import get_args

from pydantic import ValidationError
from pydantic_core import ErrorType

_SCHEMA_ERRORS = frozenset(get_args(ErrorType))
_SCHEMA_FIELDS = frozenset(
    """sources claims rows refs lines ref evidence domain scope unresolved temporal_change
    unresolved_reason questions claim type claim_index pending
    mentions mention_id section_id normalized_term summary_claim statement_type triage_category
    mention_role business_domain applicable_scope effective_from effective_to conditions exceptions
    unresolved_terms matched_entity_ref start_line end_line start_offset end_offset candidates
    candidate_id term summary proposed_table_ref proposed_column proposed_predicate source_coverage
    source_id disposition mention_ids skip_reason unresolved_items reason business_questions
    question_id category question impact left_line left_quote right_line right_quote inventories
    obligations id kind polarity source_span value_or_operator applies_to obligation_id claim_ids
    verdicts verdict dispositions defects code severity quote claim_id detail repair_hints relations
    left_id right_id relation physical_evidence formula formula_span source_tables grain_columns
    dimensions filters expression core_definitions formulas_and_grains filters_and_exclusions
    exceptions_and_boundaries intra_batch_conflicts unresolved_subterms rule rule_ids pending_reason
    exclusion_basis difference target object assertion unit precision grain metric_names""".split()
)
_V3_CODES = frozenset(
    """INVALID_LINE_ORDER INVALID_SOURCE INVALID_FRAGMENT UNKNOWN_SOURCE UNKNOWN_REF
INVALID_RANGE INVALID_EVIDENCE INVALID_QUESTION_LINE UNGROUNDED_LITERAL MISSING_EVIDENCE
UNKNOWN_ALIAS INVALID_ALIASES FOREIGN_EVIDENCE EVIDENCE_TOO_LONG INVALID_SKIP MISSING_DISPOSITION
SAME_QUESTION_LINE INVALID_SOURCE_OWNERSHIP INVALID_ROUTE FOREIGN_QUESTION_OWNER
INVALID_TEMPORAL_ROUTE INCOMPLETE_TEMPORAL_ROUTE INVALID_PENDING INVALID_CLAIM_INDEX
INVALID_PATCH INVALID_CANDIDATE_COUNT MISSING_CLAIMS
DUPLICATE_JSON_FIELD INVALID_JSON_CONSTANT""".split()
)
_PATCH_DIAGNOSTICS = frozenset(
    {
        "patch_target_coverage",
        "patch_unauthorized_write",
        "patch_conflicting_write",
        "patch_conflicting_resolution",
        "patch_duplicate_question",
        "patch_invalid_attribution",
        "patch_no_effect",
    }
)

_PATCH_LEGACY_CODES = {
    "INVALID_TARGET_COVERAGE": "patch_target_coverage",
    "FORBIDDEN_WRITE": "patch_unauthorized_write",
    "FOREIGN_SOURCE": "patch_invalid_attribution",
    "FOREIGN_QUESTION": "patch_invalid_attribution",
    "INVALID_TARGET": "patch_unauthorized_write",
    "CONFLICTING_WRITE": "patch_conflicting_write",
    "CONFLICTING_RESOLUTION": "patch_conflicting_resolution",
    "DUPLICATE_QUESTION": "patch_duplicate_question",
    "NO_EFFECT": "patch_no_effect",
    "INEFFECTIVE_PATCH": "patch_no_effect",
}


_MESSAGES = {
    **{code: code.lower() for code in _V3_CODES},
    "引文不属于冻结来源": "quote_mismatch",
    "无效行范围": "invalid_range",
    "覆盖范围不符": "coverage_range_mismatch",
    "来源覆盖": "coverage_incomplete",
    "来源缺失": "coverage_incomplete",
    "来源关联不完整": "coverage_incomplete",
    "规则与来源映射不符": "rule_source_mismatch",
    "缺少来源去向": "missing_source_disposition",
    "无效提及关联": "invalid_mention_link",
    "提及覆盖不完整": "incomplete_mention_coverage",
    "义务关联不完整": "incomplete_obligation_link",
    "无效通过裁决": "invalid_pass_verdict",
    "义务引用重复或越界": "invalid_obligation_ref",
    "缺陷等级与代码不符": "defect_severity_mismatch",
    "缺少去向依据": "missing_disposition_reason",
    "重复或无效提及": "invalid_mention_ref",
    "业务问题缺少有效证据": "invalid_question_evidence",
    "重复来源": "duplicate_source",
    "来源范围重叠": "overlapping_source_range",
    "编号重复": "duplicate_id",
    "重复义务": "duplicate_obligation",
    "锚点无效": "invalid_anchor",
    "锚点越界": "invalid_anchor",
    "缺陷关联越界": "defect_claim_oob",
    "缺陷指向无效规则": "defect_claim_oob",
    "义务关联越界": "disposition_claim_oob",
    "义务指向无效规则": "disposition_claim_oob",
    "PHYSICAL_LEAK": "physical_leak",
    "物理证据归属无效": "physical_evidence_owner",
    "物理公式不符": "physical_formula_mismatch",
    "筛选依据不符": "physical_filter_mismatch",
    "物理表达式无法解析": "invalid_physical_expression",
    "引用越界": "reference_oob",
    "目标无效": "target_mismatch",
    "模型响应结构无效": "invalid_structure",
    "网关响应结构无效": "invalid_structure",
    "网关响应缺少候选结果": "invalid_structure",
    "JSON": "invalid_json",
}
_REPAIR_CORRECTION_CODES = _PATCH_DIAGNOSTICS | frozenset(_MESSAGES.values())
_LIMITS = {
    "模型响应超过传输上限": "output_limit:wire_bytes",
    "模型响应体超过允许字节上限": "output_limit:wire_bytes",
    "模型响应触发长度截断": "output_limit:finish_reason_length",
    "模型输出超出预留上限": "output_limit:completion_tokens",
    "模型响应超过配置的字节上限": "output_limit:content_bytes",
    "模型输出超过允许字节上限": "output_limit:content_bytes",
}


_CAPACITY_REASONS = {
    "finish_length": "output_limit:finish_reason_length",
    "content_bytes": "output_limit:content_bytes",
    "wire_bytes": "output_limit:wire_bytes",
}
_EXC_NAMES = frozenset(
    {
        "ValidationError",
        "ValueError",
        "TypeError",
        "KeyError",
        "IndexError",
        "InvalidResponse",
        "OutputCapacityError",
        "BudgetError",
        "ResponseBudgetError",
        "DualModelCallError",
    }
)
_LOG_FIELDS = (
    "run_id",
    "call_id",
    "stage",
    "role",
    "model",
    "reason_tag",
    "error_reason",
    "finish_reason",
    "prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
    "content_bytes",
    "wire_bytes",
)


def is_repair_correction_code(reason: str | None) -> bool:
    if not isinstance(reason, str):
        return False
    if reason in _REPAIR_CORRECTION_CODES:
        return True
    if not reason.startswith("schema:") or len(reason) > 64:
        return False
    parts = reason.split(":")
    if len(parts) not in (2, 3) or parts[1] not in _SCHEMA_ERRORS:
        return False
    if len(parts) == 3:
        fields = parts[2].split(".")
        if not fields or any(field not in _SCHEMA_FIELDS for field in fields):
            return False
    return True


def format_diagnostic_fields(fields: dict[str, object]) -> str:
    parts = []
    for key in _LOG_FIELDS:
        if key not in fields:
            continue
        value = fields[key]
        if value is None:
            continue
        if type(value) is int:
            parts.append(f"{key}={value}")
        elif isinstance(value, str):
            cleaned = re.sub(r"[\r\n\t\s]+", "_", value.strip())
            if cleaned:
                parts.append(f"{key}={cleaned[:128]}")
    return " ".join(parts)


def classify_validation_error(exc: Exception) -> str:
    diagnostic_code = getattr(exc, "diagnostic_code", None)
    if diagnostic_code in _PATCH_DIAGNOSTICS:
        return diagnostic_code
    if isinstance(exc, ValidationError):
        errors = exc.errors(include_input=False, include_url=False)
        if errors and errors[0]["type"] == "value_error":
            code = str(errors[0].get("ctx", {}).get("error", ""))
            if code in _V3_CODES:
                return _MESSAGES[code]
        if errors and errors[0]["type"] in _SCHEMA_ERRORS:
            first = errors[0]
            loc = first["loc"]
            if first["type"] == "extra_forbidden":
                loc = loc[:-1]
            fields = [part for part in loc if part in _SCHEMA_FIELDS]
            path = ":" + ".".join(fields) if fields else ""
            return f"schema:{first['type']}{path}"[:64]
        return "validation_error:ValidationError"
    name = type(exc).__name__
    if name == "OutputCapacityError":
        reason = getattr(exc, "reason", None)
        if reason in _CAPACITY_REASONS:
            return _CAPACITY_REASONS[reason]
        return "output_limit:capacity"
    if name in ("BudgetError", "ResponseBudgetError", "DualModelCallError"):
        diagnostic = getattr(exc, "diagnostic", None)
        if isinstance(diagnostic, dict) and diagnostic.get("reason") in (
            set(_LIMITS.values()) | {"usage_overrun", "budget_exhausted"}
        ):
            return diagnostic["reason"]
        code = getattr(exc, "code", None)
        if code == "MIGRATION_MODEL_INVALID_JSON":
            return "invalid_json"
        if code == "MIGRATION_MODEL_INVALID_RESPONSE":
            return "invalid_structure"
        if code == "MODEL_USAGE_OVERRUN":
            return "usage_overrun"
        if code == "MIGRATION_BUDGET_EXHAUSTED":
            return "budget_exhausted"
        if name != "DualModelCallError" or code == "MIGRATION_MODEL_OUTPUT_LIMIT":
            return _LIMITS.get(str(exc), "budget_error")
    if isinstance(exc, ValueError):
        message = str(exc)
        code = message.partition(" ")[0]
        if code in _PATCH_LEGACY_CODES:
            return _PATCH_LEGACY_CODES[code]
        if code in _V3_CODES:
            return _MESSAGES[code]
        for fragment, reason in _MESSAGES.items():
            if fragment not in _V3_CODES and fragment in message:
                return reason
    if name not in _EXC_NAMES:
        name = "Exception"
    return f"validation_error:{name}"[:64]


def extract_usage_metrics(
    usage: dict | None,
    *,
    finish_reason: str | None = None,
    content_bytes: int | None = None,
    wire_bytes: int | None = None,
) -> dict[str, int | str]:
    usage = usage if isinstance(usage, dict) else {}
    details = usage.get("completion_tokens_details")
    reasoning = details.get("reasoning_tokens") if isinstance(details, dict) else None
    if type(reasoning) is not int or reasoning < 0:
        reasoning = usage.get("reasoning_tokens")
    counts = dict(
        prompt_tokens=usage.get("prompt_tokens"),
        completion_tokens=usage.get("completion_tokens"),
        reasoning_tokens=reasoning,
        content_bytes=content_bytes,
        wire_bytes=wire_bytes,
    )
    metrics: dict[str, int | str] = {k: v for k, v in counts.items() if type(v) is int and v >= 0}
    if type(finish_reason) is str and finish_reason in (
        "stop",
        "length",
        "content_filter",
        "tool_calls",
        "function_call",
    ):
        metrics["finish_reason"] = finish_reason
    return metrics
