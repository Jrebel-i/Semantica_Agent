import json
import re
from collections import Counter
from dataclasses import dataclass
from hashlib import sha256
from typing import Annotated, Literal, get_args

from pydantic import Field, field_validator, model_validator

from .contracts import (
    AdvisoryDefectCode,
    AuditDefect,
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
    SubstantiveDefectCode,
    Text,
)
from .coverage import index_sources, validate_dispositions

PositiveLine = Annotated[int, Field(strict=True, ge=1)]

LinePair = Annotated[
    list[PositiveLine],
    Field(min_length=2, max_length=2),
]


class EvidencePointer(Record):
    lines: LinePair

    @field_validator(
        "lines",
        mode="before",
        json_schema_input_type=PositiveLine
        | Annotated[list[PositiveLine], Field(min_length=1, max_length=2)],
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


Verdict = Literal[
    "PASS",
    "FAIL_REPAIRABLE",
    "FAIL_BLOCKING",
    "INCOMPLETE",
]


class WireDisposition(Record):
    obligation_id: Key

    disposition: Literal[
        "COVERED",
        "MISSING",
        "DISTORTED",
    ]

    claim_ids: list[Key] = Field(
        default_factory=list,
        max_length=128,
    )


class WireDefect(Record):
    code: SubstantiveDefectCode | AdvisoryDefectCode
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
    code: SubstantiveDefectCode | AdvisoryDefectCode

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
    "Use either value_ref or value_or_operator, never both. Never concatenate "
    "aliases or rewrite operators, whitespace, punctuation, numbers, units, dates, "
    "or signs. When no registered alias applies, value_or_operator must be one "
    "exact contiguous substring of the cited evidence. If an obligation has no "
    "separately expressible exact literal, omit both optional value fields and "
    "preserve the complete obligation through kind, polarity, evidence, and "
    "applicability."
)


