import json
import re
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, get_args

from pydantic import Field, field_validator, model_validator

from .contracts import (
    AdvisoryDefectCode,
    AuditDefect,
    DefectCode,
    InventoryResponse,
    Key,
    ObligationDisposition,
    ObligationItem,
    ObligationKind,
    ObligationPolarity,
    Record,
    SemanticAuditResponse,
    SourceAuditVerdict,
    SourceObligationInventory,
    Text,
    Verdict,
)
from .contracts import SubstantiveDefectCode as SubstantiveDefectCode
from .coverage import index_sources, validate_dispositions
from .quarantine import valid_coordinates

PositiveLine = Annotated[int, Field(strict=True, ge=1)]

LinePair = Annotated[
    list[PositiveLine],
    Field(min_length=2, max_length=2),
]


LineInput = PositiveLine | Annotated[list[PositiveLine], Field(min_length=1, max_length=2)]


class EvidencePointer(Record):
    lines: LinePair

    @field_validator(
        "lines",
        mode="before",
        json_schema_input_type=LineInput,
    )
    @classmethod
    def normalize_single_line(cls, value):
        if type(value) is int:
            return [value, value]
        if isinstance(value, list) and len(value) == 1 and type(value[0]) is int:
            return [value[0], value[0]]
        return value

    @model_validator(mode="after")
    def ordered(self):
        if self.lines[0] > self.lines[1]:
            raise ValueError("INVALID_LINE_ORDER")
        return self


class SourcePointer(EvidencePointer):
    source_id: Key


class IndexedPointer(Record):
    ref: Key


EvidenceRef = EvidencePointer | IndexedPointer


@dataclass(frozen=True)
class ResolvedEvidence:
    source_id: str
    section_id: str
    start_line: int
    end_line: int
    start_offset: int | None
    end_offset: int | None
    text: str


class WireObligation(Record):
    kind: ObligationKind
    polarity: ObligationPolarity
    evidence: EvidenceRef

    value_or_operator: Text | None = None
    value_ref: Key | None = None
    applies_to: Text | None = None

    @model_validator(mode="after")
    def one_value_source(self):
        if self.value_ref is not None and self.value_or_operator is not None:
            raise ValueError("DUPLICATE_VALUE_SOURCE")
        return self


class WireInventory(Record):
    source_id: Key

    obligations: list[WireObligation] = Field(
        max_length=128,
    )


class InventoryWireV3(Record):
    inventories: list[WireInventory] = Field(
        min_length=1,
        max_length=128,
    )


class WireDisposition(ObligationDisposition):
    # Keep the published schema name while sharing the canonical field constraints.
    pass


class WireDefect(Record):
    code: DefectCode
    evidence: EvidenceRef | None = None

    claim_id: Key | None = None
    obligation_id: Key | None = None

    detail: Text | None = None


class WireVerdict(Record):
    source_id: Key
    verdict: Verdict

    dispositions: list[WireDisposition] = Field(
        default_factory=list,
        max_length=128,
    )

    defects: list[WireDefect] = Field(
        default_factory=list,
        max_length=128,
    )

    repair_hints: list[Text] = Field(
        default_factory=list,
        max_length=32,
    )


class AuditWireV3(Record):
    verdicts: list[WireVerdict] = Field(
        min_length=1,
        max_length=128,
    )


@dataclass(frozen=True)
class DefectBinding:
    source_id: str
    role: str
    code: str
    obligation_id: str | None
    claim_ids: tuple[str, ...]
    evidence: ResolvedEvidence | None
    detail: str | None


class CrossDefect(Record):
    code: DefectCode

    evidence: list[SourcePointer] = Field(
        min_length=1,
        max_length=8,
    )

    detail: Text | None = None


class CrossAuditWireV3(Record):
    verdict: Verdict

    defects: list[CrossDefect] = Field(
        default_factory=list,
        max_length=128,
    )


def canonical_bytes(value) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def stable_id(prefix, *parts):
    value = sha256(canonical_bytes(parts)).hexdigest()
    return f"{prefix}_{value[:40]}"


GROUNDING_VERSION = "indexed-evidence-v1"

INVENTORY_LITERAL_GUIDANCE = (
    "Each source may provide registered literals as [alias, line, start_offset, "
    "end_offset, exact_text]. Prefer value_ref whenever the intended literal has "
    "a registered alias from the same source wholly inside the cited evidence. "
    "value_ref and value_or_operator are mutually exclusive. Populate at most one "
    "field per obligation. Use either value_ref or value_or_operator, never both, "
    "even for the same literal. For required nullable fields, always set the unused "
    "field to null (omit only when the schema permits omission). Never concatenate "
    "aliases or rewrite operators, whitespace, punctuation, numbers, units, dates, "
    "or signs. When no registered alias applies, value_or_operator must be one "
    "exact contiguous substring of the cited evidence. If an obligation has no "
    "separately expressible exact literal, set both to null when required by schema "
    "or omit both optional value fields when permitted, and preserve the complete "
    "obligation through kind, polarity, evidence, and applicability."
)


