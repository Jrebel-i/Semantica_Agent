from collections import Counter
from dataclasses import replace
from typing import Annotated, Literal

from pydantic import ConfigDict, Field, InstanceOf, field_validator, model_validator
from pydantic.json_schema import SkipJsonSchema

from semantica_agent.semantic_audit.contracts import (
    Key,
    Record,
    Text,
)
from semantica_agent.semantic_audit.coverage import index_sources
from semantica_agent.semantic_audit.wire import (
    EvidenceIndex,
    EvidencePointer,
    IndexedPointer,
    LineInput,
    LinePair,
    PositiveLine,
    ResolvedEvidence,
    canonical_bytes,
    stable_id,
)

from .semantic_extraction import (
    Range,
    Stage1BusinessQuestion,
    Stage1Candidate,
    Stage1ExtractResponse,
    Stage1Mention,
    Stage1SpanCoverage,
    Stage1UnresolvedItem,
    Term,
)
from .semantic_spans import SpanUnit
from .statements import derive_statement_route, validate_statement_route

StatementType = Literal[
    "definition",
    "enum",
    "formula",
    "filter",
    "exception",
    "boundary",
    "process",
    "scenario",
    "reference",
    "skip",
]

Short128 = Annotated[str, Field(max_length=128)]
Short64 = Annotated[str, Field(max_length=64)]
Short256 = Annotated[str, Field(max_length=256)]

TextList = Annotated[
    list[Text],
    Field(max_length=64),
]


class _RepairExcerpt:
    """Server-only binding for request-local refs added by adaptive repair.

    The patch merger rebuilds the standard index and round-trips candidates through
    Python dictionaries. Keep the binding through that step, never accept it from JSON.
    """

    def __init__(self, source_id, line, start, end):
        self.source_id = source_id
        self.anchor = (line, start, end)

    def resolve(self, index, key):
        if self.source_id != key:
            raise ValueError("UNKNOWN_REF")
        return index.excerpt(key, *self.anchor)


ExcerptRef = Key | SkipJsonSchema[InstanceOf[_RepairExcerpt]]


class StatementPointer(Record):
    """A flat, source-local pointer on an extracted or repaired statement."""

    # Strict providers require every property, so the unused pointer may be null.
    # Keep the object shape visible when projecting the schema for those providers.
    model_config = ConfigDict(
        json_schema_extra={
            "allOf": [
                {
                    "oneOf": [
                        {"required": [key], "properties": {key: {"not": {"type": "null"}}}}
                        for key in ("lines", "ref")
                    ]
                }
            ]
        }
    )
    lines: LinePair | None = None
    ref: ExcerptRef | None = None

    @field_validator("lines", mode="before", json_schema_input_type=LineInput | None)
    @classmethod
    def validate_lines(cls, value):
        return None if value is None else EvidencePointer(lines=value).lines

    @model_validator(mode="after")
    def exclusive_pointer(self):
        if (self.lines is None) == (self.ref is None):
            raise ValueError("INVALID_STATEMENT_POINTER")
        return self

    def resolve(self, index: EvidenceIndex, key: str) -> ResolvedEvidence:
        if isinstance(self.ref, _RepairExcerpt):
            return self.ref.resolve(index, key)
        if self.ref is not None:
            return index.resolve(key, IndexedPointer(ref=self.ref))
        return index.resolve(key, EvidencePointer(lines=self.lines))


class WireClaim(StatementPointer):
    term: Term
    type: StatementType
    claim: Text

    domain: Short128 = ""
    scope: Short128 = ""
    effective_from: Short64 | None = None
    effective_to: Short64 | None = None

    conditions: TextList = Field(default_factory=list)
    exceptions: TextList = Field(default_factory=list)
    unresolved: TextList = Field(default_factory=list)

    temporal_change: bool = False


class WireCandidate(StatementPointer):
    term: Term
    summary: Text

    proposed_table_ref: Text | None = None
    proposed_column: Text | None = None
    proposed_predicate: Text | None = None


class WireSource(Record):
    source_id: Key

    claims: list[WireClaim] = Field(
        default_factory=list,
        max_length=128,
    )
    candidates: list[WireCandidate] = Field(
        default_factory=list,
        max_length=128,
    )

    skip_reason: Text | None = None
    unresolved_reason: Text | None = None

    @model_validator(mode="after")
    def disposition(self):
        if self.skip_reason is not None:
            if self.claims or self.candidates or self.unresolved_reason is not None:
                raise ValueError("INVALID_SKIP")

        elif not self.claims and self.unresolved_reason is None:
            raise ValueError("MISSING_DISPOSITION")

        return self


