import re
from bisect import bisect_right
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Self
from unicodedata import normalize

from pydantic import Field, PrivateAttr, model_validator

from semantica_agent.semantic_audit.contracts import AuditDefect, Key, Record, Text
from semantica_agent.semantic_audit.coverage import index_sources
from semantica_agent.semantic_audit.grounding import (
    _extract_calls,
    claim_local_prose_fragment_preserved,
    extract_plain_calendar_date_list,
    extract_plain_numeric_facts,
    parse_plain_formula_ast,
    plain_structured_defects,
    prose_parenthetical_preserved,
)
from semantica_agent.semantic_audit.markdown_projection import project_markdown

from .migrator import _migration_digest, _normalize_anchor
from .review import _PHYSICAL_CHECK
from .statements import (
    NARRATIVE_TYPES,
    STATEMENT_ROLES,
    TRIAGE_BY_ROLE,
    table_cells,
    validate_statement_route,
)

Term = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
REDACTED_MAPPING = "[redacted mapping]"
MAPPING_FIELDS = ("proposed_table_ref", "proposed_column", "proposed_predicate")


class Range(Record):
    start_line: int = Field(ge=1)
    end_line: int = Field(ge=1)
    start_offset: int | None = None
    end_offset: int | None = None

    @model_validator(mode="after")
    def ordered(self) -> Self:
        if self.end_line < self.start_line:
            raise ValueError("无效行范围")
        return self


