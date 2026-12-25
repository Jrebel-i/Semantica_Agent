from collections import Counter
from dataclasses import replace
from typing import Annotated, Literal

from pydantic import Field, model_validator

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
    PositiveLine,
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


class WireClaim(EvidencePointer):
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


class WireCandidate(EvidencePointer):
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
    left_ref: Key | None = None
    right_ref: Key | None = None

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


class KnowledgeCandidate(EvidencePointer):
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


def _anchor(item):
    return {k: getattr(item, k) for k in Range.model_fields}


def resolve_question_side(questions: EvidenceIndex, line: int | None, ref: str | None):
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
            ev = evidence.resolve(key, claim)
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
            ev = evidence.resolve(key, candidate)
            anchor = dict(section_id=ev.section_id, **_anchor(ev))
            data = candidate.model_dump(exclude={"lines"}, exclude_none=True)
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
        owners = (
            (left, right)
            if question_evidence is not None
            else (max((left, right), key=lambda ev: ev.start_line),)
        )
        if left.source_id.partition("_s")[0] != right.source_id.partition("_s")[0] or not any(
            (
                key == ev.source_id
                or (question_evidence is not None and key.startswith(ev.source_id + "."))
            )
            and evidence.contains(key, replace(ev, source_id=key))
            for ev in owners
            for key in rows
        ):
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