class WireQuestion(Record):
    category: Literal[
        "scope",
        "definition",
        "formula",
        "condition",
        "exception",
    ]

    question: Text
    impact: Text

    left_line: PositiveLine | None = None
    right_line: PositiveLine | None = None
    left_ref: ExcerptRef | None = None
    right_ref: ExcerptRef | None = None

    @model_validator(mode="after")
    def distinct_lines(self):
        sides = ((self.left_line, self.left_ref), (self.right_line, self.right_ref))
        if any((line is None) == (ref is None) for line, ref in sides):
            raise ValueError("INVALID_QUESTION_POINTER")
        if self.left_line is not None and self.left_line == self.right_line:
            raise ValueError("SAME_QUESTION_LINE")
        if self.left_ref is not None and self.left_ref == self.right_ref:
            raise ValueError("SAME_QUESTION_REF")
        return self


class Stage1ExtractWireV3(Record):
    sources: list[WireSource] = Field(
        min_length=1,
        max_length=128,
    )

    questions: list[WireQuestion] = Field(
        default_factory=list,
        max_length=128,
    )


class KnowledgeCandidate(StatementPointer):
    term: Term
    summary: Text


class KnowledgeSource(WireSource):
    candidates: list[KnowledgeCandidate] = Field(default_factory=list, max_length=128)


class KnowledgeExtractWireV3(Stage1ExtractWireV3):
    sources: list[KnowledgeSource] = Field(min_length=1, max_length=128)


class MentionReplacement(Record):
    mention_id: Key
    value: WireClaim


class CandidateReplacement(Record):
    candidate_id: Key
    value: WireCandidate


class QuestionReplacement(Record):
    question_id: Key
    value: WireQuestion


class SourcePatch(Record):
    source_id: Key
    target_ids: list[Key] = Field(min_length=1, max_length=128)
    add_mentions: list[WireClaim] = Field(default_factory=list, max_length=128)
    replace_mentions: list[MentionReplacement] = Field(default_factory=list, max_length=128)
    remove_mentions: list[Key] = Field(default_factory=list, max_length=128)
    add_candidates: list[WireCandidate] = Field(default_factory=list, max_length=128)
    replace_candidates: list[CandidateReplacement] = Field(default_factory=list, max_length=128)
    remove_candidates: list[Key] = Field(default_factory=list, max_length=128)
    add_questions: list[WireQuestion] = Field(default_factory=list, max_length=128)
    replace_questions: list[QuestionReplacement] = Field(default_factory=list, max_length=128)
    remove_questions: list[Key] = Field(default_factory=list, max_length=128)
    resolution: Literal["KEEP", "EXTRACTED", "SKIPPED_NON_SEMANTIC", "UNRESOLVED"] = "KEEP"
    reason: Text | None = None


class Stage1RepairWireV3(Record):
    patches: list[SourcePatch] = Field(min_length=1, max_length=128)


class KnowledgeCandidateReplacement(Record):
    candidate_id: Key
    value: KnowledgeCandidate


class KnowledgeSourcePatch(SourcePatch):
    add_candidates: list[KnowledgeCandidate] = Field(default_factory=list, max_length=128)
    replace_candidates: list[KnowledgeCandidateReplacement] = Field(
        default_factory=list, max_length=128
    )


class KnowledgeRepairWireV3(Record):
    patches: list[KnowledgeSourcePatch] = Field(min_length=1, max_length=128)


def bind_repair_refs(patches, refs):
    """Bind against this request's table before merging independently split patches."""

    def question_ref(name):
        owners = [key for key, aliases in refs.items() if name in aliases]
        if not owners:
            raise ValueError("UNKNOWN_REF")
        if len(owners) != 1:
            raise ValueError("FOREIGN_QUESTION_OWNER")
        key = owners[0]
        return _RepairExcerpt(key, *refs[key][name])

    for patch in patches:
        key = patch.source_id
        aliases = refs.get(key, {})
        statements = [
            *patch.add_mentions,
            *patch.add_candidates,
            *(r.value for r in patch.replace_mentions),
            *(r.value for r in patch.replace_candidates),
        ]
        for item in statements:
            if item.ref is not None:
                if item.ref not in aliases:
                    raise ValueError("UNKNOWN_REF")
                item.ref = _RepairExcerpt(key, *aliases[item.ref])
        for question in [*patch.add_questions, *(r.value for r in patch.replace_questions)]:
            if question.left_ref is not None:
                question.left_ref = question_ref(question.left_ref)
            if question.right_ref is not None:
                question.right_ref = question_ref(question.right_ref)


def _anchor(item):
    return {k: getattr(item, k) for k in Range.model_fields}


def resolve_question_side(questions: EvidenceIndex, line: int | None, ref: ExcerptRef | None):
    if isinstance(ref, _RepairExcerpt):
        try:
            return ref.resolve(questions, ref.source_id)
        except ValueError as exc:
            raise ValueError("FOREIGN_QUESTION_OWNER") from exc
    if ref is not None:
        matches = []
        for source in questions.spans:
            try:
                resolved = questions.resolve(source.source_id, IndexedPointer(ref=ref))
            except ValueError:
                continue
            matches.append(resolved)
        if len(matches) != 1:
            raise ValueError("UNKNOWN_REF")
        resolved = matches[0]
        if resolved.start_line != resolved.end_line or not resolved.text.strip():
            raise ValueError("INVALID_QUESTION_EXCERPT")
        return resolved
    return questions.full_line(line)


