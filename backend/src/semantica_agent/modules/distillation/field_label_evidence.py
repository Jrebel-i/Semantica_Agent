"""Field labels supported by frozen claims, independent of document layout vocabulary."""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any

from .evidence_identity import evidence_fingerprint, semantic_fingerprint
from .filter_facts import FilterFact
from .public_projection import project_public_prose
from .topic_evidence import SourceSpan

_NAME = r"[A-Za-z_][A-Za-z0-9_]*"
_REF = rf"{_NAME}(?:\.{_NAME}){{0,3}}"
_TOKEN = rf"(?:`{_REF}`|{_REF})"
_CELL = re.compile(rf"({_TOKEN})(?:\s*(?:（[^（）`]+）|[,，][^`]+)|\s+\([^()`]+\))?")
_PAIR = re.compile(rf"(.+?)\s*(?:[:：为是]|\bis\b)\s*({_TOKEN})[。.]?", re.I)
_REVERSE = re.compile(rf"({_TOKEN})\s*(?:（([^（）]+)）|\(([^()]+)\))[。.]?")
_BULLET = re.compile(r"^(?:[-*+]|\d+[.)])\s+")


@dataclass(frozen=True)
class FieldLabelEvidence:
    field: str
    label: str
    table: str | None
    spans: tuple[SourceSpan, ...]
    claim_fingerprint: str


def _same_table(left: str, right: str) -> bool:
    left, right = left.casefold(), right.casefold()
    return left == right or left.endswith("." + right) or right.endswith("." + left)


def _original(source, raw_lines):
    anchor = source.anchor
    first, last = anchor.get("start_line"), anchor.get("end_line")
    if type(first) is not int or type(last) is not int or not 1 <= first <= last:
        return ""
    cached = getattr(source, "text", None)
    fingerprint = getattr(source, "fingerprint", None)
    if not raw_lines and not fingerprint:
        return cached or ""
    try:
        if raw_lines:
            if last > len(raw_lines):
                return ""
            text = "\n".join(raw_lines[first - 1 : last])
            text = text[anchor.get("start_offset") : anchor.get("end_offset")]
            if cached is not None and cached != text:
                return ""
        else:
            text = cached
        if evidence_fingerprint(anchor, text) == fingerprint:
            return text
    except (TypeError, ValueError):
        pass
    return ""


def _mapping_items(claim):
    yield from getattr(claim, "mapping_evidence", ())
    key = semantic_fingerprint(claim.statement)
    for source in claim.sources:
        ids = {
            mid
            for link in getattr(source, "rules", ())
            if link.get("fingerprint") == key
            for mid in link.get("mention_ids", ())
        }
        for mention in getattr(source, "mentions", None) or ():
            if mention.get("mention_id") in ids:
                yield from mention.get("physical_candidates", ())


def has_explicit_mapping(claim) -> bool:
    return any(
        item.get("proposed_column")
        or item.get("proposed_columns")
        or item.get("verified_b_column_name")
        for item in _mapping_items(claim)
    )


def _verified_lines(claim, raw_lines, document_lines):
    key = semantic_fingerprint(claim.statement)
    for source in claim.sources:
        if not getattr(source, "fingerprint", None) or not any(
            link.get("fingerprint") == key for link in getattr(source, "rules", ())
        ):
            continue
        anchor = source.anchor
        original = _original(source, raw_lines)
        if not original:
            continue
        for number, line in enumerate(original.splitlines(), anchor["start_line"]):
            if anchor.get("start_offset") is not None and (
                not raw_lines or line.strip() != raw_lines[number - 1].strip()
            ):
                continue
            span = SourceSpan(
                doc_id=anchor["doc_id"],
                version_id=anchor["version_id"],
                start_line=number,
                end_line=number,
            )
            if document_lines and document_lines.get(number) != span:
                continue
            if (
                anchor["start_line"] != anchor["end_line"]
                and line.strip() not in claim.statement.assertion
            ):
                continue
            yield line.strip(), span