class Stage1Mention(Range):
    mention_id: Key
    section_id: Key
    normalized_term: Term
    summary_claim: Text
    statement_type: Literal[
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
    triage_category: Literal[
        "DEFINITIONAL", "SCENARIO_CONTEXT", "DISCUSSION_OR_TEMPORAL", "SKIP_DISTILL"
    ]
    mention_role: Annotated[
        Key,
        Field(
            description=(
                "Closed enum only: primary_def (definition/filter), enum_dict (enum), "
                "formula (formula), boundary_patch (exception/boundary), "
                "context (process/scenario/reference), note (skip). "
                "Never use boundary, filter, reference, or condition."
            )
        ),
    ]
    business_domain: Annotated[str, Field(max_length=128)] = ""
    applicable_scope: Annotated[str, Field(max_length=128)] = ""
    effective_from: Annotated[str, Field(max_length=64)] | None = None
    effective_to: Annotated[str, Field(max_length=64)] | None = None
    conditions: list[Text] = Field(default_factory=list, max_length=64)
    exceptions: list[Text] = Field(default_factory=list, max_length=64)
    unresolved_terms: list[Text] = Field(default_factory=list, max_length=64)
    matched_entity_ref: Annotated[str, Field(max_length=256)] | None = None

    def verified(self):
        data = self.model_dump(exclude={"mention_id", "conditions", "exceptions"})
        return dict(data, source_authority=None, claim_sha256=self.claim_digest(data))

    @staticmethod
    def claim_digest(data):
        keys = (
            "section_id",
            "start_line",
            "end_line",
            "start_offset",
            "end_offset",
            "normalized_term",
            "triage_category",
            "summary_claim",
        )
        return _migration_digest({k: data[k] for k in keys})


class Stage1Candidate(Range):
    _blocked_fields: tuple[str, ...] = PrivateAttr(default=())
    candidate_id: Key
    term: Term
    summary: Text
    section_id: Key
    proposed_table_ref: str | None = None
    proposed_column: str | None = None
    proposed_predicate: str | None = None


class Stage1SpanCoverage(Range):
    source_id: Key
    disposition: Literal["EXTRACTED", "SKIPPED_NON_SEMANTIC", "UNRESOLVED"]
    mention_ids: list[Key] = Field(default_factory=list, max_length=128)
    skip_reason: Text | None = None


class Stage1UnresolvedItem(Record):
    _item_id: str | None = PrivateAttr(default=None)
    source_id: Key
    reason: Text


class Stage1BusinessQuestion(Record):
    question_id: Key
    category: Literal["scope", "definition", "formula", "condition", "exception"]
    question: Text
    impact: Text
    left_line: int
    left_quote: Text
    right_line: int
    right_quote: Text

    def public(self):
        (start, first), (end, second) = sorted(
            [(self.left_line, self.left_quote), (self.right_line, self.right_quote)]
        )
        return dict(
            kind="calculation" if self.category == "formula" else self.category,
            start_line=start,
            end_line=end,
            first=first,
            second=second,
            question=self.question,
            impact=self.impact,
        )


class Stage1ExtractResponse(Record):
    mentions: list[Stage1Mention]
    candidates: list[Stage1Candidate]
    source_coverage: list[Stage1SpanCoverage]
    unresolved_items: list[Stage1UnresolvedItem] = Field(default_factory=list)
    business_questions: list[Stage1BusinessQuestion] = Field(default_factory=list)

    def subset(self, spans):
        ids = {s.source_id for s in spans}
        single = spans[0] if isinstance(spans, (list, tuple)) and len(spans) == 1 else None

        def included(item):
            if single is not None:
                return _contains(single, item)
            return any(_contains(s, item) for s in spans)

        return Stage1ExtractResponse(
            mentions=[m for m in self.mentions if included(m)],
            candidates=[c for c in self.candidates if included(c)],
            source_coverage=[r for r in self.source_coverage if r.source_id in ids and included(r)],
            unresolved_items=[r for r in self.unresolved_items if r.source_id in ids],
            business_questions=[
                q
                for q in self.business_questions
                if all(any(s.contains(n, n) for s in spans) for n in (q.left_line, q.right_line))
            ],
        )

    def by_source(self, spans):
        """Project each disjoint span like subset([span]), preserving record order."""
        if len(spans) < 2:
            return {s.source_id: self.subset([s]) for s in spans}
        ordered = _validate_ownership(spans)
        starts = [(s.start_line, s.start_offset or 0) for s in ordered]
        rows = {s.source_id: {k: [] for k in type(self).model_fields} for s in spans}

        def locate(line, offset=None):
            pos = bisect_right(starts, (line, offset or 0))
            return ordered[pos - 1] if pos else None

        for field in ("mentions", "candidates", "source_coverage"):
            for item in getattr(self, field):
                span = locate(item.start_line, item.start_offset)
                if span is None or not _contains(span, item):
                    continue
                if field != "source_coverage" or item.source_id == span.source_id:
                    rows[span.source_id][field].append(item)
        for item in self.unresolved_items:
            if item.source_id in rows:
                rows[item.source_id]["unresolved_items"].append(item)
        for q in self.business_questions:
            span = locate(q.left_line)
            if (
                span
                and span.contains(q.left_line, q.left_line)
                and span.contains(q.right_line, q.right_line)
            ):
                rows[span.source_id]["business_questions"].append(q)
        return {key: Stage1ExtractResponse(**data) for key, data in rows.items()}

    def unresolved_index(self):
        result, ordinals, digests = {}, {}, {}
        for item in self.unresolved_items:
            key = item._item_id
            if not key or key in result:
                fields = item.source_id, item.reason
                if fields not in digests:
                    digests[fields] = sha256(item.model_dump_json().encode()).hexdigest()
                digest = digests[fields]
                key = key or digest
                if key in result:
                    ordinal = ordinals.get(digest, 0)
                    while key in result:
                        ordinal += 1
                        key = f"{digest}:{ordinal}"
                    ordinals[digest] = ordinal
            result[key] = item
        return result

    def rebuild_coverage(self, span, resolution, reason, resolved_ids):
        key = span.source_id
        i = next(i for i, r in enumerate(self.source_coverage) if r.source_id == key)
        row = self.source_coverage[i]
        ids = [m.mention_id for m in self.mentions if _contains(span, m)]
        if resolution in ("EXTRACTED", "SKIPPED_NON_SEMANTIC"):
            remaining = []
            for uid, item in self.unresolved_index().items():
                if uid not in resolved_ids:
                    retained = item.model_copy()
                    retained._item_id = uid
                    remaining.append(retained)
            self.unresolved_items = remaining
        if resolution == "UNRESOLVED":
            item = Stage1UnresolvedItem(source_id=key, reason=reason)
            if not any(u.source_id == key and u.reason == reason for u in self.unresolved_items):
                self.unresolved_items.append(item)
        pending = any(u.source_id == key for u in self.unresolved_items)
        disposition = row.disposition if resolution == "KEEP" else resolution
        skip = (
            row.skip_reason
            if resolution == "KEEP"
            else reason
            if disposition == "SKIPPED_NON_SEMANTIC"
            else None
        )
        if disposition == "SKIPPED_NON_SEMANTIC" and (
            pending or ids or not skip or any(_contains(span, c) for c in self.candidates)
        ):
            raise ValueError("INVALID_SKIP")
        if disposition == "EXTRACTED":
            if not ids:
                raise ValueError("MISSING_CLAIMS")
            if pending:
                disposition = "UNRESOLVED"
        self.source_coverage[i] = Stage1SpanCoverage(
            **dict(row.model_dump(), mention_ids=ids, disposition=disposition, skip_reason=skip)
        )

    def merge(self, patch):
        return self.merge_many((patch,))

    def merge_many(self, patches):
        patches = tuple(patches)
        if not patches:
            return self
        _validate_ownership(self.source_coverage + [r for p in patches for r in p.source_coverage])

        def namespace(collection, field, prefix, *, coverage=None):
            result = list(getattr(self, collection))
            used = {getattr(row, field) for row in result}
            idx = 1
            for patch in patches:
                rows = getattr(patch, collection)
                # Reserve the entire current patch, never IDs from a later patch.
                reserved = {getattr(row, field) for row in rows}
                if len(reserved) != len(rows):
                    raise ValueError("候选或提及编号重复")
                renamed = {}
                for row in rows:
                    key = getattr(row, field)
                    if key in used:
                        while f"{prefix}{idx}" in used or f"{prefix}{idx}" in reserved:
                            idx += 1
                        renamed[key] = f"{prefix}{idx}"
                        key = renamed[key]
                        idx += 1
                        result.append(row.model_copy(update={field: key}))
                    else:
                        result.append(row.model_copy())
                    used.add(key)
                if coverage is not None:
                    for row in patch.source_coverage:
                        ids = [renamed.get(m, m) for m in row.mention_ids]
                        coverage.append(row.model_copy(update={"mention_ids": ids}))
            return result

        coverage = list(self.source_coverage)
        mentions = namespace("mentions", "mention_id", "rm", coverage=coverage)
        return Stage1ExtractResponse(
            mentions=mentions,
            candidates=namespace("candidates", "candidate_id", "rc"),
            business_questions=namespace("business_questions", "question_id", "rq"),
            unresolved_items=self.unresolved_items
            + [u for p in patches for u in p.unresolved_items],
            source_coverage=coverage,
        )

    def validate_sources(self, spans, *, question_spans=None):
        if len({q.question_id for q in self.business_questions}) != len(self.business_questions):
            raise ValueError("业务问题编号重复")
        _validate_ownership(spans)
        by_id = {s.source_id: s for s in spans}
        coverage = index_sources(self.source_coverage, by_id)
        mentions = {m.mention_id: m for m in self.mentions}
        if len(mentions) != len(self.mentions) or len(
            {c.candidate_id for c in self.candidates}
        ) != len(self.candidates):
            raise ValueError("候选或提及编号重复")
        linked = set()
        for key, row in coverage.items():
            span = by_id[key]
            if any(getattr(span, k) != getattr(row, k) for k in Range.model_fields):
                raise ValueError("覆盖范围不符")
            if (row.disposition == "EXTRACTED" and not row.mention_ids) or (
                row.disposition == "SKIPPED_NON_SEMANTIC"
                and (not row.skip_reason or row.mention_ids)
            ):
                raise ValueError("缺少去向依据")
            for mid in row.mention_ids:
                if mid in linked or mid not in mentions:
                    raise ValueError("重复或无效提及")
                _anchor(mentions[mid], span)
                linked.add(mid)
        if linked != mentions.keys() or any(
            u.source_id not in by_id for u in self.unresolved_items
        ):
            raise ValueError("来源关联不完整")
        for c in self.candidates:
            _anchor(c, _owner(c, spans))
        full = {
            r["line_no"]: r["text"]
            for s in question_spans or spans
            for r in s.lines
            if r.get("start_offset") is None and r.get("end_offset") is None
        }
        for q in self.business_questions:
            if (
                q.left_line == q.right_line
                or q.left_quote.strip() == q.right_quote.strip()
                or q.left_quote not in full.get(q.left_line, "")
                or q.right_quote not in full.get(q.right_line, "")
                or not any(
                    s.contains(line, line) for line in (q.left_line, q.right_line) for s in spans
                )
            ):
                raise ValueError("业务问题缺少有效证据")

    def sanitize(self, spans, project_type, *, tokens=(), question_owners=None, legacy=False):
        candidates, blocked, private = [], [], set()
        for c in self.candidates:
            span = _owner(c, spans)
            text = _fold(_anchored(c, span))
            data = c.model_dump(exclude_none=True)
            ungrounded = [
                k
                for k in MAPPING_FIELDS
                if k in data
                and (
                    project_type == "knowledge_only"
                    or not data[k].strip()
                    or not _matches_mapping(
                        data[k], text, identifier=k != "proposed_predicate", legacy=legacy
                    )
                )
            ]
            rejected = list(dict.fromkeys((*c._blocked_fields, *ungrounded)))
            if rejected:
                c._blocked_fields = tuple(rejected)
                for k in MAPPING_FIELDS:
                    value = data.pop(k, None)
                    if value and value.strip() and (legacy or k in ungrounded):
                        private.add(value)
                    setattr(c, k, None)
                data["physical_mapping_blocked"] = True
                blocked.append(
                    dict(
                        code="FABRICATED_MAPPING_BLOCKED",
                        source_id=span.source_id,
                        message="未确认的物理映射字段 " + ", ".join(rejected),
                    )
                )
            candidates.append(data)
        safe = []
        if private and not legacy:
            tokens = [*tokens, redaction_tokens("0" * 16, private)]
        for q in self.business_questions:
            if safe_question(
                q.model_dump(), private if legacy else (), tokens=tokens, legacy=legacy
            ):
                safe.append(q)
                continue
            source_id = (question_owners or {}).get(q.question_id)
            if not source_id:
                span = next((s for s in spans if s.contains(q.left_line, q.left_line)), spans[0])
                source_id = span.source_id
            blocked.append(
                dict(
                    code="FABRICATED_MAPPING_BLOCKED",
                    source_id=source_id,
                    message="业务问题包含未确认的物理信息，已拦截",
                )
            )
        self.business_questions = safe
        return candidates, blocked, private

    def deterministic(self, spans, *, legacy=False):
        result = {s.source_id: [] for s in spans}
        mentions = {m.mention_id: m for m in self.mentions}
        for item in self.unresolved_items:
            result[item.source_id].append(defect("UNRESOLVED_REFERENCE", detail=item.reason))
        for row in self.source_coverage:
            errors = result[row.source_id]
            if row.disposition == "UNRESOLVED" and (
                legacy or not any(u.source_id == row.source_id for u in self.unresolved_items)
            ):
                errors.append(defect("UNRESOLVED_REFERENCE"))
            claims = [mentions[mid] for mid in row.mention_ids]
            for m in claims:
                if not validate_statement_route(m.model_dump(), allow_defaults=False)[1]:
                    expected_role = STATEMENT_ROLES[m.statement_type]
                    allowed_triage = "/".join(sorted(TRIAGE_BY_ROLE[expected_role]))
                    errors.append(
                        defect(
                            "CLASSIFICATION_LOSS",
                            claim_id=m.mention_id,
                            detail=(
                                f"Invalid route: statement_type={m.statement_type} requires "
                                f"mention_role={expected_role} and triage_category in "
                                f"{allowed_triage}"
                            ),
                        )
                    )
                if m.statement_type in NARRATIVE_TYPES and (
                    m.conditions or m.exceptions or m.effective_from or m.effective_to
                ):
                    errors.append(
                        defect(
                            "CLASSIFICATION_LOSS",
                            claim_id=m.mention_id,
                            detail="Qualified statements require a substantive route",
                        )
                    )
                if m.triage_category == "DISCUSSION_OR_TEMPORAL" and not (
                    (m.effective_from or "").strip() and m.applicable_scope.strip()
                ):
                    errors.append(
                        defect(
                            "TEMPORAL_DRIFT",
                            claim_id=None if legacy else m.mention_id,
                            detail="TEMPORAL_OR_SCOPE_AMBIGUOUS",
                        )
                    )
                if m.unresolved_terms:
                    errors.append(
                        defect("UNRESOLVED_REFERENCE", claim_id=None if legacy else m.mention_id)
                    )
        return result


def _validate_ownership(spans):
    if len({s.source_id for s in spans}) != len(spans):
        raise ValueError("重复来源")
    ordered = sorted(spans, key=lambda s: (s.start_line, s.start_offset or 0))
    for left, right in zip(ordered, ordered[1:], strict=False):
        if left.end_line > right.start_line or (
            left.end_line == right.start_line
            and (
                left.end_offset is None
                or right.start_offset is None
                or left.end_offset > right.start_offset
            )
        ):
            raise ValueError("来源范围重叠")
    return ordered


def _contains(span, item):
    return span.contains(item.start_line, item.end_line, item.start_offset, item.end_offset)


def _anchored(item, span):
    if not _contains(span, item):
        raise ValueError("锚点越界")
    if item.start_offset is not None:
        base = span.start_offset or 0
        return span.lines[item.start_line - span.start_line]["text"][
            item.start_offset - base : item.end_offset - base
        ]
    return "\n".join(
        r["text"] for r in span.lines if item.start_line <= r["line_no"] <= item.end_line
    )


def _fold(value):
    return normalize("NFKC", value).casefold()


_STANDALONE_NUMBER = re.compile(r"(?:^|[^a-z0-9_])(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")
_LEADING_NUMBER = re.compile(r"^[+-]?(?:\d|\.\d)")
_TRAILING_EXP = re.compile(r"(?:^|[^a-z0-9_])(?:\d+(?:\.\d*)?|\.\d+)[eE]$")


_QUOTED_IDENTIFIER = re.compile(r"(?<![a-zA-Z0-9_`])`([a-zA-Z_][a-zA-Z0-9_]*)`(?![a-zA-Z0-9_`])")
_QUOTED_PATH = re.compile(
    r"(?<![a-zA-Z0-9_`.])`([a-zA-Z_][a-zA-Z0-9_]*(?:\.[a-zA-Z_][a-zA-Z0-9_]*)+)`(?![a-zA-Z0-9_`.])"
)


def _unquote_identifier(value):
    return _QUOTED_IDENTIFIER.sub(r"\1", _QUOTED_PATH.sub(r"\1", value))


def _matches_mapping(value, text, *, identifier, legacy=False):
    # Normalize complete Markdown paths and SQL segments only for identifier grounding.
    if identifier and not legacy:
        value = _unquote_identifier(_fold(value))
        text = _unquote_identifier(text)
    return _matches(value, text, identifier=identifier, legacy=legacy)


def _matches(value, text, *, identifier=False, legacy=False):
    v = _fold(value).strip()
    if not v:
        return False
    return _grounding_pattern(v, identifier, legacy=legacy).search(text) is not None


def _grounding_pattern(v, identifier, *, legacy=False):
    prefix = suffix = ""
    if identifier:
        prefix, suffix = (
            (r"(?<![a-z0-9_])", r"(?![a-z0-9_])")
            if legacy
            else (r"(?<![a-z0-9_`])", r"(?![a-z0-9_`])")
        )
    else:
        if v[0] in "=<>!":
            prefix = r"(?<![=<>!])"
        elif not legacy and _LEADING_NUMBER.match(v):
            prefix = r"(?<![a-z0-9_.+-])"
        elif not legacy and v[0] == ".":
            prefix = r"(?<![a-z0-9_.])"
        elif re.match(r"[a-z0-9_]", v[0]):
            prefix = r"(?<![a-z0-9_.])"
        if v[-1].isdigit() if legacy else _STANDALONE_NUMBER.search(v):
            suffix = r"(?![0-9.eE])" if legacy else r"(?![a-z0-9_.])"
        elif not legacy and _TRAILING_EXP.search(v):
            suffix = r"(?![a-z0-9_.]|[+-]\d)"
        elif not legacy and v[-1] == ".":
            suffix = r"(?![a-z0-9_.])"
        elif re.match(r"[a-z0-9_]", v[-1]):
            suffix = r"(?![a-z0-9_])" if legacy else r"(?![a-z0-9_]|\.[a-z0-9_])"
        elif v[-1] in "=<>!":
            suffix = r"(?![=<>!])"
        elif not legacy and v[-1] in "+-":
            suffix = r"(?![0-9.+-])"
    return re.compile(prefix + re.escape(v) + suffix)


def _disclosure_pattern(v):
    prefix = suffix = ""
    if v[0] in "=<>!":
        prefix = r"(?<![=<>!])"
    elif v[0].isdigit():
        prefix = r"(?<![a-z0-9_])(?<!\d\.)"
    elif re.match(r"[a-z_]", v[0]):
        prefix = r"(?<![a-z0-9_])"
    if _STANDALONE_NUMBER.search(v):
        suffix = r"(?![0-9])" if re.search(r"[eE][+-]?\d+$", v) else r"(?![0-9]|\.\d|[eE][+-]?\d)"
    elif re.match(r"[a-z0-9_]", v[-1]):
        suffix = r"(?![a-z0-9_])"
    elif v[-1] in "=<>!":
        suffix = r"(?![=<>!])"
    return re.compile(prefix + re.escape(v) + suffix)


def _token_hash(salt: str, token: str) -> str:
    return sha256(f"{salt}:{token}".encode("utf-8", "surrogatepass")).hexdigest()[:32]


def _is_ident_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "_"


def redaction_tokens(salt: str, values: set[str], *, legacy: bool = False, predicates=()) -> list:
    entries = set()
    if not legacy:
        spellings = set(values)
        for raw in values:
            folded = _fold(raw).strip()
            canonical = _unquote_identifier(folded)
            if canonical != folded and _IDENTIFIER.fullmatch(canonical):
                spellings.add(canonical)
                spellings.update(canonical.split("."))
        values = spellings
    for raw in values:
        folded = _fold(raw).strip()
        if not folded:
            continue
        collapsed = " ".join(folded.split())
        numeric = (
            False
            if legacy
            else bool(re.fullmatch(r"[+-]?(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][+-]?\d+)?", collapsed))
        )
        # A rejected predicate can look like a name. Keep it in the raw-token
        # class so a dotted identifier cannot authorize a truncated predicate.
        predicate = raw in predicates and _IDENTIFIER.fullmatch(collapsed)
        identifier = not numeric and not predicate and re.fullmatch(r"[a-z0-9_]+", collapsed)
        kind = -1 if identifier else len(collapsed)
        entries.add((kind, len(collapsed), _token_hash(salt, collapsed)))
        if not numeric and "." in collapsed:
            for part in collapsed.split("."):
                part = part.strip()
                if len(part) >= 2:
                    pk = -1 if not predicate and re.fullmatch(r"[a-z0-9_]+", part) else len(part)
                    entries.add((pk, len(part), _token_hash(salt, part)))
    return [salt, sorted([kind, length, digest] for kind, length, digest in entries)]


_IDENTIFIER = re.compile(
    r"(?<![a-z0-9_.])[a-z_][a-z0-9_]*(?:\.[a-z_][a-z0-9_]*)*(?![a-z0-9_]|\.[a-z0-9_])"
)


def _supported_occurrence(text, start, end, grounded):
    # Check the entire dotted name around this hit. A component shared with a
    # grounded name cannot authorize a different qualifier or a standalone echo.
    if not grounded:
        return False
    if "`" in text:
        left, right = start, end
        while left and (_is_ident_char(text[left - 1]) or text[left - 1] in ".`"):
            left -= 1
        while right < len(text) and (_is_ident_char(text[right]) or text[right] in ".`"):
            right += 1
        name = text[left:right]
        if "`" in name:
            # Reject fabricated qualifiers separated by whitespace around a dot.
            if re.search(r"[a-z0-9_`]\s*\.\s*$", text[:left]) or re.match(
                r"^\s*\.\s*[a-z0-9_`]", text[right:]
            ):
                return False
            trimmed = name.removesuffix(".")
            if trimmed != name and re.match(r"^\s*[a-z0-9_`]", text[right:]):
                return False
            return _unquote_identifier(trimmed) in grounded
    if (
        (start and _is_ident_char(text[start - 1]))
        or (end < len(text) and _is_ident_char(text[end]))
        or not _IDENTIFIER.fullmatch(text[start:end])
    ):
        return False
    while start and (_is_ident_char(text[start - 1]) or text[start - 1] == "."):
        start -= 1
    match = _IDENTIFIER.match(text, start)
    return bool(match and match.end() >= end and match.group() in grounded)


def _disclosed_by_tokens(
    folded: str,
    token_sets,
    *,
    grounding: bool = False,
    legacy: bool = False,
    grounded_identifiers=(),
) -> bool:
    if not token_sets:
        return False
    compact = " ".join(folded.split())
    matcher = (lambda v: _grounding_pattern(v, False)) if grounding else _disclosure_pattern
    texts = (folded,) if grounding or compact == folded else (folded, compact)
    for salt, entries in token_sets:
        ident_by_len: dict[int, set[str]] = {}
        raw_by_len: dict[int, set[str]] = {}
        for kind, length, digest in entries:
            if length <= 0:
                continue
            (ident_by_len if kind < 0 and not grounding else raw_by_len).setdefault(
                length, set()
            ).add(digest)
        for text in texts:
            n = len(text)
            for length, digests in ident_by_len.items():
                if length > n:
                    continue
                for i in range(n - length + 1):
                    if (i == 0 or not _is_ident_char(text[i - 1])) and (
                        i + length == n or not _is_ident_char(text[i + length])
                    ):
                        if _token_hash(salt, text[i : i + length]) in digests and not (
                            _supported_occurrence(text, i, i + length, grounded_identifiers)
                        ):
                            return True
            for length, digests in raw_by_len.items():
                if length > n:
                    continue
                for i in range(n - length + 1):
                    value = text[i : i + length]
                    if (
                        _token_hash(salt, value) in digests
                        and (legacy or matcher(value).match(text, i))
                        and not (
                            ("." in value or "`" in value or value in grounded_identifiers)
                            and _supported_occurrence(text, i, i + length, grounded_identifiers)
                        )
                    ):
                        return True
    return False


def filter_grounded_tokens(folded: str, token_sets) -> tuple[list, frozenset[str]]:
    # Keep identifier tokens active for other occurrences in the same output.
    # A restricted component can occur inside a longer, fully evidenced name.
    identifiers = frozenset(
        m.group()
        for m in _IDENTIFIER.finditer(folded)
        if not folded.startswith("`", m.end()) and not (m.start() and folded[m.start() - 1] == "`")
    )
    n = len(folded)
    result = []
    for salt, entries in token_sets:
        by_len: dict[int, set[str]] = {}
        for _, length, digest in entries:
            if 0 < length <= n:
                by_len.setdefault(length, set()).add(digest)
        grounded: set[tuple[int, str]] = set()
        for length, digests in by_len.items():
            for i in range(n - length + 1):
                value = folded[i : i + length]
                digest = _token_hash(salt, value)
                if digest not in digests or not _grounding_pattern(value, False).match(folded, i):
                    continue
                if not _IDENTIFIER.fullmatch(value):
                    grounded.add((length, digest))
        kept = [e for e in entries if (e[1], e[2]) not in grounded]
        if kept:
            result.append([salt, kept])
    return result, identifiers


def disclosed(text, private, *, tokens=(), legacy=False):
    folded = _fold(text)
    compact = " ".join(folded.split())
    if legacy:
        return (
            bool(_PHYSICAL_CHECK.search(compact))
            or any(
                _matches(v, folded, identifier=True, legacy=True)
                or _matches(v, folded, legacy=True)
                for v in private
            )
            or _disclosed_by_tokens(folded, tokens, legacy=True)
        )
    if private:
        tokens = [*tokens, redaction_tokens("0" * 16, private)]
    return bool(_PHYSICAL_CHECK.search(compact)) or _disclosed_by_tokens(folded, tokens)


def safe_question(question, private, *, tokens=(), legacy=False):
    return not any(
        (question[k] == REDACTED_MAPPING if legacy else REDACTED_MAPPING in _fold(question[k]))
        or disclosed(question[k], private, tokens=tokens, legacy=legacy)
        for k in ("question", "impact", "left_quote", "right_quote", "first", "second")
        if k in question
    )


def _owner(item, spans):
    for s in spans:
        if _contains(s, item):
            return s
    raise ValueError("锚点越界")


def _anchor(item, span):
    offset = span.start_line - 1
    *_, errors = _normalize_anchor(
        dict(
            section_id=item.section_id,
            start_line=item.start_line - offset,
            end_line=item.end_line - offset,
        ),
        lines=span.lines,
        valid_section_ids={span.section_id},
        default_section_id=span.section_id,
    )
    if errors or item.section_id != span.section_id or not _contains(span, item):
        raise ValueError("锚点无效")


def defect(code, **kwargs):
    return AuditDefect(code=code, severity="SUBSTANTIVE", **kwargs)


def claims_text(claims, *, source=None, visible=None):
    return "\n".join(
        visible if (source is not None and t == source) else project_markdown(t)
        for m in claims
        for t in (
            m.summary_claim,
            *m.conditions,
            *m.exceptions,
            m.applicable_scope,
            m.effective_from,
            m.effective_to,
        )
        if t
    )


_NEGATION = re.compile(
    r"没有|别只|并非|不要|不是|不可|不得|不能|不应|勿|不|未|无|非|禁止|除外|排除|剔除|以外|!=|<>|≠|"
    r"\b(?:no|not|never|exclude\w*|except\w*|unless|without|omit\w*|forbidden|prohibited)\b",
    re.I,
)
_COMPARISONS = (
    (r">=|≥", r">=|≥|及以上"),
    (r"<=|≤", r"<=|≤|及以下"),
    (r"(?<![<])>(?!=)", r"(?<![<])>(?!=)|大于|超过|more than|greater than"),
    (r"<(?![=>])", r"<(?![=>])|小于|低于|less than"),
)
_LITERAL = re.compile(r"(\d{4}-\d\d-\d\d)|(-?\d+(?:\.\d+)?)\s*(%?)")


def _literals(text, *, legacy=False):
    if legacy:
        return {date or (Decimal(value), unit) for date, value, unit in _LITERAL.findall(text)}
    return set(extract_plain_calendar_date_list(text)) | extract_plain_numeric_facts(text)


_RESTRICTION_LOGIC = re.compile(
    r"仅|只|限|若|当|如果|前提|满足|符合|须|必须|"
    r"\b(?:only|if|when|where|provided|requires?|must|eligible|restricted)\b",
    re.I,
)
_UNIT_TOKEN = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")


def _core_units(text: str) -> list[str]:
    return _UNIT_TOKEN.findall(_RESTRICTION_LOGIC.sub(" ", _fold(text)))


def _condition_omitted(original: str, local_text: str, related_text: str, linked) -> bool:
    if any(m.conditions for m in linked):
        return False
    src_core = _core_units(original)
    rel_core = _core_units(related_text)
    if rel_core and len(rel_core) < len(src_core):
        it = iter(src_core)
        if all(unit in it for unit in rel_core):
            return True
    return bool(
        _RESTRICTION_LOGIC.search(original)
        and not any(m.applicable_scope for m in linked)
        and not _RESTRICTION_LOGIC.search(local_text)
        and not (set(src_core) <= set(_core_units(local_text)))
    )


def _normalize_bounds(text):
    text = normalize("NFKC", text).replace("≥", ">=").replace("≤", "<=").replace("≠", "!=")
    text = re.sub(
        r"(?:不低于|不少于|至少|\b(?:at least|no less than))(?=\s*-?\d)", ">=", text, flags=re.I
    )
    return re.sub(
        r"(?:不高于|不超过|至多|\b(?:at most|no more than))(?=\s*-?\d)", "<=", text, flags=re.I
    )


_OPERAND = r"(?:\d+\.\d+|\w+)"
_ORDERED_PAIR = re.compile(rf"\(?\b({_OPERAND})\b\)?\s*([/-])\s*(?=\(?\b({_OPERAND})\b\)?)")


_ISO_DATE = re.compile(r"\d{4}-\d\d-\d\d")


def _ordered_pairs(text):
    text = _arithmetic_text(_ISO_DATE.sub(" ", _fold(text)))
    text = text.replace("除以", "/").replace("乘以", "*").replace("减去", "-").replace("加上", "+")
    text = text.translate(str.maketrans("÷减乘加", "/-*+"))
    return set(_ORDERED_PAIR.findall(text))


def _operand_drift(src, text):
    expected, actual = _ordered_pairs(src), _ordered_pairs(text)
    if not expected or not actual:
        return False
    for left, op, right in expected - actual:
        if (right, op, left) in actual:
            return True
        for a_l, a_op, a_r in actual:
            if op == a_op and (
                op == "/" or a_l == left or a_r == right
                or all(t.isascii() for t in (left, right, a_l, a_r))
            ):
                return True
    return False


_LOCAL_OPERATOR = r"[<>=!≤≥≠+*%÷×-]"
_FORMULA_PREFIX = re.compile(
    rf"(?:{_LOCAL_OPERATOR}|(?:公式|比值|率|除以|乘以|加上|减去)(?:为|是)?\s*[:：]?)\s*\(?\s*$"
)
_FORMULA_SUFFIX = re.compile(
    rf"^\s*\)?\s*(?:{_LOCAL_OPERATOR}|(?:乘以|除以|加上|减去))"
)
_QUANTITY = re.compile(r"(?:数|量|率|比值)$|^\d+(?:\.\d+)?(?:%|[\u4e00-\u9fff]+)?$")
_CJK_ARITH_OPS = (
    ("*", r"乘"),
    ("/", r"(?<![排剔])除(?!外|非)"),
    ("+", r"加"),
    ("-", r"减"),
)


_PROSE_SLASH_CHAIN = re.compile(rf"\b({_OPERAND})(?:[ \t]*/[ \t]*({_OPERAND})\b)+")
_SLASH_CHOICE_SUFFIX = re.compile(
    r"^\s*(?:共|共计|合计)?\s*(?:[一二两三四五六七八九十]+|\d+)(?:种|类|项|个|选一)"
)


def _arithmetic_text(text):
    if "/" not in text:
        return text

    def chain(match):
        span = match[0]
        parts = [p.strip() for p in span.split("/")]
        # Inspect syntax adjoining the entire slash chain. An equation inside a
        # separate parenthesis or an embedded label digit supplies no evidence.
        before = text[max(0, match.start() - 64) : match.start()]
        after = text[match.end() : match.end() + 64]
        if (
            _FORMULA_PREFIX.search(before)
            or _FORMULA_SUFFIX.match(after)
            or re.search(r"公式|比值|比率|率为|除以", parts[0])
            or any(_QUANTITY.search(word) for word in parts)
        ):
            return span
        # Pure ASCII chains are operands unless surrounding prose counts choices.
        if all(word.isascii() for word in parts) and not _SLASH_CHOICE_SUFFIX.match(after):
            return span
        return " ".join(parts)

    return _PROSE_SLASH_CHAIN.sub(chain, text)


def _operators(text):
    normalized = _ISO_DATE.sub(" ", _normalize_bounds(text))
    cleaned = _arithmetic_text(normalized)
    formula_text = (
        cleaned.replace("除以", "/")
        .replace("乘以", "*")
        .replace("减去", "-")
        .replace("加上", "+")
        .replace("×", "*")
        .replace("÷", "/")
    )
    try:
        tree = parse_plain_formula_ast(formula_text, allow_assignment=True)
    except RecursionError:
        tree = None
    if tree is not None:
        found = set()
        stack = [tree]
        while stack:
            node = stack.pop()
            if not isinstance(node, tuple) or not node:
                continue
            tag = node[0]
            if tag == "value":
                found.update(op for op, pattern in _CJK_ARITH_OPS if re.search(pattern, node[1]))
            elif tag in {"+", "*"}:
                found.add(tag)
                stack.extend(node[1])
            elif tag in {"-", "/"}:
                found.add(tag)
                stack.append(node[1])
                stack.append(node[2])
            elif tag == "neg":
                stack.append(node[1])
            elif tag == "call":
                stack.extend(node[2])
        return found
    return {
        op
        for op, pattern in (
            ("*", r"[*×乘]"),
            ("/", r"[/÷]|(?<![排剔])除(?!外|非)"),
            ("+", r"[+加]"),
            ("-", r"减|[\w)]\s*-\s*[\w(]"),
        )
        if re.search(pattern, cleaned)
    }


def _terms(text):
    text = _NEGATION.sub(" ", text.casefold())
    tokens = set(re.findall(r"\b[a-z][a-z0-9_]{2,}\b", text))
    tokens.update(re.findall(r"(?=([\u4e00-\u9fff]{2}))", text))
    return tokens - {"the", "and", "for", "are", "from", "all", "any", "with", "include", "except"}


_CLAUSE_SCOPE = re.compile(r"仅|只|限|若|如果|当|在[^，,；;。\n|]+?时")
_CONJUNCTION_SPLIT = re.compile(r"[，,；;。\n|]|(?:但是?|并且|而且|且|而|并)")


def _negative_clause_changed(target, part, *, implicit):
    original = _NEGATION.search(target)
    if not original:
        return False
    subject = target[:original.start()].strip()
    if subject and subject not in part:
        return False
    part_neg = _NEGATION.search(part)
    if not part_neg:
        return not implicit
    # Reject swapped subject/object where another noun precedes the negation.
    part_subject = part[: part_neg.start()].strip()
    if subject and part_subject and subject not in part_subject:
        return True
    if (
        len(_NEGATION.findall(part)) != len(_NEGATION.findall(target))
        or _RESTRICTION_LOGIC.findall(part) != _RESTRICTION_LOGIC.findall(target)
        or _CLAUSE_SCOPE.findall(part) != _CLAUSE_SCOPE.findall(target)
    ):
        return True
    # A paraphrase may move the marker or change the verb. Keep the final
    # object term attached to this assertion even when that happens.
    tail = target[original.end():].strip().casefold()
    return any(tail.endswith(term) and term not in part.casefold() for term in _terms(tail))


def _assertion_polarity(assertion, src, linked):
    whole = assertion.strip().rstrip("。.")
    clauses = [part.strip() for part in re.split(r"[，,；;。\n|]", whole) if part.strip()]
    neg_clauses = [part for part in clauses if _NEGATION.search(part)]
    targets = [part for part in neg_clauses if src in part]
    if not targets:
        targets = neg_clauses or [part for part in clauses if src in part]
    supported = {whole, *targets}
    verbatim = True
    for claim in linked:
        for scope in (claim.applicable_scope, claim.effective_from, claim.effective_to):
            if scope and not any(_normalize_bounds(scope) in part for part in targets):
                return False
        for value in (claim.summary_claim, *claim.conditions, *claim.exceptions):
            actual = _normalize_bounds(project_markdown(value)).strip().rstrip("。.")
            if actual in supported:
                continue
            verbatim = False
            # A sibling or conjunct cannot supply the marker for a positive assertion.
            for part in _CONJUNCTION_SPLIT.split(actual):
                part = part.strip()
                if not part or part in targets:
                    continue
                implicit = value in claim.exceptions or claim.statement_type == "exception"
                if any(_negative_clause_changed(t, part, implicit=implicit) for t in targets):
                    return False
    if verbatim:
        return bool(linked)
    if len(targets) == 1 and (original := _NEGATION.search(targets[0])):
        subject = targets[0][:original.start()].strip()
        if subject and not any(
            subject in part and _NEGATION.search(part)
            for part in _CONJUNCTION_SPLIT.split(claims_text(linked))
        ) and not any(m.exceptions or m.statement_type == "exception" for m in linked):
            return False
    return None


def _negation_preserved(src, linked, *, assertion=None):
    if assertion:
        result = _assertion_polarity(assertion, src, linked)
        if result is not None:
            return result
    terms = _terms(src)

    def related(value):
        return bool(terms & _terms(value))

    direct = [
        project_markdown(t)
        for m in linked
        for t in (m.summary_claim, *m.conditions, m.applicable_scope)
    ]
    exceptions = [project_markdown(t) for m in linked for t in m.exceptions]
    if any(
        related(t)
        and re.search(r"\b(?:include\w*|allow\w*|accept\w*)\b|计入|包括|纳入", t, re.I)
        and not _NEGATION.search(t)
        for t in direct + exceptions
    ):
        return False
    return (
        any(_NEGATION.search(_normalize_bounds(t)) for t in direct)
        or any(related(t) for t in exceptions)
        or any(
            m.statement_type == "exception" and related(project_markdown(m.summary_claim))
            for m in linked
        )
    )


# Keep quoted arguments byte-sensitive. The general formula matcher folds case,
# which can change the meaning of a quoted format or placeholder.
_COMPARISON = re.compile(
    r"(?:(?<![\w.])([\w.]+)|\))\s*(?:[=<>!≠≤≥]|\b(?:NOT\s+)?(?:LIKE|IN|IS|BETWEEN)\b)", re.I
)


def _predicate_references(text):
    outside = _QUOTED_LITERAL.sub(" ", _fold(text)).replace("`", "")
    names = {name for name in _COMPARISON.findall(outside) if name}
    names.update(re.findall(r"([\w.]+)\s*\(", outside))
    names.update(re.findall(r"[=<>!≠≤≥]\s*([\w.]+)", outside))
    return names


_PREDICATE_TOKEN = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|[\w.]+|<=|>=|!=|<>|\S"
)
_ANNOTATION = re.compile(r"([\w.]+(?:[ \t]+[\w.]+)*)[ \t]*\(([^()\n]+)\)")


