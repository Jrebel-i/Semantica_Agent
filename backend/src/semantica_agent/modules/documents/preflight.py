"""Pure deterministic advisory checks for normalized Zone A text."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from typing import Any


@dataclass(frozen=True)
class PreflightNotice:
    code: str
    severity: str
    section_id: str
    start_line: int
    end_line: int
    source_fingerprint: str
    message: str

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


_PLACEHOLDER = re.compile(
    r"(?<![A-Za-z0-9_])(?:TBD|TODO|FIXME)(?![A-Za-z0-9_])|"
    r"\(待核实\)|（待核实）|\(待补充\)|（待补充）|\(待确认\)|（待确认）|"
    r"\[(?:TBD|TODO)\]",
    re.IGNORECASE,
)
_CONTEXT = re.compile(r"继承外层\s*WHERE|参见外部上下文|depends\s+on\s+outer\s+query", re.I)
_EMPTY_REFERENCE = re.compile(r"\[\]\(\s*\)|\[\s*\]\s*\(\s*\)|\[\s*\]\s*\^\s*\[\s*\]\s*$")


def _field(value: Any, name: str, default: Any = None) -> Any:
    if isinstance(value, dict):
        return value.get(name, default)
    return getattr(value, name, default)


def _section_for(line_no: int, sections: Iterable[Any]) -> str:
    candidates = []
    for section in sections:
        start = _field(section, "start_line")
        end = _field(section, "end_line")
        if isinstance(start, int) and isinstance(end, int) and start <= line_no <= end:
            candidates.append((end - start, str(_field(section, "section_id", ""))))
    return min(candidates)[1] if candidates else ""


def _fingerprint(code: str, section_id: str, start: int, end: int, text: str) -> str:
    payload = f"{code}\x1f{section_id}\x1f{start}\x1f{end}\x1f{text}".encode()
    return hashlib.sha256(payload).hexdigest()


_CHECKS = (
    ("EMPTY_REFERENCE", _EMPTY_REFERENCE, "发现空引用标记"),
    ("EXPLICIT_PLACEHOLDER", _PLACEHOLDER, "发现显式占位标记"),
    ("MISSING_CONTEXT", _CONTEXT, "发现悬空上下文标记"),
)


def _line_number(line: Any, fallback: int) -> int:
    value = _field(line, "line_no", fallback)
    return value if isinstance(value, int) else fallback


def lint_zone_a_document(lines, sections, outbound_hints=()) -> list[PreflightNotice]:
    del outbound_hints
    notices: dict[tuple[str, str, int, int], PreflightNotice] = {}
    for index, line in enumerate(lines, 1):
        line_no = _line_number(line, index)
        text = str(_field(line, "text", line) or "")
        section_id = str(_field(line, "section_id", "") or _section_for(line_no, sections))
        for code, pattern, message in _CHECKS:
            if not pattern.search(text):
                continue
            key = (code, section_id, line_no, line_no)
            notices.setdefault(
                key,
                PreflightNotice(
                    code=code,
                    severity="advisory",
                    section_id=section_id,
                    start_line=line_no,
                    end_line=line_no,
                    source_fingerprint=_fingerprint(code, section_id, line_no, line_no, text),
                    message=message,
                ),
            )
            if len(notices) >= 64:
                return sorted(
                    notices.values(), key=lambda item: (item.start_line, item.code, item.section_id)
                )
    return sorted(notices.values(), key=lambda item: (item.start_line, item.code, item.section_id))


__all__ = ["PreflightNotice", "lint_zone_a_document"]