def _field_declaration(line):
    """Return (column, table, possible label) only for one complete declaration."""
    text = _BULLET.sub("", line.strip())
    if text.startswith("|") and text.endswith("|"):
        cells = [c.strip() for c in text[1:-1].split("|") if c.strip() not in ("", "—", "-")]
        refs, names = [], []
        for cell in cells:
            if match := _CELL.fullmatch(cell):
                explanation = cell[match.end(1) :]
                if re.search(r"[A-Za-z]+_[A-Za-z0-9_]+|[=<>]", explanation):
                    return None
                refs.append(match[1].strip("`"))
            else:
                names.append(cell)
        if len(names) > 1 or len(refs) not in (1, 2):
            return None
        if len(refs) == 2:
            fields = [v for v in refs if "." not in v]
            tables = [v for v in refs if "." in v]
            if len(fields) != 1 or len(tables) != 1:
                return None
            return fields[0].casefold(), tables[0], names[0] if names else None
        token, label = refs[0], names[0] if names else None
    elif match := _PAIR.fullmatch(text):
        label, token = match[1].strip(), match[2].strip("`")
    elif match := _REVERSE.fullmatch(text):
        token, label = match[1].strip("`"), (match[2] or match[3]).strip()
    else:
        return None
    table, _, field = token.rpartition(".")
    return field.casefold(), table or None, label


def _safe_label(value, field, source, restricted):
    if not value:
        return None
    prose = project_public_prose(
        value, source_text=source, restricted_identifiers=(*restricted, field)
    )
    if not prose:
        return None
    label = prose.text
    normalized = unicodedata.normalize("NFKC", label)
    if (
        normalized == "该字段"
        or re.fullmatch(_NAME, normalized)
        or not any(c.isalpha() for c in normalized)
        or re.search(r"[_|:：;；。!?！？，,]", normalized)
    ):
        return None
    return label


def _claim_labels(claim, raw_lines, document_lines, restricted):
    rule = claim.statement
    if rule.statement_type not in ("definition", "filter", "boundary"):
        return
    items = list(_mapping_items(claim))
    if any(item.get("physical_mapping_blocked") for item in items):
        return
    lines = list(_verified_lines(claim, raw_lines, document_lines))
    if not lines:
        return
    key = semantic_fingerprint(rule)
    if has_explicit_mapping(claim):
        columns = {
            v.strip("`").casefold()
            for item in items
            for v in (
                item.get("proposed_column"),
                item.get("verified_b_column_name"),
                *(item.get("proposed_columns") or ()),
            )
            if v
        }
        mapped = [item for item in items if item.get("proposed_column")]
        if not mapped:
            return
        tables = {
            v
            for item in mapped
            for v in (item.get("proposed_table_ref"), item.get("verified_b_table_fqn"))
            if v
        }
        if len(columns) != 1 or not re.fullmatch(_REF, column := next(iter(columns))):
            return
        qualifier, _, field = column.rpartition(".")
        if qualifier:
            tables.add(qualifier)
        table = max(tables, key=lambda t: (len(t), t), default=None)
        if any(not _same_table(t, table) for t in tables):
            return
        source = "\n".join(line for line, _ in lines)
        for value in (rule.object, rule.display_label, rule.target):
            if label := _safe_label(value, field, source, restricted):
                yield FieldLabelEvidence(field, label, table, tuple(s for _, s in lines), key)
                return
        return
    for line, span in lines:
        if declaration := _field_declaration(line):
            field, table, name = declaration
            if label := _safe_label(name, field, line, restricted):
                yield FieldLabelEvidence(field, label, table, (span,), key)


def verified_field_labels(
    claims: Sequence[Any],
    *,
    document_text: str = "",
    document_lines: Mapping[int, SourceSpan] = {},
    restricted_identifiers: Collection[str] = (),
) -> tuple[FieldLabelEvidence, ...]:
    raw_lines = document_text.splitlines()
    return tuple(
        label
        for claim in claims
        for label in _claim_labels(claim, raw_lines, document_lines, restricted_identifiers)
    )


def resolve_public_field(
    fact: FilterFact, *, candidate: Any, labels: Sequence[FieldLabelEvidence]
) -> FieldLabelEvidence | None:
    field = fact.field_name.split(".")[-1].strip('"`').casefold()
    tables = candidate.evidence.source_tables
    matches = [item for item in labels if item.field.casefold() == field]
    if tables:
        specific = [
            item
            for item in matches
            if item.table and any(_same_table(item.table, t) for t in tables)
        ]
        matches = specific or [item for item in matches if not item.table]
    normalized = {
        " ".join(unicodedata.normalize("NFKC", item.label).casefold().split()) for item in matches
    }
    if len(normalized) != 1 or not _safe_label(matches[0].label, field, "", ()):
        return None
    spans = {tuple(s.model_dump().values()): s for item in matches for s in item.spans}
    return replace(matches[0], spans=tuple(spans.values()))