_PLACEHOLDERS = {"", "-", "—", "N/A"}


def _prose_note(label, note):
    # A bare SQL identifier can name a call or an operand. Keep such calls intact.
    if any(_IDENTIFIER.fullmatch(_fold(part)) for part in (label, note)):
        return False
    return all(word.isalpha() for word in note.split()) and not re.search(
        r"\b(?:AND|OR|NOT|IS|IN|LIKE|BETWEEN|AS)\b", note, re.I
    )


_CODE_PREFIX = re.compile(r"(`+)([^`]+)\1(?!`)")
_QUOTED_LITERAL = re.compile(r"'(?:''|[^'\n])*'")


def _predicate_view(raw, visible):
    # The Markdown projection preserves offsets but may mask punctuation inside a literal.
    if raw == visible:
        return visible
    return _QUOTED_LITERAL.sub(lambda m: raw[m.start() : m.end()], visible)


def _cell_content(cell):
    code = _CODE_PREFIX.fullmatch(cell)
    return code[2].strip() if code else cell


def _without_placeholders(source):
    if "|" not in source and source.strip() not in _PLACEHOLDERS:
        return None
    rows = []
    found = False
    for line in source.splitlines():
        cells = table_cells(line, strict=True)
        if not cells:
            return None
        values = [_cell_content(c) for c in cells if _cell_content(c) not in _PLACEHOLDERS]
        found |= len(values) != len(cells)
        rows.append(values)
    return rows if found else None