def materialize_extract_v3(
    wire: Stage1ExtractWireV3,
    *,
    version_id: str,
    spans: list[SpanUnit],
    evidence: EvidenceIndex,
    question_evidence: EvidenceIndex | None = None,
) -> Stage1ExtractResponse:
    if len({s.source_id for s in spans}) != len(spans) or any(
        s not in evidence.spans for s in spans
    ):
        raise ValueError("INVALID_SOURCE_OWNERSHIP")
    rows = index_sources(wire.sources, [s.source_id for s in spans])
    result = Stage1ExtractResponse(mentions=[], candidates=[], source_coverage=[])
    counts = Counter()

    def identity(prefix, key, anchor, data):
        record = canonical_bytes((prefix, key, anchor, data))
        ordinal = counts[record]
        counts[record] += 1
        return stable_id(prefix, version_id, key, anchor, data, ordinal)

    for span in spans:
        key = span.source_id
        row = rows[key]
        ids = []
        for claim in row.claims:
            ev = claim.resolve(evidence, key)
            anchor = dict(section_id=ev.section_id, **_anchor(ev))
            role, triage = derive_statement_route(
                claim.type,
                temporal_change=claim.temporal_change,
                applicable_scope=claim.scope,
                effective_from=claim.effective_from,
            )
            data = dict(
                normalized_term=claim.term,
                summary_claim=claim.claim,
                statement_type=claim.type,
                mention_role=role,
                triage_category=triage,
                business_domain=claim.domain,
                applicable_scope=claim.scope,
                effective_from=claim.effective_from,
                effective_to=claim.effective_to,
                conditions=claim.conditions,
                exceptions=claim.exceptions,
                unresolved_terms=claim.unresolved,
                matched_entity_ref=None,
            )
            if not validate_statement_route(data, allow_defaults=False)[1]:
                raise ValueError("INVALID_ROUTE")
            mid = identity("m", key, anchor, data)
            result.mentions.append(Stage1Mention(mention_id=mid, **anchor, **data))
            ids.append(mid)
        for candidate in row.candidates:
            ev = candidate.resolve(evidence, key)
            anchor = dict(section_id=ev.section_id, **_anchor(ev))
            data = candidate.model_dump(exclude={"lines", "ref"}, exclude_none=True)
            cid = identity("c", key, anchor, data)
            result.candidates.append(Stage1Candidate(candidate_id=cid, **anchor, **data))
        disposition = "SKIPPED_NON_SEMANTIC" if row.skip_reason else "EXTRACTED"
        if row.unresolved_reason:
            disposition = "UNRESOLVED"
            result.unresolved_items.append(
                Stage1UnresolvedItem(source_id=key, reason=row.unresolved_reason)
            )
        result.source_coverage.append(
            Stage1SpanCoverage(
                source_id=key,
                disposition=disposition,
                mention_ids=ids,
                skip_reason=row.skip_reason,
                **_anchor(span),
            )
        )
    questions = question_evidence or evidence
    for question in wire.questions:
        left = resolve_question_side(questions, question.left_line, question.left_ref)
        right = resolve_question_side(questions, question.right_line, question.right_ref)
        if left.start_line == right.start_line:
            raise ValueError("SAME_QUESTION_LINE")
        pair = sorted([(left.start_line, left.text), (right.start_line, right.text)])
        owned = False
        for ev, ref in ((left, question.left_ref), (right, question.right_ref)):
            bound = isinstance(ref, _RepairExcerpt)
            local = [
                key
                for key in rows
                if key == ev.source_id
                or (question_evidence is not None and key.startswith(ev.source_id + "."))
            ]
            contains = evidence.contains_excerpt if bound else evidence.contains
            matches = [key for key in local if contains(key, replace(ev, source_id=key))]
            if bound and local and len(matches) != 1:
                raise ValueError("FOREIGN_QUESTION_OWNER")
            if matches and (question_evidence is not None or ev.start_line == pair[-1][0]):
                owned = True
        if left.source_id.partition("_s")[0] != right.source_id.partition("_s")[0] or not owned:
            raise ValueError("FOREIGN_QUESTION_OWNER")
        left_quote = left.text if len(left.text) <= 4096 else left.text.strip()[:4096]
        right_quote = right.text if len(right.text) <= 4096 else right.text.strip()[:4096]
        item = Stage1BusinessQuestion(
            question_id=stable_id("q", version_id, question.category, pair),
            left_line=left.start_line,
            left_quote=left_quote,
            right_line=right.start_line,
            right_quote=right_quote,
            question=question.question,
            impact=question.impact,
            category=question.category,
        )
        result.business_questions.append(item)
    result.validate_sources(spans, question_spans=questions.spans)
    return result