def inventory_literal_guidance(*, strict: bool = False) -> str:
    if not strict:
        return INVENTORY_LITERAL_GUIDANCE
    return INVENTORY_LITERAL_GUIDANCE.replace(
        " (omit only when the schema permits omission)", ""
    ).replace(
        "set both to null when required by schema or "
        "omit both optional value fields when permitted,",
        "set both to null",
    )


_NUMBER = re.compile(r"[+-]?\d+(?:\.\d+)?%?")


class EvidenceIndex:
    _LEGACY_LITERAL_RE = re.compile(
        r"(?:>=|<=|!=|<>|≥|≤|≠|[><=])"
        r"|(?<![A-Za-z0-9_.])(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|"
        r"[+-]?[0-9]+(?:[.][0-9]+)?%?)(?![A-Za-z0-9_.])"
    )

    # A trailing dot belongs to a decimal or identifier only if the token continues.
    _LITERAL_RE = re.compile(
        r"(?:>=|<=|!=|<>|≥|≤|≠|[><=])"
        r"|(?<![A-Za-z\d_.])(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|"
        + _NUMBER.pattern
        + r")(?![A-Za-z\d_%]|\.[A-Za-z\d_])"
    )

    def __init__(self, spans, *, include_literals=True, full_lines=None):
        self._full_lines = (full_lines or {}) if include_literals else {}
        self.spans = tuple(spans)
        self._include_literals = include_literals
        self._sources = {}
        self._refs = {}
        self._ref_names = {}
        self._literal_refs = {}
        self._positions = {}
        self.obligation_evidence = {}
        self.bindings: list[DefectBinding] = []
        for span in self.spans:
            key = span.source_id
            first, last = span.start_line, span.end_line
            rows = tuple(r["text"] for r in span.lines)
            if (
                key in self._sources
                or not rows
                or not valid_coordinates(first, last, None, None)
                or len(rows) != last - first + 1
                or "\n".join(rows) != span.text
            ):
                raise ValueError("INVALID_SOURCE")
            start, end = span.start_offset, span.end_offset
            if not valid_coordinates(first, last, start, end) or (
                start is not None and end - start != len(rows[0])
            ):
                raise ValueError("INVALID_FRAGMENT")
            for line, row in enumerate(span.lines, first):
                if (
                    type(row["line_no"]) is not int
                    or row["line_no"] != line
                    or row.get("section_id", span.section_id) != span.section_id
                ):
                    raise ValueError("INVALID_SOURCE")
                left, right = row.get("start_offset", start), row.get("end_offset", end)
                if (left, right) != (start, end) or (
                    start is not None and (type(left) is not int or type(right) is not int)
                ):
                    raise ValueError("INVALID_FRAGMENT")
            self._sources[key] = (span, rows)
            refs = self._refs[key] = {}
            for line, text in enumerate(rows, span.start_line):
                if len(text) > 256:
                    for i in range(0, len(text), 256):
                        a = (start or 0) + i
                        refs[f"e{len(refs) + 1}"] = self.excerpt(
                            key, line, a, a + min(256, len(text) - i), allow_blank=True
                        )
            self._ref_names[key] = {ev: name for name, ev in refs.items()}

    def __contains__(self, key: str) -> bool:
        return key in self._sources

    def excerpt(self, key, line, start, end, *, allow_blank=False) -> ResolvedEvidence:
        """Materialize server-registered absolute offsets against the frozen source."""
        if key not in self._sources:
            raise ValueError("UNKNOWN_SOURCE")
        span, rows = self._sources[key]
        if (
            not valid_coordinates(line, line, start, end)
            or start is None
            or not (span.start_line <= line <= span.end_line)
        ):
            raise ValueError("INVALID_FRAGMENT")
        row = rows[line - span.start_line]
        base = span.start_offset or 0
        if not base <= start < end <= base + len(row):
            raise ValueError("INVALID_FRAGMENT")
        text = row[start - base : end - base]
        if not allow_blank and not text.strip():
            raise ValueError("INVALID_EVIDENCE")
        return ResolvedEvidence(key, span.section_id, line, line, start, end, text)

    def _literals(self, key):
        """Receipt replay only needs evidence coordinates. Index literals on first use."""
        if key not in self._literal_refs:
            span, rows = self._sources[key]
            base = span.start_offset or 0
            literals = {}
            pattern = self._LITERAL_RE if self._include_literals else self._LEGACY_LITERAL_RE
            for line, text in enumerate(rows, span.start_line):
                original = self._full_lines.get(line) if span.start_offset is not None else None
                if original is not None and original[base : span.end_offset] != text:
                    raise ValueError("INVALID_FRAGMENT")
                offset = base if original is None else 0
                split_dot = (
                    span.end_offset is not None
                    and text.endswith(".")
                    and (original is None or span.end_offset < len(original))
                )
                for match in pattern.finditer(text if original is None else original):
                    start, end = offset + match.start(), offset + match.end()
                    if start < base or end > base + len(text):
                        continue
                    if (
                        split_dot
                        and end == span.end_offset - 1
                        and _NUMBER.fullmatch(match.group())
                    ):
                        continue
                    literals[f"l{len(literals) + 1}"] = (line, start, end, match.group())
            self._literal_refs[key] = literals
        return self._literal_refs[key]

    def payload(self, key):
        span, rows = self._sources[key]
        data = dict(id=key, rows=[[n, t] for n, t in enumerate(rows, span.start_line)])
        if refs := self._refs[key]:
            data["refs"] = [
                [k, v.start_line, v.start_offset, v.end_offset] for k, v in refs.items()
            ]
        if self._include_literals and (literals := self._literals(key)):
            data["literals"] = [[ref, *literal] for ref, literal in literals.items()]
        return data

    def resolve_literal(self, source_id: str, ref: str, evidence: ResolvedEvidence) -> str:
        literal = self._literals(source_id).get(ref) if source_id in self else None
        if literal is None or not self.contains(source_id, evidence):
            raise ValueError("UNGROUNDED_LITERAL")
        if not self._inside(literal, evidence) or (
            not self._include_literals and not self.grounds_literal(literal[3], evidence)
        ):
            raise ValueError("UNGROUNDED_LITERAL")
        return literal[3]

    @staticmethod
    def _inside(literal, evidence):
        line, start, end, _ = literal
        return evidence.start_line <= line <= evidence.end_line and (
            evidence.start_offset is None
            or evidence.start_offset <= start < end <= evidence.end_offset
        )

    def grounds_literal(self, value: str, evidence: ResolvedEvidence) -> bool:
        if value not in evidence.text:
            return False
        if not _NUMBER.fullmatch(value):
            return True
        if not self._include_literals:
            # Frozen replacement-v1 receipts used only digit and dot boundaries.
            return bool(re.search(r"(?<![\d.])" + re.escape(value) + r"(?![\d.])", evidence.text))
        # Use the full source's tokens even when an excerpt cuts through a number.
        return any(
            # A separately cited magnitude can leave the unit to the evidence.
            (literal[3] == value or literal[3].removesuffix("%") == value)
            and self._inside(literal, evidence)
            for literal in self._literals(evidence.source_id).values()
        )

    def _line_evidence(self, key, first, last):
        span, rows = self._sources[key]
        if not span.start_line <= first <= last <= span.end_line:
            raise ValueError("INVALID_RANGE")
        offset = first - span.start_line
        text = (
            rows[offset] if first == last else "\n".join(rows[offset : last - span.start_line + 1])
        )
        if not text.strip():
            raise ValueError("INVALID_EVIDENCE")
        return ResolvedEvidence(
            key, span.section_id, first, last, span.start_offset, span.end_offset, text
        )

    def resolve(
        self, source_id: str, pointer: EvidenceRef, *, require_full_line=False
    ) -> ResolvedEvidence:
        if source_id not in self._sources or (
            isinstance(pointer, SourcePointer) and pointer.source_id != source_id
        ):
            raise ValueError("UNKNOWN_SOURCE")
        if isinstance(pointer, IndexedPointer):
            result = self._refs[source_id].get(pointer.ref)
            if not result:
                raise ValueError("UNKNOWN_REF")
            if not result.text.strip():
                raise ValueError("INVALID_EVIDENCE")
        else:
            first, last = pointer.lines
            result = self._line_evidence(source_id, first, last)
        if require_full_line and (
            result.start_offset is not None or result.start_line != result.end_line
        ):
            raise ValueError("INVALID_EVIDENCE")
        return result

    def full_line(self, line):
        owners = [s.source_id for s in self.spans if s.start_line <= line <= s.end_line]
        if len(owners) != 1:
            raise ValueError("INVALID_QUESTION_LINE")
        return self.resolve(owners[0], EvidencePointer(lines=[line, line]), require_full_line=True)

    def contains_excerpt(self, source_id: str, evidence: ResolvedEvidence) -> bool:
        """Verify a server-bound repair excerpt without registering a new public alias."""
        try:
            return evidence == self.excerpt(
                source_id, evidence.start_line, evidence.start_offset, evidence.end_offset
            )
        except ValueError:
            return False

    def contains(self, source_id: str, evidence: ResolvedEvidence) -> bool:
        if source_id != evidence.source_id or source_id not in self._sources:
            return False
        if not valid_coordinates(
            evidence.start_line, evidence.end_line, evidence.start_offset, evidence.end_offset
        ):
            return False
        if evidence in self._ref_names[source_id]:
            return bool(evidence.text.strip())
        try:
            return evidence == self._line_evidence(
                source_id, evidence.start_line, evidence.end_line
            )
        except ValueError:
            return False

    def matching_evidence(self, key, text):
        span, rows = self._sources[key]
        parts = tuple(text.split("\n"))
        width = len(parts)
        if key not in self._positions:
            positions, fragments = {}, {}
            for idx, row in enumerate(rows):
                positions.setdefault(row, []).append(idx)
            for ev in self._refs[key].values():
                fragments.setdefault(ev.text, []).append(ev)
            self._positions[key] = positions, fragments
        positions, fragments = self._positions[key]
        for idx in positions.get(parts[0], ()):
            if width == 1 or rows[idx : idx + width] == parts:
                first = span.start_line + idx
                yield self._line_evidence(key, first, first + width - 1)
        yield from fragments.get(text, ())

    def pointer(self, item):
        if ref := self._ref_names[item.source_id].get(item):
            return {"ref": ref}
        return {"lines": [item.start_line, item.end_line]}