def _neutral_placeholder_claims(rows, linked, *, anchor=None):
    # Require complete source cells per owned row; never pool values across rows.
    start = getattr(anchor, "start_line", None)
    end_line = getattr(anchor, "end_line", None)
    seen = set()
    for claim in linked:
        if claim.exceptions or claim.statement_type == "exception":
            return False
        owned_rows = [
            row
            for idx, row in enumerate(rows)
            if start is None
            or (claim.start_line <= start + idx <= claim.end_line and start + idx <= end_line)
        ]
        if not owned_rows:
            return False
        cells = {value for row in owned_rows for value in row}
        supported = {" ".join(row) for row in owned_rows} | cells
        for field in (
            claim.summary_claim,
            *claim.conditions,
            claim.applicable_scope,
            claim.effective_from,
            claim.effective_to,
        ):
            if not field:
                continue
            for line in project_markdown(field).splitlines():
                parts = table_cells(line, strict=True)
                if not parts:
                    return False
                for part in parts:
                    value = _cell_content(part)
                    if value in _PLACEHOLDERS:
                        continue
                    if value not in supported:
                        return False
                    seen.add(value)
    return all(" ".join(row) in seen or set(row) <= seen for row in rows)


_NUMERIC_NOTE = re.compile(
    r"([^\W\d_]+)([(（])\s*(>=|<=|≥|≤|>|<|=)\s*"
    r"([+-]?[0-9]+(?:\.[0-9]+)?[%‰％°]?[^\W\d_]+)\s*([)）])"
)


