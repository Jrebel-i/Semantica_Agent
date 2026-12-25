"""Pure deterministic classification of discovered target occurrences."""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from semantica_agent.semantic_audit.grounding import validate_public_content
from semantica_agent.semantic_audit.public_text import unsafe_public_text

TRIAGE_VERSION = "d4-target-triage-v1"
ELIGIBLE = "ELIGIBLE"
REQUIRE_DISPLAY_LABEL = "REQUIRE_DISPLAY_LABEL"
PHYSICAL_ONLY = "PHYSICAL_ONLY"
NAVIGATION_ONLY = "NAVIGATION_ONLY"
REVIEW_REQUIRED = "REVIEW_REQUIRED"
_DISPOSITIONS = frozenset(
    {ELIGIBLE, REQUIRE_DISPLAY_LABEL, PHYSICAL_ONLY, NAVIGATION_ONLY, REVIEW_REQUIRED}
)
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_SNAKE = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+(?:\.[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+)*$"
)
_EMBEDDED_PHYSICAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+|[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]+)(?![A-Za-z0-9_])"
)
_CODE_SPAN_ONLY = re.compile(
    r"^\s*(?:`[^`\r\n]+`|[A-Za-z_][A-Za-z0-9_.]*(?:\s*,\s*[A-Za-z_][A-Za-z0-9_.]*)*)\s*$"
)


@dataclass(frozen=True)
class TargetTriageDecision:
    disposition: str
    reason_codes: tuple[str, ...]
    mention_ids: tuple[str, ...]
    decision_digest: str
    classifier_version: str = TRIAGE_VERSION

    def as_dict(self) -> dict[str, Any]:
        return {
            "classifier_version": self.classifier_version,
            "disposition": self.disposition,
            "reason_codes": list(self.reason_codes),
            "mention_ids": list(self.mention_ids),
            "decision_digest": self.decision_digest,
        }

    def as_local_dict(self, key: str, local_mention_ids: list[str]) -> dict[str, Any]:
        return {
            "target_key": key,
            "classifier_version": self.classifier_version,
            "disposition": self.disposition,
            "reason_codes": list(self.reason_codes),
            "mention_ids": local_mention_ids,
            "decision_digest": self.decision_digest,
        }


def _value(item: Any, key: str, default: Any = "") -> Any:
    if isinstance(item, dict):
        return item.get(key, default)
    return getattr(item, key, default)


def _text(item: Any) -> str:
    values = (
        _value(item, "text"),
        _value(item, "summary_claim"),
        _value(item, "claim"),
        _value(item, "description"),
    )
    return " ".join(str(value).strip() for value in values if value)


def _norm_text(value: str) -> str:
    return unicodedata.normalize("NFKC", value).strip()


def _identifier_shape(target: str) -> bool:
    value = _norm_text(target)
    return bool(
        _IDENTIFIER.fullmatch(value) and (_SNAKE.fullmatch(value) or "." in value)
    ) or unsafe_public_text(value)


def _contains_physical_token(text: str) -> bool:
    value = _norm_text(text)
    return bool(_identifier_shape(value) or _EMBEDDED_PHYSICAL.search(value))


def _substantive(item: Any) -> bool:
    statement_type = str(_value(item, "statement_type", "")).casefold()
    role = str(_value(item, "mention_role", "")).casefold()
    category = str(_value(item, "triage_category", "")).casefold()
    if statement_type in {
        "definition",
        "formula",
        "filter",
        "boundary",
        "condition",
        "exception",
        "rule",
        "enum",
    }:
        return True
    if role in {
        "primary_def",
        "definition",
        "formula",
        "enum_dict",
        "condition",
        "exception",
        "boundary",
        "rule",
    }:
        return True
    if category in {
        "definitional",
        "definition",
        "formula",
        "enum",
        "condition",
        "exception",
        "boundary",
        "rule",
        "substantive",
    }:
        return True
    return False


def _navigation(item: Any) -> bool:
    source_kind = str(_value(item, "_source_kind", _value(item, "source_kind", ""))).casefold()
    role = str(_value(item, "mention_role", "")).casefold()
    statement_type = str(_value(item, "statement_type", "")).casefold()
    category = str(_value(item, "triage_category", "")).casefold()
    text = str(_value(item, "text", _value(item, "summary_claim", "")) or "").strip()
    verified_navigation = source_kind in {
        "navigation",
        "navigation_preview",
        "heading",
        "link",
        "toc",
    }
    structural_navigation = bool(
        re.fullmatch(r"#{1,6}\s+.+|\[[^]]+\]\([^)]*\)", text)
        and (
            role in {"note", "reference", "navigation", "link", "index"}
            or statement_type in {"reference", "skip"}
            or category in {"skip_distill", "reference"}
        )
    )
    return verified_navigation or structural_navigation