_UNSET = object()


def _obligation_identity(role, item, evidence, counts, *, value_or_operator=_UNSET):
    anchor = (
        evidence.section_id,
        evidence.start_line,
        evidence.end_line,
        evidence.start_offset,
        evidence.end_offset,
    )
    value = item.value_or_operator if value_or_operator is _UNSET else value_or_operator
    parts = (anchor, item.kind, item.polarity, value, item.applies_to)
    return stable_id("o", role, evidence.source_id, *parts, counts[parts]), parts


def restore_inventory_evidence(response: InventoryResponse, *, role, sources, expected_source_ids):
    """Scan each obligation shape once. Per anchor the ordinals must be 0, 1, ... in order."""
    rows = index_sources(response.inventories, expected_source_ids)
    sidecar = {}
    for key, row in rows.items():
        if key not in sources:
            raise ValueError("UNKNOWN_SOURCE")
        groups = {}
        for item in row.obligations:
            shape = (
                item.source_span,
                item.kind,
                item.polarity,
                item.value_or_operator,
                item.applies_to,
            )
            groups.setdefault(shape, []).append(item)
        matched = {}
        for group in groups.values():
            pending = {item.id: i for i, item in enumerate(group)}
            if len(pending) != len(group):
                raise ValueError("INVALID_EVIDENCE")
            counts = Counter()
            for ev in sources.matching_evidence(key, group[0].source_span):
                previous = -1
                while pending:
                    oid, parts = _obligation_identity(role, group[0], ev, counts)
                    pos = pending.pop(oid, None)
                    if pos is None:
                        break
                    if pos <= previous:
                        raise ValueError("INVALID_EVIDENCE")
                    previous = pos
                    matched[oid] = ev
                    counts[parts] += 1
                if not pending:
                    break
            if pending:
                raise ValueError("INVALID_EVIDENCE")
        for item in row.obligations:
            sidecar[role, key, item.id] = matched[item.id]
    sources.obligation_evidence.update(sidecar)