def _numeric_annotation(cell):
    match = _NUMERIC_NOTE.fullmatch(cell)
    if not match:
        return None
    label, opening, operator, qualification, closing = match.groups()
    folded_label = _fold(label)
    if folded_label.isascii() or _IDENTIFIER.fullmatch(folded_label) or opening + closing not in {
        "()",
        "（）",
    }:
        return None
    # Only punctuation and the spelling of the comparison may vary. Never fold
    # digits, units, label or qualifier through Unicode compatibility mappings.
    if operator in {">=", "≥"}:
        operator = "(?:>=|≥)"
    elif operator in {"<=", "≤"}:
        operator = "(?:<=|≤)"
    body = rf"\s*{operator}\s*{re.escape(qualification)}"
    return re.compile(rf"{re.escape(label)}\s*(?:\({body}\s*\)|（{body}\s*）|[,，:：;；]{body})")


def _annotation_forms(cell):
    """Return accepted prose spellings and a comparison view without a spurious call."""
    if cell in _PLACEHOLDERS:
        return set(), cell
    if numeric := _numeric_annotation(cell):
        # Keep the original call for the shared claim-local grounding checks.
        return numeric, cell
    match = _ANNOTATION.fullmatch(normalize("NFKC", cell))
    if match and match[2].strip() and _prose_note(match[1], match[2].strip()):
        label, note = match[1], match[2].strip()
        return {f"{label}{sep}{note}" for sep in (":", ",", ";", "—", " ")} | {
            f"{label}({note})"
        }, f"{label}: {note}"
    return {cell}, cell


def _annotation_matches(value, forms):
    if isinstance(forms, re.Pattern):
        return bool(forms.fullmatch(value.strip().removesuffix("。").removesuffix(".").strip()))
    if value.strip() in forms:
        return True
    value = value.strip().removesuffix("。").removesuffix(".").strip()
    if len(forms) > 1:
        value = re.sub(r"\s*([:;,—()])\s*", r"\1", normalize("NFKC", value))
    return value in forms or any(
        _PREDICATE_TOKEN.findall(value) == _PREDICATE_TOKEN.findall(form) for form in forms
    )


_NOTE_SEPARATOR = re.compile(r"\s*[;；,，、:：|—]\s*|\s+-\s+|\s+")


def _predicate_field(field, expected, forms, fields, *, owned=False):
    if owned and expected and forms:
        # Work backwards from the exact suffix. No punctuation inside a literal
        # or an annotation can split the executable expression.
        sentence = field.removesuffix("。").removesuffix(".").rstrip()
        if sentence.endswith("`") and "`" not in expected:
            code = re.search(r"(`+)([^`]+)\1$", sentence)
            if code and re.search(r"[;；,，、:：|—\s]$", sentence[: code.start()]):
                sentence = sentence[: code.start()] + code[2].strip()
        tokens = list(_PREDICATE_TOKEN.finditer(sentence))
        if len(tokens) > len(expected):
            suffix = tokens[-len(expected) :]
            prefix = sentence[: suffix[0].start()]
            if [t[0] for t in suffix] == expected:
                separator = re.search(r"[;；,，、:：|—]\s*$|\s-\s+$|\s+$", prefix)
                if separator and _annotation_matches(prefix[: separator.start()], forms):
                    return True, True
    if (not expected or expected[0] != "`") and (code := _CODE_PREFIX.match(field)):
        field = code[2].strip() + field[code.end() :]
    tokens = _PREDICATE_TOKEN.finditer(field)
    for token in expected:
        match = next(tokens, None)
        if not match or match[0] != token:
            return False, False
    tail = field[match.end() :]
    if not tail:
        return True, not forms or any(_annotation_matches(t, forms) for t in fields)
    separator = _NOTE_SEPARATOR.match(tail)
    if not separator and not tail.startswith(("(", "（")):
        return False, False
    note = tail.strip()
    if note.startswith(("(", "（")):
        note = note.rstrip("。.").strip()
        if note[0] + note[-1] not in {"()", "（）"}:
            return False, False
        note = note[1:-1]
    elif separator:
        note = tail[separator.end() :]
        # Never treat an ASCII minus before a numeric note as punctuation.
        if "-" in separator[0] and (
            isinstance(forms, re.Pattern) or re.match(r"^\s*[+-]?\d", note)
        ):
            return False, False
    accepted = _annotation_matches(note, forms)
    return accepted, accepted


_FENCE_RE = re.compile(r"^\s*(?P<item>(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)?(?P<run>`{3,}|~{3,})")
_EXTRA_EXEC = re.compile(
    r"\b(?:AND|OR|NOT|IN|IS|LIKE|BETWEEN|CASE|WHEN|WHERE)\b|[=<>!≠≤≥]|'(?:''|[^'])*'|\d",
    re.I,
)


def _fenced_lines(numbered_lines):
    fence = None
    for number, line in numbered_lines:
        match = _FENCE_RE.match(line)
        if fence is None:
            if not match or (match["run"][0] == "`" and "`" in line[match.end() :]):
                continue
            indent = len(line[: match.start("run")].expandtabs(4))
            if not match["item"] and indent > 3:
                continue
            max_indent = (indent if match["item"] else 0) + 3
            fence = (max_indent, match["run"])
        else:
            max_indent, delimiter = fence
            if (
                match
                and not match["item"]
                and len(line[: match.start("run")].expandtabs(4)) <= max_indent
                and match["run"].startswith(delimiter)
                and not line[match.end() :].strip()
            ):
                fence = None
        yield number


def _line_in_fence(lines, index):
    return index in _fenced_lines((i, lines[i]) for i in range(index + 1))


def _is_pipe_table_line(line):
    stripped = line.lstrip()
    return stripped.startswith("|") and not stripped.startswith(("||",))


def _is_delimiter_cells(cells):
    return bool(cells) and all(re.fullmatch(r":?-{3,}:?", c) for c in cells)


def _table_header(lines, index, width):
    # Only a contiguous pipe-framed Markdown table outside fenced code supplies labels.
    if index <= 0 or _line_in_fence(lines, index) or not _is_pipe_table_line(lines[index]):
        return None
    for pos in range(index - 1, 0, -1):
        if not _is_pipe_table_line(lines[pos]):
            break
        cells = table_cells(lines[pos], strict=True)
        if len(cells) != width:
            break
        if _is_delimiter_cells(cells):
            if not _is_pipe_table_line(lines[pos - 1]):
                break
            # Any preceding pipe line joins this candidate to an earlier block.
            if pos >= 2 and (
                _is_pipe_table_line(lines[pos - 2])
                or (
                    "|" in lines[pos - 2]
                    and len(table_cells(lines[pos - 2], strict=True)) >= 2
                )
            ):
                break
            header = table_cells(lines[pos - 1], strict=True)
            labels = [_cell_content(cell).strip() for cell in header]
            if (
                len(header) == width and all(labels) and len(set(labels)) == width
                and not _is_delimiter_cells(labels)
            ):
                return header
            break
    return None


_CELL_SEPARATOR = r"(?:\s*[|,，;；:：]\s*|\s+)"


def _complete_row(cells, header):
    values = [re.escape(_cell_content(c)) for c in cells]
    layouts = [_CELL_SEPARATOR.join(values)]
    if header:
        pairs = (
            rf"{re.escape(label)}(?:\s*[:：]\s*|\s+){value}"
            for label, value in zip(header, values, strict=True)
        )
        layouts.append(_CELL_SEPARATOR.join(pairs))
    return re.compile(rf"(?:{'|'.join(layouts)})[。.]?")


