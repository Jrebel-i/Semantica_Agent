"""Eligibility for local semantic failures and publication provenance checks."""

from collections.abc import Iterable, Mapping

SUBSTANTIVE_DEFECT_CODES = frozenset(
    {
        "MISSING_OBLIGATION",
        "UNSUPPORTED_CLAIM",
        "NEGATION_INVERSION",
        "CONDITION_OMISSION",
        "EXCEPTION_OMISSION",
        "TEMPORAL_DRIFT",
        "SCOPE_DRIFT",
        "FORMULA_OR_UNIT_DRIFT",
        "CLASSIFICATION_LOSS",
        "UNRESOLVED_REFERENCE",
    }
)
HARD_BLOCKER_CODES = frozenset(
    {
        "DOC_SENSITIVE_CONTENT",
        "MODEL_POLICY_INVALID",
        "PHYSICAL_LEAK",
        "SEMANTIC_AUDIT_FAILED",
        "PARSER_WARNING",
        "INCOMPLETE",
        "CROSS_PIECE_SEMANTIC_DEFECT",
        "FABRICATED_MAPPING_BLOCKED",
    }
)


def _allowed(codes: list) -> bool:
    return bool(codes) and all(
        isinstance(code, str)
        and code in SUBSTANTIVE_DEFECT_CODES
        and code not in HARD_BLOCKER_CODES
        for code in codes
    )


def stage1_defect_codes(entry: object) -> frozenset[str]:
    """Return an empty set if any code or its source attribution is unsafe."""
    if not isinstance(entry, dict):
        return frozenset()
    key = entry.get("source_id")
    if not isinstance(key, str) or not key.strip() or "source_ids" in entry:
        return frozenset()
    if entry.get("verifier_verdict") == "INCOMPLETE":
        return frozenset()
    codes = [entry["code"]] if "code" in entry else []
    for field in ("codes", "defect_codes", "findings", "defects"):
        values = entry.get(field, [])
        if not isinstance(values, list):
            return frozenset()
        for value in values:
            if field in ("findings", "defects") and isinstance(value, dict):
                if "source_ids" in value or value.get("source_id", key) != key:
                    return frozenset()
                value = value.get("code")
            codes.append(value)
    return frozenset(codes) if _allowed(codes) else frozenset()


def stage1_entry_quarantinable(entry: object) -> bool:
    return bool(stage1_defect_codes(entry))


def stage2_reason_quarantinable(reason: object) -> bool:
    if isinstance(reason, str):
        for prefix in ("核验未通过 · ", "修复未通过 · "):
            if reason.startswith(prefix):
                return _allowed([code.strip() for code in reason[len(prefix) :].split(",")])
    return False


def valid_coordinates(start, end, left, right) -> bool:
    """Closed, positive line numbers with optional half-open offsets on one line."""
    if type(start) is not int or type(end) is not int or not 1 <= start <= end:
        return False
    return (left is None and right is None) or (
        start == end and type(left) is int and type(right) is int and 0 <= left < right
    )


def valid_span(row: object) -> bool:
    return (
        isinstance(row, dict)
        and isinstance(row.get("section_id"), str)
        and bool(row["section_id"].strip())
        and valid_coordinates(
            row.get("start_line"),
            row.get("end_line"),
            row.get("start_offset"),
            row.get("end_offset"),
        )
    )


def spans_overlap(a: dict, b: dict) -> bool:
    """Line numbers are document-global. Only single-line offsets are half-open."""
    if a["end_line"] < b["start_line"] or b["end_line"] < a["start_line"]:
        return False
    if a.get("start_offset") is None or b.get("start_offset") is None:
        return True
    return a["start_offset"] < b["end_offset"] and b["start_offset"] < a["end_offset"]


def provenance_closed(
    published_source_ids: Iterable[str], quarantined_source_ids: Iterable[str]
) -> bool:
    return set(quarantined_source_ids).isdisjoint(published_source_ids)


def blocks_auto_approval(pending_items: Iterable) -> bool:
    for item in pending_items:
        if isinstance(item, Mapping):
            status, substantive = item.get("status"), item.get("substantive")
        else:
            status, substantive = getattr(item, "status", None), getattr(item, "substantive", None)
        if status == "QUARANTINED" and substantive is not False:
            return True
    return False