def materialize_inventory_v3(
    wire: InventoryWireV3,
    *,
    role: str,
    sources: EvidenceIndex,
    expected_source_ids: tuple[str, ...],
) -> InventoryResponse:
    expected_source_ids = tuple(expected_source_ids)
    rows = index_sources(wire.inventories, expected_source_ids)
    result = []
    sidecar = {}
    for key in expected_source_ids:
        if key not in sources:
            raise ValueError("UNKNOWN_SOURCE")
        items = []
        counts = Counter()
        for item in rows[key].obligations:
            evidence = sources.resolve(key, item.evidence)
            value = item.value_or_operator
            if item.value_ref is not None:
                value = sources.resolve_literal(key, item.value_ref, evidence)
            elif value and not sources.grounds_literal(value, evidence):
                raise ValueError("UNGROUNDED_LITERAL")
            oid, parts = _obligation_identity(role, item, evidence, counts, value_or_operator=value)
            counts[parts] += 1
            items.append(
                ObligationItem(
                    id=oid,
                    source_span=evidence.text,
                    kind=item.kind,
                    polarity=item.polarity,
                    applies_to=item.applies_to,
                    value_or_operator=value,
                )
            )
            sidecar[role, key, oid] = evidence
        result.append(SourceObligationInventory(source_id=key, obligations=items))
    response = InventoryResponse(inventories=result)
    sources.obligation_evidence.update(sidecar)
    return response