_FLAT_SEPARATORS = (
    re.compile(r"[ \t]+"), re.compile(r"[ \t]*[|,，;；:：、—][ \t]*|[ \t]+-[ \t]+")
)
_PROSE_SEPARATORS = (*_FLAT_SEPARATORS, re.compile(r" ?的 ?"))
_LABEL_SEPARATORS = (re.compile(r"[ \t]+"), re.compile(r"[ \t]*[:：][ \t]*"))


def _value_end(field, pos, value):
    if field.startswith(value, pos):
        return pos + len(value)
    code = _CODE_PREFIX.match(field, pos)
    if code and code[2].strip() == value:
        return code.end()
    return None


def _matches_header_prose(field, cells, header, *, allow_flat) -> bool:
    if not header or len(header) != len(cells) or len(header) > 128:
        return False
    # Keep duplicate positions, even across layouts. Only one parse may finish.
    positions = [(0, True)]
    if allow_flat:
        positions.append((0, False))
    budget = 256
    for index, (label, cell) in enumerate(zip(header, cells, strict=True)):
        value = _cell_content(cell)
        if not label or not value:
            return False
        counts = ()
        if re.fullmatch(r"[0-9]+", value) and re.fullmatch(r"[\u3400-\u9fff]{2,}数", label):
            counts = tuple(
                label[:-2] + left + value + right + label[-2]
                for left in ("", " ") for right in ("", " ")
            )
        starts = positions if not index else [
            (match.end(), labeled) for pos, labeled in positions
            for separator in (_PROSE_SEPARATORS if labeled else _FLAT_SEPARATORS)
            if (match := separator.match(field, pos))
        ]
        budget -= len(starts)
        if budget < 0:
            return False
        positions = []
        for pos, labeled in starts:
            if not labeled:
                if (end := _value_end(field, pos, value)) is not None:
                    positions.append((end, False))
                continue
            if field.startswith(label, pos):
                for separator in _LABEL_SEPARATORS:
                    match = separator.match(field, pos + len(label))
                    if match and (end := _value_end(field, match.end(), value)) is not None:
                        positions.append((end, True))
            for count in counts:
                if field.startswith(count, pos):
                    positions.append((pos + len(count), True))
        if not positions:
            return False
    return sum(field[pos:] in ("", "。", ".") for pos, _ in positions) == 1


def _fenced_line_numbers(spans):
    lines = {}
    ordered = sorted(spans, key=lambda s: (s.start_line, s.start_offset or 0))
    for sp in ordered:
        for number, line in enumerate(sp.text.splitlines(), sp.start_line):
            lines.setdefault(number, line)
    return set(_fenced_lines(lines.items()))


def _row_layout(cells, lines, index, span, line_number, fenced_lines=None):
    if fenced_lines and line_number is not None and line_number in fenced_lines:
        return _complete_row(cells, None)
    if span and line_number is not None:
        context = span.text.splitlines()
        pos = line_number - span.start_line
        if 0 <= pos < len(context) and context[pos] == lines[index]:
            lines, index = context, pos
    return _complete_row(cells, _table_header(lines, index, len(cells)))


def _anchor_is_partial_line(anchor, raw_line, line_number, span):
    if span is not None and (
        getattr(span, "start_offset", None) is not None
        or getattr(span, "end_offset", None) is not None
    ):
        return True
    a_start = getattr(anchor, "start_offset", None)
    a_end = getattr(anchor, "end_offset", None)
    if a_start is None and a_end is None:
        return False
    if span is not None and line_number is not None:
        span_lines = span.text.splitlines()
        pos = line_number - span.start_line
        if 0 <= pos < len(span_lines) and span_lines[pos] == raw_line:
            return False
    return True


def _claim_owns_row(claim, anchor, raw_line, line_number, *, single_line=False):
    if line_number is None:
        return True
    end_line = getattr(anchor, "end_line", None)
    if single_line:
        if not (claim.start_line == line_number == claim.end_line <= end_line):
            return False
    elif not (claim.start_line <= line_number <= claim.end_line and line_number <= end_line):
        return False
    a_start = getattr(anchor, "start_offset", None)
    a_end = getattr(anchor, "end_offset", None)
    c_start = getattr(claim, "start_offset", None)
    c_end = getattr(claim, "end_offset", None)
    single_claim_line = claim.start_line == line_number == claim.end_line
    if a_start is not None and a_end is not None:
        if c_start is not None and c_end is not None and single_claim_line:
            if not (c_start <= a_start and c_end >= a_end):
                return False
    elif c_start is not None and c_end is not None and single_claim_line:
        if c_start > 0 or (c_end - c_start) < len(raw_line):
            return False
    return True


def _owned_physical_row(claim, anchor, span, line_number, raw_line):
    # Stage1Mention is scoped by the per-source claims map in _decide.
    if span is None or line_number is None or not hasattr(anchor, "start_line"):
        return False
    if not (
        anchor.end_line == line_number == claim.end_line
        and span.start_line <= anchor.start_line <= line_number
        and span.start_line <= claim.start_line <= line_number <= span.end_line
        and anchor.source_id == span.source_id == getattr(claim, "source_id", span.source_id)
        and anchor.section_id == span.section_id == claim.section_id
        and not _anchor_is_partial_line(anchor, raw_line, line_number, span)
    ):
        return False
    for item in (anchor, claim):
        offsets = (item.start_offset, item.end_offset)
        if offsets != (None, None) and not (
            item.start_line == line_number and offsets == (0, len(raw_line))
        ):
            return False
    lines = span.text.splitlines()
    pos = line_number - span.start_line
    if pos >= len(lines) or lines[pos] != raw_line or _line_in_fence(lines, pos):
        return False
    if claim.start_line != line_number and not _owns_header_and_one_row(
        claim, lines, pos, len(table_cells(raw_line, strict=True))
    ):
        return False
    if anchor.start_line == line_number:
        return anchor.text == raw_line
    cells = table_cells(raw_line, strict=True)
    return (
        anchor.start_line == line_number - 2
        and anchor.text.splitlines() == lines[pos - 2:pos + 1]
        and not _is_delimiter_cells(cells)
        and _owns_header_and_one_row(anchor, lines, pos, len(cells))
    )


def _owns_header_and_one_row(claim, lines, pos, width):
    if pos < 2 or claim.start_line != claim.end_line - 2:
        return False
    delimiter = table_cells(lines[pos - 1], strict=True)
    return (
        len(delimiter) == width and _is_delimiter_cells(delimiter)
        and bool(_table_header(lines, pos, width))
    )


def _without_scope_or_exceptions(claim):
    return not (
        claim.exceptions or claim.statement_type == "exception" or claim.applicable_scope
        or claim.effective_from or claim.effective_to
    )


def _row_rendering(claim, source) -> bool | None:
    """Return None outside the two-cell layout, otherwise check raw tokens and note."""
    cells = table_cells(source, strict=True)
    if len(cells) != 2:
        return None
    predicate, note = map(_cell_content, cells)
    outside = _QUOTED_LITERAL.sub(" ", predicate).replace("`", "")
    pred_check = _QUOTED_LITERAL.sub("__Q__", predicate).replace("`", "")
    if "'" in outside or not _COMPARISON.search(pred_check) or not note:
        return None
    if not _without_scope_or_exceptions(claim):
        return False
    forms, _ = _annotation_forms(note)
    expected = _PREDICATE_TOKEN.findall(predicate)
    summary = claim.summary_claim.strip()
    if not claim.conditions:
        return summary == source.strip() or _predicate_field(
            summary, expected, forms, [], owned=True
        )[1]
    if _PREDICATE_TOKEN.findall(_cell_content(summary)) == expected:
        return len(claim.conditions) == 1 and _annotation_matches(claim.conditions[0], forms)
    if len(claim.conditions) == 1 and _annotation_matches(claim.conditions[0], forms):
        # The note is intact, but the summary changed the predicate.
        return False
    if _predicate_field(summary, expected, forms, [], owned=True)[1]:
        # A complete inline representation already consumed both source cells.
        return False
    return None


def _owned_typed_prose_annotation(source, linked, anchor, span, *, excluded):
    if excluded or len(linked) != 1 or "|" not in source:
        return None
    claim = linked[0]
    row = source.splitlines()[-1]
    if not _owned_physical_row(claim, anchor, span, claim.end_line, row):
        return None
    return _row_rendering(claim, row)


def _proved_neighbor(claim, anchor, span, fenced_lines):
    if span is None or not hasattr(anchor, "start_line") or not (
        span.start_line <= claim.start_line <= claim.end_line <= span.end_line
        and (claim.end_line < anchor.start_line or claim.start_line > anchor.end_line)
        and claim.section_id == span.section_id == anchor.section_id
        and anchor.source_id == span.source_id == getattr(claim, "source_id", span.source_id)
        and claim.start_offset is None and claim.end_offset is None
        and span.start_offset is None and span.end_offset is None
        and claim.end_line - claim.start_line in (0, 2)
        and not any(n in (fenced_lines or ()) for n in range(claim.start_line, claim.end_line + 1))
    ):
        return False
    lines = span.text.splitlines()
    pos = claim.end_line - span.start_line
    if pos >= len(lines) or _line_in_fence(lines, pos):
        return False
    if claim.start_line != claim.end_line and not _owns_header_and_one_row(
        claim, lines, pos, len(table_cells(lines[pos], strict=True))
    ):
        return False
    if _row_rendering(claim, lines[pos]):
        return True
    return (
        not claim.conditions and _without_scope_or_exceptions(claim)
        and _matches_table_rendering(claim, lines, pos, anchor_includes_header=False)
    )


def _matches_owned_table_claim(claim, anchor, span, line_number, raw_line, fenced_lines):
    if (
        claim.conditions or not _without_scope_or_exceptions(claim)
        or not _owned_physical_row(claim, anchor, span, line_number, raw_line)
        or (fenced_lines and not fenced_lines.isdisjoint(range(claim.start_line, line_number + 1)))
    ):
        return False
    return _matches_table_rendering(
        claim, span.text.splitlines(), line_number - span.start_line,
        anchor_includes_header=anchor.start_line != line_number,
    )


def _matches_table_rendering(claim, lines, pos, *, anchor_includes_header):
    # Match both sides before Markdown projection can erase identifier characters.
    field = claim.summary_claim.strip()
    cells = table_cells(lines[pos], strict=True)
    if not cells or len(cells) > 128 or not all(map(_cell_content, cells)):
        return False
    header = _table_header(lines, pos, len(cells))
    if not header:
        return False
    include_header = claim.start_line != claim.end_line
    if include_header and not _owns_header_and_one_row(claim, lines, pos, len(cells)):
        return False
    complete = include_header or anchor_includes_header
    if complete and field.startswith("|") and field.endswith("|"):
        return list(map(_cell_content, table_cells(field, strict=True))) == list(
            map(_cell_content, cells)
        )
    return _matches_header_prose(field, cells, header, allow_flat=complete)