class EvidenceIndex:
    _LITERAL_RE = re.compile(
        r"(?:>=|<=|!=|<>|≥|≤|≠|[><=])"
        r"|(?<![A-Za-z0-9_.])(?:[0-9]{4}-[0-9]{2}-[0-9]{2}|[+-]?[0-9]+(?:[.][0-9]+)?%?)(?![A-Za-z0-9_.])"
    )

    def __init__(self, spans, *, include_literals=True):
        self.spans = tuple(spans)
        self._include_literals = include_literals
        self._sources = {}
        self._refs = {}
        self.obligation_evidence = {}
        self.bindings: list[DefectBinding] = []
        for span in self.spans:
            key = span.source_id
            rows = tuple(r["text"] for r in span.lines)
            if (
                key in self._sources
                or not rows
                or span.start_line < 1
                or len(rows) != span.end_line - span.start_line + 1
                or "\n".join(rows) != span.text
                or any(
                    type(r["line_no"]) is not int
                    or r["line_no"] != span.start_line + i
                    or r.get("section_id", span.section_id) != span.section_id
                    for i, r in enumerate(span.lines)
                )
            ):
                raise ValueError("INVALID_SOURCE")
            start, end = span.start_offset, span.end_offset
            if start is not None or end is not None:
                if (
                    len(rows) != 1
                    or type(start) is not int
                    or type(end) is not int
                    or start < 0
                    or end - start != len(rows[0])
                ):
                    raise ValueError("INVALID_FRAGMENT")
            if any(
                (r.get("start_offset", start), r.get("end_offset", end)) != (start, end)
                for r in span.lines
            ):
                raise ValueError("INVALID_FRAGMENT")
            self._sources[key] = (span, rows)
            refs = self._refs[key] = {}
            literals = self._literal_refs = getattr(self, "_literal_refs", {})
            literal_refs = literals[key] = {}
            for line, text in enumerate(rows, span.start_line):
                for match in self._LITERAL_RE.finditer(text):
                    ref = f"l{len(literal_refs) + 1}"
                    literal_refs[ref] = ResolvedEvidence(
                        key,
                        span.section_id,
                        line,
                        line,
                        (start or 0) + match.start(),
                        (start or 0) + match.end(),
                        match.group(),
                    )
                if len(text) > 256:
                    for i in range(0, len(text), 256):
                        a = (start or 0) + i
                        part = text[i : i + 256]
                        refs[f"e{len(refs) + 1}"] = ResolvedEvidence(
                            key, span.section_id, line, line, a, a + len(part), part
                        )

    def __contains__(self, key: str) -> bool:
        return key in self._sources

    def payload(self, key):
        span, rows = self._sources[key]
        data = dict(id=key, rows=[[n, t] for n, t in enumerate(rows, span.start_line)])
        if refs := self._refs[key]:
            data["refs"] = [
                [k, v.start_line, v.start_offset, v.end_offset] for k, v in refs.items()
            ]
        if self._include_literals and (literals := self._literal_refs[key]):
            data["literals"] = [
                [k, v.start_line, v.start_offset, v.end_offset, v.text] for k, v in literals.items()
            ]
        return data

    def resolve_literal(self, source_id: str, ref: str, evidence: ResolvedEvidence) -> str:
        literal = self._literal_refs.get(source_id, {}).get(ref)
        if (
            literal is None
            or not self.contains(source_id, evidence)
            or not (
                evidence.start_line <= literal.start_line <= evidence.end_line
                and (
                    evidence.start_offset is None
                    or (
                        literal.start_offset is not None
                        and evidence.start_offset <= literal.start_offset
                        and literal.end_offset <= evidence.end_offset
                    )
                )
            )
        ):
            raise ValueError("UNGROUNDED_LITERAL")
        return literal.text

    def resolve(
        self, source_id: str, pointer: EvidenceRef, *, require_full_line=False
    ) -> ResolvedEvidence:
        if source_id not in self._sources or (
            isinstance(pointer, SourcePointer) and pointer.source_id != source_id
        ):
            raise ValueError("UNKNOWN_SOURCE")
        span, rows = self._sources[source_id]
        if isinstance(pointer, IndexedPointer):
            result = self._refs[source_id].get(pointer.ref)
            if not result:
                raise ValueError("UNKNOWN_REF")
        else:
            a, b = pointer.lines
            if not span.start_line <= a <= b <= span.end_line:
                raise ValueError("INVALID_RANGE")
            result = ResolvedEvidence(
                source_id,
                span.section_id,
                a,
                b,
                span.start_offset,
                span.end_offset,
                "\n".join(rows[a - span.start_line : b - span.start_line + 1]),
            )
        if not result.text.strip() or (
            require_full_line
            and (result.start_offset is not None or result.start_line != result.end_line)
        ):
            raise ValueError("INVALID_EVIDENCE")
        return result

    def full_line(self, line):
        owners = [s.source_id for s in self.spans if s.start_line <= line <= s.end_line]
        if len(owners) != 1:
            raise ValueError("INVALID_QUESTION_LINE")
        return self.resolve(owners[0], EvidencePointer(lines=[line, line]), require_full_line=True)

    def contains(self, source_id: str, evidence: ResolvedEvidence) -> bool:
        try:
            return evidence == self.resolve(
                source_id, EvidencePointer(lines=[evidence.start_line, evidence.end_line])
            ) or (bool(evidence.text.strip()) and evidence in self._refs[source_id].values())
        except ValueError:
            return False

    def matching_evidence(self, key, text):
        span, rows = self._sources[key]
        parts = tuple(text.split("\n"))
        width = len(parts)
        for idx, row in enumerate(rows):
            if row == parts[0] and rows[idx : idx + width] == parts:
                first = span.start_line + idx
                yield self.resolve(key, EvidencePointer(lines=[first, first + width - 1]))
        for ev in self._refs[key].values():
            if ev.text == text:
                yield ev

    def pointer(self, item):
        for ref, value in self._refs[item.source_id].items():
            if item == value:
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
    """Recover the exact owned occurrence from the canonical receipt, including repeated lines."""
    rows = index_sources(response.inventories, expected_source_ids)
    sidecar = {}
    for key, row in rows.items():
        counts = Counter()
        for item in row.obligations:
            for ev in sources.matching_evidence(key, item.source_span):
                oid, parts = _obligation_identity(role, item, ev, counts)
                if oid == item.id:
                    counts[parts] += 1
                    sidecar[role, key, oid] = ev
                    break
            else:
                raise ValueError("INVALID_EVIDENCE")
    sources.obligation_evidence.update(sidecar)


def materialize_inventory_v3(
    wire: InventoryWireV3,
    *,
    role: str,
    sources: EvidenceIndex,
    expected_source_ids: tuple[str, ...],
) -> InventoryResponse:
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
            if value and (
                value not in evidence.text
                or (
                    re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", value)
                    and not re.search(
                        r"(?<![\d.])" + re.escape(value) + r"(?![\d.])", evidence.text
                    )
                )
            ):
                raise ValueError("UNGROUNDED_LITERAL")
            oid, parts = _obligation_identity(role, item, evidence, counts, value_or_operator=value)
            counts[parts] += 1
            items.append(
                ObligationItem(
                    id=oid,
                    source_span=evidence.text,
                    **item.model_dump(exclude={"evidence", "value_ref", "value_or_operator"}),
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
    keys = tuple(claim_aliases) if expected_source_ids is None else expected_source_ids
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
            linked = (
                (mid,)
                if mid
                else tuple(c for row in rows if row.obligation_id == oid for c in row.claim_ids)
            )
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