def _defect(code, evidence, detail, claim_id=None):
    severity = "ADVISORY" if code in get_args(AdvisoryDefectCode) else "SUBSTANTIVE"
    if severity == "SUBSTANTIVE" and not evidence:
        raise ValueError("MISSING_EVIDENCE")
    return AuditDefect(
        code=code,
        severity=severity,
        quote=evidence.text if evidence else None,
        detail=detail,
        claim_id=claim_id,
    )


def materialize_audit_v3(
    wire: AuditWireV3,
    *,
    role,
    sources: EvidenceIndex,
    inventories,
    claim_aliases,
    claim_evidence=None,
    expected_source_ids=None,
) -> SemanticAuditResponse:
    keys = tuple(claim_aliases if expected_source_ids is None else expected_source_ids)
    votes = index_sources(wire.verdicts, keys)
    result = []
    bindings = []

    def lookup(mapping, alias):
        if alias not in mapping:
            raise ValueError("UNKNOWN_ALIAS")
        return mapping[alias]

    for key in keys:
        if key not in sources or key not in inventories or key not in claim_aliases:
            raise ValueError("UNKNOWN_SOURCE")
        vote = votes[key]
        inventory = inventories[key]
        obligations = {f"o{i}": o.id for i, o in enumerate(inventory.obligations, 1)}
        claims = claim_aliases[key]

        if len(set(claims.values())) != len(claims) or not any(
            set(claims) == {f"{prefix}{i}" for i in range(1, len(claims) + 1)}
            for prefix in ("m", "r")
        ):
            raise ValueError("INVALID_ALIASES")

        rows = [
            ObligationDisposition(
                obligation_id=lookup(obligations, d.obligation_id),
                disposition=d.disposition,
                claim_ids=[lookup(claims, c) for c in d.claim_ids],
            )
            for d in vote.dispositions
        ]
        links = {row.obligation_id: tuple(row.claim_ids) for row in rows} if vote.defects else {}
        defects = []
        for d in vote.defects:
            mid = lookup(claims, d.claim_id) if d.claim_id else None
            oid = lookup(obligations, d.obligation_id) if d.obligation_id else None
            ev = (
                sources.resolve(key, d.evidence)
                if d.evidence
                else sources.obligation_evidence.get((role, key, oid))
            )
            if not ev and mid and d.code == "UNSUPPORTED_CLAIM":
                ev = (claim_evidence or {}).get((key, mid))
            if ev and not sources.contains(key, ev):
                raise ValueError("FOREIGN_EVIDENCE")
            defects.append(_defect(d.code, ev, d.detail, mid))
            linked = (mid,) if mid else links.get(oid, ())
            bindings.append(DefectBinding(key, role, d.code, oid, linked, ev, d.detail))
        normalized = SourceAuditVerdict(
            source_id=key,
            verdict=vote.verdict,
            dispositions=rows,
            defects=defects,
            repair_hints=vote.repair_hints,
        )
        validate_dispositions(inventory, normalized, allowed_claim_ids=set(claims.values()))
        result.append(normalized)
    response = SemanticAuditResponse(verdicts=result)
    sources.bindings.extend(bindings)
    return response


def materialize_cross_audit_v3(
    wire: CrossAuditWireV3, *, sources: EvidenceIndex, role=""
) -> SemanticAuditResponse:
    defects = []
    bindings = []
    for d in wire.defects:
        evidence = [sources.resolve(p.source_id, p) for p in d.evidence]
        for ev in evidence:
            if len(ev.text) > 32768:
                raise ValueError("EVIDENCE_TOO_LONG")
            bindings.append(DefectBinding(ev.source_id, role, d.code, None, (), ev, d.detail))
        defects.append(_defect(d.code, evidence[0], d.detail))
    vote = SourceAuditVerdict(source_id="doc_cross_piece", verdict=wire.verdict, defects=defects)
    validate_dispositions(None, vote, allowed_claim_ids=set())
    sources.bindings.extend(bindings)
    return SemanticAuditResponse(verdicts=[vote])