def _repeated_literal(cells, index, predicate):
    # An inline code value may already be supplied verbatim by a quoted argument
    # (including Markdown's escaped pipe). Never infer a missing numeric cell.
    if len(cells) != 3 or index != 1 or not _CODE_PREFIX.fullmatch(cells[0]):
        return False
    value = _cell_content(cells[0])
    return "|" in value and any(
        literal[1:-1].replace(r"\|", "|") == value for literal in _QUOTED_LITERAL.findall(predicate)
    )


def _predicate_annotations(
    source, original, linked, *, excluded, raw, anchor, span, fenced_lines=None, rendered=False
):
    """Check raw predicate tokens before normalizing the structured comparison view."""
    if "|" not in source:
        return original, False
    visible = []
    references = {}
    opposite_names = set()
    for claim in linked:
        if not excluded and claim.statement_type == "exception":
            return original, True
        qualifiers = claim.exceptions if excluded else claim.conditions
        opposite = claim.conditions if excluded else claim.exceptions
        fields = (
            claim.summary_claim,
            *qualifiers,
            claim.applicable_scope,
            claim.effective_from,
            claim.effective_to,
        )
        values = [_predicate_view(t, project_markdown(t)).strip() for t in fields if t]
        visible.append((claim, values))
        for field in values:
            references[field] = _predicate_references(field)
        for field in opposite:
            opposite_names.update(_predicate_references(project_markdown(field)))
    rows = source.splitlines()
    exact = _predicate_view(raw, source)
    start = getattr(anchor, "start_line", None)
    accepted, suspect = set(), set()
    lines = exact.splitlines()
    raw_lines = raw.splitlines()
    header_anchor = (
        span is not None and start is not None and len(raw_lines) >= 2
        and _is_delimiter_cells(table_cells(raw_lines[1], strict=True))
    )
    if header_anchor and len(raw_lines) != 3:
        return original, True
    if (
        span is not None
        and start is not None
        and len(raw_lines) >= 2
        and "|" in raw_lines[0]
        and "|" in raw_lines[1]
        and re.fullmatch(r"[\s|:\-]+", raw_lines[1])
        and not header_anchor
    ):
        return original, True
    for n, row in enumerate(lines):
        if "|" not in row or not _COMPARISON.search(
            _QUOTED_LITERAL.sub("__Q__", row).replace("`", "")
        ):
            continue
        cells = table_cells(row, strict=True)
        if not cells:
            return original, True
        projected = table_cells(rows[n], strict=True)
        if len(projected) != len(cells):
            return original, True
        # Validate quote integrity across every qualifying cell on the row before matching.
        for check_cell in cells:
            check_pred = _cell_content(check_cell)
            check_outside = _QUOTED_LITERAL.sub(" ", check_pred).replace("`", "")
            check_cmp = _QUOTED_LITERAL.sub("__Q__", check_pred).replace("`", "")
            if "'" in check_pred and _COMPARISON.search(check_cmp) and "'" in check_outside:
                return original, True
        line_number = start + n if start is not None else None
        raw_line = raw_lines[n] if n < len(raw_lines) else row
        for i, cell in enumerate(cells):
            predicate = _cell_content(cell)
            outside = _QUOTED_LITERAL.sub(" ", predicate).replace("`", "")
            pred_check = _QUOTED_LITERAL.sub("__Q__", predicate).replace("`", "")
            if not _COMPARISON.search(pred_check):
                continue
            if "'" in outside:
                return original, True
            is_two_cell = i == 0 and all(not c for c in cells[i + 2 :])
            repeated = _repeated_literal(cells, i, predicate)
            if not is_two_cell and not repeated:
                if _anchor_is_partial_line(anchor, raw_line, line_number, span):
                    return original, True
                layout = None
                covered = False
                for claim, fields in visible:
                    owns = not header_anchor and _claim_owns_row(
                        claim, anchor, raw_line, line_number, single_line=True
                    )
                    # Compile the compatibility regex only for a single-line owner.
                    if owns and layout is None and all(cells):
                        layout = _row_layout(cells, raw_lines, n, span, line_number, fenced_lines)
                    opposite = claim.conditions if excluded else claim.exceptions
                    if opposite:
                        return original, True
                    for field in fields:
                        key = (id(claim), field)
                        matched = owns and (
                            field == row.strip() or (layout is not None and layout.fullmatch(field))
                        )
                        if matched or (
                            len(linked) == 1 and not excluded and all(cells)
                            and _matches_owned_table_claim(
                                claim, anchor, span, line_number, raw_line, fenced_lines
                            )
                        ):
                            covered = True
                            accepted.add(key)
                        else:
                            suspect.add(key)
                if not covered:
                    return original, True
                break
            suffix = _cell_content(cells[i + 1]) if i + 1 < len(cells) else ""
            forms, comparison = _annotation_forms(suffix)
            numeric = isinstance(forms, re.Pattern)
            if numeric and _anchor_is_partial_line(anchor, raw_line, line_number, span):
                return original, True
            expected = _PREDICATE_TOKEN.findall(predicate)
            names = _predicate_references(predicate)
            if names & opposite_names:
                return original, True
            # Different rows may legitimately share an operand. Reject a related field
            # unless it matches a predicate on a row owned by that same claim.
            covered = False
            for claim, fields in visible:
                if span is not None and start is not None and hasattr(claim, "section_id"):
                    owns_row = _owned_physical_row(
                        claim, anchor, span, line_number, raw_line
                    ) and line_number not in (fenced_lines or ())
                else:
                    owns_row = _claim_owns_row(claim, anchor, raw_line, line_number)
                opposite_fields = claim.conditions if excluded else claim.exceptions
                if opposite_fields and (
                    owns_row or any(_EXTRA_EXEC.search(x) for x in opposite_fields)
                ):
                    return original, True
                inline = (
                    rendered and is_two_cell and not claim.conditions
                    and line_number == anchor.end_line
                )
                claim_complete = False
                pending_subject_keys = []
                for field in fields:
                    item_key = (id(claim), field)
                    if inline or field in (row.strip(), exact.strip()):
                        valid = complete = True
                    else:
                        valid, complete = _predicate_field(field, expected, forms, fields)
                    if valid and owns_row:
                        accepted.add(item_key)
                    elif owns_row and _annotation_matches(field, forms):
                        accepted.add(item_key)
                    elif (
                        (numeric or repeated)
                        and owns_row
                        and _fold(field.strip().strip("`")) in names
                    ):
                        pending_subject_keys.append(item_key)
                    elif (numeric or repeated) and (owns_row or _EXTRA_EXEC.search(field)):
                        suspect.add(item_key)
                    elif names & references[field] or (
                        start is not None and (owns_row or _EXTRA_EXEC.search(field))
                    ):
                        suspect.add(item_key)
                    if complete and owns_row:
                        covered = True
                        claim_complete = True
                for item_key in pending_subject_keys:
                    if claim_complete:
                        accepted.add(item_key)
                    else:
                        suspect.add(item_key)
            if not covered:
                return original, True
            if comparison != suffix:
                projected[i + 1] = comparison
                rows[n] = " | ".join(projected)
    return _normalize_bounds("\n".join(rows)), bool(suspect - accepted)


_ORDER_COMPARATORS = {"<", "<=", ">", ">=", "≤", "≥", "="}
_PREDICATE_HEAD = re.compile(r"(?:[\w.]+|`[^`]+`)\s*(NOT\s+IN\b|IN\b|<=|>=|!=|[=<>≤≥])")


def _operator_diagnosis(source, linked, anchor, span=None):
    """Prove a single operator change in an otherwise complete owned predicate."""
    cells = table_cells(source, strict=True)
    if len(cells) not in (1, 2) or len(linked) != 1:
        return None
    claim = linked[0]
    start = getattr(anchor, "start_line", None)
    if _anchor_is_partial_line(anchor, source, start, span):
        return None
    if not _claim_owns_row(claim, anchor, source, start, single_line=False):
        return None
    if (
        claim.conditions
        or claim.exceptions
        or claim.applicable_scope
        or claim.effective_from
        or claim.effective_to
    ):
        return None
    predicate = _cell_content(cells[0])
    field = claim.summary_claim.strip()
    before = _PREDICATE_HEAD.match(predicate)
    after = _PREDICATE_HEAD.match(field)
    if not before or not after or before[1] == after[1]:
        return None
    operators = {" ".join(op.split()) for op in (before[1], after[1])}
    if operators <= _ORDER_COMPARATORS:
        required = {"CONDITION_OMISSION", "MISSING_OBLIGATION"}
    elif operators in ({"=", "!="}, {"IN", "NOT IN"}):
        required = {"NEGATION_INVERSION"}
    else:
        return None
    restored = field[: after.start(1)] + before[1] + field[after.end(1) :]
    forms, _ = _annotation_forms(_cell_content(cells[1]) if len(cells) == 2 else "")
    if _predicate_field(restored, _PREDICATE_TOKEN.findall(predicate), forms, [restored])[1]:
        return required
    return None


# Keep the Stage 1 comparison entry point while avoiding a second Markdown projection.
structured_defects = plain_structured_defects