def _physical_reference_only(item: Any, *, physical_target: bool) -> bool:
    if _substantive(item) or _navigation(item):
        return False
    source_kind = str(
        _value(item, "_source_kind", _value(item, "source_kind", "")) or ""
    ).casefold()
    if source_kind in {"field_source", "physical_field", "physical_reference"}:
        return True
    if not physical_target:
        return False
    role = str(_value(item, "mention_role", "") or "").casefold()
    if role in {"identifier", "code", "field", "column"}:
        return True
    statement_type = str(_value(item, "statement_type", "") or "").casefold()
    category = str(_value(item, "triage_category", "") or "").casefold()
    if not (
        role in {"reference", "note"}
        or statement_type in {"reference", "skip"}
        or category in {"reference", "skip_distill"}
    ):
        return False
    raw_text = str(_value(item, "text", "") or "").strip()
    summary = str(_value(item, "summary_claim", "") or "").strip()
    span = raw_text or summary
    if not span:
        return role == "reference" or statement_type == "reference"
    return bool(_CODE_SPAN_ONLY.fullmatch(_norm_text(span)))


def target_key(target: str) -> str:
    return hashlib.sha256(str(target).strip().casefold().encode()).hexdigest()


def _digest(target: str, occurrences: list[Any], disposition: str, reasons: tuple[str, ...]) -> str:
    normalized = []
    for item in occurrences:
        normalized.append(
            {
                "mention_id": str(_value(item, "mention_id", "")),
                "statement_type": str(_value(item, "statement_type", "")),
                "mention_role": str(_value(item, "mention_role", "")),
                "triage_category": str(_value(item, "triage_category", "")),
                "start_line": _value(item, "start_line", 0),
                "end_line": _value(item, "end_line", 0),
                "text": _text(item),
            }
        )
    payload = json.dumps(
        [TRIAGE_VERSION, target, disposition, reasons, normalized],
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return hashlib.sha256(payload).hexdigest()


def classify_target(target, occurrences) -> TargetTriageDecision:
    target_text = str(target).strip()
    items = sorted(list(occurrences or ()), key=lambda item: str(_value(item, "mention_id", "")))
    ids = tuple(
        str(_value(item, "mention_id", "")) for item in items if _value(item, "mention_id", "")
    )
    physical = _identifier_shape(target_text)
    substantive = any(_substantive(item) for item in items)
    navigation = bool(items) and all(_navigation(item) for item in items)
    physical_only = bool(items) and all(
        _physical_reference_only(item, physical_target=physical) for item in items
    )
    if not items:
        disposition, reasons = REVIEW_REQUIRED, ("NO_AUTHORIZED_OCCURRENCES",)
    elif substantive:
        disposition = REQUIRE_DISPLAY_LABEL if physical else ELIGIBLE
        reasons = (
            ("PHYSICAL_SHAPE_WITH_SEMANTIC_EVIDENCE",) if physical else ("SUBSTANTIVE_EVIDENCE",)
        )
    elif navigation:
        disposition, reasons = NAVIGATION_ONLY, ("NAVIGATION_OCCURRENCES_ONLY",)
    elif physical_only:
        disposition, reasons = PHYSICAL_ONLY, ("IDENTIFIER_OCCURRENCES_ONLY",)
    else:
        disposition, reasons = REVIEW_REQUIRED, ("MIXED_OR_INSUFFICIENT_EVIDENCE",)
    return TargetTriageDecision(
        disposition=disposition,
        reason_codes=reasons,
        mention_ids=ids,
        decision_digest=_digest(target_text, items, disposition, reasons),
    )


def is_safe_public_label(
    target: str,
    label: str | None,
    *,
    restricted: Iterable[str] = (),
    require_distinct: bool = True,
) -> bool:
    value = _norm_text(str(label or ""))
    target_value = _norm_text(str(target))
    return bool(
        value
        and (not require_distinct or value.casefold() != target_value.casefold())
        and not validate_public_content(value, restricted_identifiers=restricted)
    )


def has_safe_display_label(target: str, occurrences: Iterable[Any]) -> bool:
    return any(
        is_safe_public_label(target, _value(occurrence, "display_label", ""))
        for occurrence in occurrences
    )


def triage_targets(
    targets: Iterable[str], occurrences: Iterable[Any]
) -> dict[str, TargetTriageDecision]:
    grouped: dict[str, list[Any]] = {}
    for occurrence in occurrences:
        term = str(_value(occurrence, "normalized_term", "")).strip()
        grouped.setdefault(term.casefold(), []).append(occurrence)
    return {
        target: classify_target(target, grouped.get(target.casefold(), []))
        for target in sorted(set(targets), key=lambda value: (value.casefold(), value))
    }


__all__ = [
    "ELIGIBLE",
    "REQUIRE_DISPLAY_LABEL",
    "PHYSICAL_ONLY",
    "NAVIGATION_ONLY",
    "REVIEW_REQUIRED",
    "TRIAGE_VERSION",
    "TargetTriageDecision",
    "classify_target",
    "has_safe_display_label",
    "is_safe_public_label",
    "target_key",
    "triage_targets",
]