def trace_defects(
    inventory,
    vote,
    claims,
    *,
    evidence_by_id=None,
    role=None,
    legacy=False,
    span=None,
    fenced_lines=None,
):
    obligations = {o.id: o for o in inventory.obligations}
    vote_source_id = getattr(vote, "source_id", None)
    claim_order = {mid: idx for idx, mid in enumerate(claims)}

    def anchor(oid):
        return evidence_by_id[oid] if evidence_by_id is not None else obligations[oid].source_span

    def evidence_key(ev):
        if hasattr(ev, "start_line") and hasattr(ev, "end_line"):
            return (
                getattr(ev, "source_id", None),
                ev.start_line,
                ev.end_line,
                getattr(ev, "start_offset", None),
                getattr(ev, "end_offset", None),
            )
        return ("span", ev)

    def starts_line(o):
        return not getattr(anchor(o.id), "start_offset", None)

    def projected_literal(o):
        value = getattr(o, "value_or_operator", None) or ""
        at_start = starts_line(o) and o.source_span.startswith(value)
        return _normalize_bounds(project_markdown(value, line_start=at_start).strip())

    structured_cache = {}

    def check(d, codes):
        o = obligations[d.obligation_id]
        linked = [claims[k] for k in d.claim_ids]
        if not linked:
            yield defect("MISSING_OBLIGATION", quote=o.source_span)
            return
        if o.kind in {
            "FORMULA",
            "EXCEPTION",
            "CONDITION",
            "NEGATION",
            "FILTER",
            "BOUNDARY",
        } and all(m.statement_type in NARRATIVE_TYPES for m in linked):
            yield defect(
                "CLASSIFICATION_LOSS",
                quote=o.source_span,
                detail="Qualified statements require a substantive route",
            )
        visible_source = project_markdown(o.source_span, line_start=starts_line(o))
        text = _normalize_bounds(claims_text(linked, source=o.source_span, visible=visible_source))
        original = _normalize_bounds(visible_source)
        lit_norm = projected_literal(o)
        placeholder_rows = None if legacy else _without_placeholders(visible_source)
        content = None
        if placeholder_rows is not None:
            content = _normalize_bounds(" | ".join(c for row in placeholder_rows for c in row))
            if lit_norm in _PLACEHOLDERS:
                lit_norm = ""
        structured_source = original
        drift = False
        rendering = None
        predicate_claims = linked
        table_predicate = (
            not legacy
            and "|" in o.source_span
            and _COMPARISON.search(_QUOTED_LITERAL.sub("__Q__", o.source_span).replace("`", ""))
        )
        proved_neighbors = set()
        if table_predicate:
            ev = anchor(o.id)
            if len(linked) > 1:
                predicate_claims = [
                    m for m in linked if not _proved_neighbor(m, ev, span, fenced_lines)
                ]
                if predicate_claims and len(predicate_claims) < len(linked):
                    proved_neighbors = {id(m) for m in linked} - {id(m) for m in predicate_claims}
            fenced = (
                fenced_lines and hasattr(ev, "start_line")
                and not fenced_lines.isdisjoint(range(ev.start_line, ev.end_line + 1))
            )
            if not fenced:
                rendering = _owned_typed_prose_annotation(
                    o.source_span, predicate_claims, ev, span, excluded=o.polarity == "EXCLUDED"
                )
        if table_predicate and (
            o.kind in {"FILTER", "CONDITION", "FORMULA", "BOUNDARY"} or rendering is not None
        ):
            structured_source, drift = _predicate_annotations(
                visible_source,
                original,
                predicate_claims,
                excluded=o.polarity == "EXCLUDED",
                raw=o.source_span,
                anchor=anchor(o.id),
                span=span,
                fenced_lines=fenced_lines,
                rendered=rendering is True,
            )
            drift |= rendering is False
        if proved_neighbors and not drift:
            text = _normalize_bounds(
                claims_text(predicate_claims, source=o.source_span, visible=visible_source)
            )
        lit_vals = _literals(lit_norm, legacy=legacy) if lit_norm else set()
        src = lit_norm if lit_vals else original
        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", lit_norm):
            literal_with_unit = lit_norm
            if not lit_norm.endswith("%"):
                value = Decimal(lit_norm)
                values = _literals(original, legacy=legacy)
                if (value, "%") in values and (value, "") not in values:
                    literal_with_unit += "%"
            src = literal_with_unit
            amount = re.escape(literal_with_unit.removesuffix("%"))
            if literal_with_unit.endswith("%"):
                amount += r"\s*%"
            comparisons = set(
                re.findall(r"(>=|<=|!=|<>|[><≥≤=])\s*" + amount + r"(?!\d|\.\d)", original)
            )
            if len(comparisons) == 1:
                src = comparisons.pop() + " " + literal_with_unit
        local_text = text
        related_ids = list(
            dict.fromkeys(
                mid
                for row in vote.dispositions
                if row.disposition == "COVERED" and anchor(row.obligation_id) == anchor(o.id)
                for mid in row.claim_ids
            )
        )
        if not legacy:
            related_ids.sort(
                key=lambda mid: (
                    getattr(claims[mid], "start_line", 0) or 0,
                    getattr(claims[mid], "start_offset", 0) or 0,
                    getattr(claims[mid], "end_line", 0) or 0,
                    getattr(claims[mid], "end_offset", 0) or 0,
                    claim_order.get(mid, 0),
                    mid,
                )
            )
        related_claims = [claims[mid] for mid in related_ids] if related_ids else linked
        if proved_neighbors and not drift:
            filtered_related = [m for m in related_claims if id(m) not in proved_neighbors]
            if filtered_related:
                related_claims = filtered_related
        related_text = _normalize_bounds(
            claims_text(related_claims, source=o.source_span, visible=visible_source)
        )
        original_values = _literals(original, legacy=legacy)
        shared_values = (
            not lit_vals
            and original_values
            and any(
                row.disposition == "COVERED"
                and row.obligation_id != o.id
                and anchor(row.obligation_id) == anchor(o.id)
                and original_values
                <= _literals(
                    projected_literal(obligations[row.obligation_id]),
                    legacy=legacy,
                )
                for row in vote.dispositions
            )
        )
        if shared_values or (
            not lit_norm and (len(original_values) > 1 or len(_extract_calls(src)) > 1)
        ):
            text = related_text
        expression = (
            lit_norm
            if lit_norm and _operators(lit_norm) and len(lit_norm.strip()) > 1
            else original
        )
        if o.kind == "FORMULA" and (
            not _operators(expression) <= _operators(text)
            or (
                not _matches(expression, _fold(text), legacy=legacy)
                and _operand_drift(expression, text)
            )
        ):
            yield defect("FORMULA_OR_UNIT_DRIFT", quote=o.source_span)
        # A placeholder cannot establish polarity or hide an explicit negative in another cell.
        negative_source = content if content is not None else lit_norm or src
        if (
            placeholder_rows is not None
            and (o.kind in {"NEGATION", "EXCEPTION"} or o.polarity == "EXCLUDED")
            and not _NEGATION.search(negative_source)
        ):
            if _NEGATION.search(local_text) or not _neutral_placeholder_claims(
                placeholder_rows, linked, anchor=anchor(o.id)
            ):
                yield defect("NEGATION_INVERSION", quote=o.source_span)
        elif (
            o.kind in {"NEGATION", "EXCEPTION"}
            or o.polarity == "EXCLUDED"
            or ((content is not None or o.kind == "FILTER") and _NEGATION.search(negative_source))
        ) and not _negation_preserved(
            negative_source, linked,
            assertion=original if not legacy and o.kind in {"NEGATION", "EXCEPTION"} else None,
        ):
            yield defect("NEGATION_INVERSION", quote=o.source_span)
        if o.kind in {"CONDITION", "FILTER"} and not lit_vals:
            if (
                lit_norm
                and not _matches(lit_norm, _fold(local_text), legacy=legacy)
                and (
                    legacy
                    or not (
                        any(
                            prose_parenthetical_preserved(
                                lit_norm, _normalize_bounds(project_markdown(m.summary_claim))
                            )
                            for m in linked
                        )
                        or claim_local_prose_fragment_preserved(lit_norm, linked)
                    )
                )
            ):
                yield defect("CONDITION_OMISSION", quote=o.source_span)
            elif not lit_norm and _condition_omitted(
                content if content is not None else original, local_text, related_text, linked
            ):
                yield defect("CONDITION_OMISSION", quote=o.source_span)
        # A placeholder cannot satisfy an obligation even if the model voted COVERED.
        redacted_only = (
            not legacy
            and REDACTED_MAPPING in local_text
            and not local_text.replace(REDACTED_MAPPING, "").strip()
        )
        if (
            redacted_only
            or not _literals(src, legacy=legacy) <= _literals(text, legacy=legacy)
            or any(
                (
                    re.search(rf"(?:{op})(?=\s*[+-]?\d)", src)
                    or re.search(rf"[\w)]\s*(?:{op})\s*\w", src)
                )
                and not re.search(pattern, text, re.I)
                for op, pattern in _COMPARISONS
            )
        ):
            yield defect("MISSING_OBLIGATION", quote=o.source_span)
        intervals = {
            (m.effective_from, m.effective_to)
            for m in related_claims
            if m.effective_from or m.effective_to
        }
        if legacy:
            if lit_norm and _extract_calls(lit_norm):
                yield from plain_structured_defects(
                    lit_norm, local_text, allow_prose_parenthetical=False
                )
                yield from plain_structured_defects(
                    original,
                    related_text,
                    intervals=intervals or None,
                    allow_prose_parenthetical=False,
                )
            else:
                yield from plain_structured_defects(src, text, allow_prose_parenthetical=False)
                yield from plain_structured_defects(
                    original,
                    related_text,
                    intervals=intervals or None,
                    allow_prose_parenthetical=False,
                )
            return
        norm_intervals = frozenset(intervals) if intervals else None
        if lit_norm and _extract_calls(lit_norm):
            calls = (
                (lit_norm, local_text, None, linked),
                (original, related_text, norm_intervals, related_claims),
            )
        else:
            calls = (
                (src, text, None, related_claims if text is related_text else linked),
                (original, related_text, norm_intervals, related_claims),
            )
        ev_key = evidence_key(anchor(o.id))
        rel_key = tuple(sorted(related_ids or d.claim_ids))
        emitted = set()
        for expected, actual, call_intervals, claim_scope in calls:
            raw_src = None
            if expected == original:
                if structured_source == original:
                    raw_src = visible_source
                expected = structured_source
            scope_key = tuple(getattr(c, "mention_id", None) or id(c) for c in claim_scope)
            key = (
                role,
                vote_source_id,
                ev_key,
                rel_key,
                expected,
                raw_src,
                actual,
                call_intervals,
                scope_key,
            )
            results = structured_cache.get(key)
            if results is None:
                results = tuple(
                    structured_defects(
                        expected,
                        actual,
                        intervals=call_intervals,
                        claims=claim_scope,
                        raw_source=raw_src,
                    )
                )
                structured_cache[key] = results
            for item in results:
                sig = (item.code, item.quote, item.detail, item.claim_id)
                if sig in emitted:
                    continue
                emitted.add(sig)
                yield item.model_copy()
        if drift and "FORMULA_OR_UNIT_DRIFT" not in codes:
            required = None
            if set(related_ids) == set(d.claim_ids):
                required = _operator_diagnosis(o.source_span, linked, anchor(o.id), span=span)
            if not required or not required <= codes:
                yield defect("FORMULA_OR_UNIT_DRIFT", quote=o.source_span)

    for d in vote.dispositions:
        if d.disposition == "COVERED":
            codes = set()
            for item in check(d, codes):
                codes.add(item.code)
                if role:
                    item._binding = (role, vote_source_id, d.obligation_id, tuple(d.claim_ids))
                yield item
