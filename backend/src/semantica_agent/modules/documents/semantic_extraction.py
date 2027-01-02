import re
from bisect import bisect_right
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Self
from unicodedata import normalize

from pydantic import Field, PrivateAttr, model_validator
from sqlglot import exp

from semantica_agent.semantic_audit.contracts import AuditDefect, Key, Record, Text
from semantica_agent.semantic_audit.coverage import index_sources
from semantica_agent.semantic_audit.grounding import (
    _extract_calls,
    _parse_expression_tree,
    _sql_expression,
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
            evidence = _anchored(c, span)
            text = _fold(evidence)
            data = c.model_dump(exclude_none=True)
            invalid_binding = not legacy and not _valid_definition_rows(c, evidence, span)
            ungrounded = [
                k
                for k in MAPPING_FIELDS
                if k in data
                and (
                    project_type == "knowledge_only"
                    or invalid_binding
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


_DEFINITION_KEYS = {
    "term": re.compile(r"(?:指标|概念)?名称|name", re.I),
    "proposed_table_ref": re.compile(r"(?:来源|数据|物理)?表名?|table", re.I),
    "proposed_column": re.compile(r"(?:来源|指标|物理)?(?:字段|列)名?|column", re.I),
}


_UNSAFE_DEFINITION = re.compile(
    r"[+*/×÷=<>!≠≤≥^−-]|%(?=\s*\S)|加上|乘以|除以|除外|二选一|任选其一|"
    r"公式|表达式|条件|筛选|过滤|排除|或|大于|小于|不等于|等于|"
    r"(?<=[a-z0-9_`)值额数率量价费])\s*[加减乘除](?![工入载快强深少轻弱机客坐法了去])|"
    r"[加减乘除](?![工入载快强深少轻弱机客坐法了去])\s*(?=[a-z0-9_`(])|"
    r"(?<![a-z0-9_])(?:where|in|or|filter|condition|exclude|formula|expression|calculation|"
    r"algorithm)(?![a-z0-9_])",
    re.I,
)
_DEFINITION_CALL = re.compile(r"(?<![a-z0-9_])[a-z_][a-z0-9_]*\s*\(")
_UNARY_AGGREGATE = re.compile(r"(?:sum|avg|min|max|count)\s*\(\s*([^()\s]+)\s*\)")
_UNIT_KEY = re.compile(
    r"(?:(?:计价|货币|统计|业务)?(?:单位|币种)|货币|计价)(?:与[\u4e00-\u9fff]+)?|unit|currency"
)


def _unsafe_definition_cell(cell, *, tail=False):
    if not tail and _ISO_DATE.fullmatch(cell):
        try:
            date.fromisoformat(cell)
        except ValueError:
            return True
        return False
    return bool(
        _UNSAFE_DEFINITION.search(cell)
        or (not tail and re.search(r"计算|算法|减去", cell))
        or (tail and re.search(r"(?<!不)(?<!不再)(?<!不再次)减去", cell))
        or _COMPARISON.search(_predicate_syntax(cell))
        or ("(" in cell and _DEFINITION_CALL.search(cell))
    )


_RAW_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")
_SHORT_ACRONYM = re.compile(r"(?<![0-9_.`])[A-Z]{2,6}(?![A-Za-z0-9_.`])")


def _only_declared_identifiers(raw_text, table, column):
    allowed = {table, column, f"{table}.{column}"}

    def unquote_declared(match):
        return match[1] if _fold(match[1]) in allowed else match[0]

    # Only original ASCII capitals can form acronyms. Compatibility letters
    # still participate in the case-insensitive physical identifier check.
    text = re.sub(r"[^\x00-\x7f]+", lambda m: normalize("NFKC", m[0]).lower(), raw_text)
    text = _QUOTED_PATH.sub(unquote_declared, text)
    text = _QUOTED_IDENTIFIER.sub(unquote_declared, text)
    return "`" not in text and all(
        _fold(token[0]) in allowed or _SHORT_ACRONYM.match(text, token.start())
        for token in _RAW_IDENTIFIER.finditer(text)
    )


def _safe_definition_tail(line, table, column):
    # Strip one Markdown list marker, never an operator within the explanation.
    text = re.sub(r"^[-*+]\s+", "", line.strip())
    folded = _fold(text)
    return (
        "|" not in folded
        and "```" not in folded
        and "~~~" not in folded
        and not _unsafe_definition_cell(folded, tail=True)
        and _only_declared_identifiers(text, table, column)
    )


def _valid_definition_rows(candidate, evidence, span):
    """Both physical identifiers require citations within one declaration table."""
    if not (candidate.proposed_table_ref or candidate.proposed_column):
        return True
    records = getattr(span, "lines", None)
    lines = [r["text"] for r in records] if records is not None else span.text.splitlines()
    start = candidate.start_line - span.start_line
    end = candidate.end_line - span.start_line
    if not 0 <= start <= end < len(lines):
        return False
    # An empty endpoint has no text to authenticate it independently. Require
    # the citation to own the section containing that physical line.
    if records is not None and not lines[end] and (
        getattr(candidate, "section_id", None) != span.section_id
    ):
        return False
    if not any("|" in line for line in lines[start : end + 1]):
        return True

    def table_line(line):
        return (
            line.lstrip().startswith("|")
            or line.rstrip().endswith("|")
            or len(table_cells(line, strict=True)) >= 2
        )

    first = start
    last = start if table_line(lines[start]) else end
    while first and table_line(lines[first - 1]):
        first -= 1
    while last + 1 < len(lines) and table_line(lines[last + 1]):
        last += 1
    # The citation may omit metadata, but competing bindings anywhere in this
    # table invalidate it. Only the leading header pair is structural.
    roles = {}
    aggregate_rows = set()
    aggregate_funcs = set()
    units = set()
    table = _unquote_identifier(_fold(candidate.proposed_table_ref or ""))
    column = _unquote_identifier(_fold(candidate.proposed_column or ""))
    allowed_paths = {table, f"{table}.{column}"}
    has_header = first < last and _is_delimiter_cells(table_cells(lines[first + 1], strict=True))
    has_pair = False
    unsafe = False
    for index in range(first, last + 1):
        cells = table_cells(lines[index], strict=True)
        if len(cells) != 2:
            unsafe = True
            continue
        has_pair = True
        if has_header and index == first + 1:
            continue
        key, value = map(_cell_content, cells)
        key = _fold(key).strip(" *_`:")
        folded = _fold(value)
        aggregate = key in {"汇总方式", "聚合方式", "聚合"} and _UNARY_AGGREGATE.fullmatch(folded)
        if aggregate and column and _unquote_identifier(aggregate[1]) == column:
            aggregate_rows.add(index)
            aggregate_funcs.add(aggregate[0].split("(", 1)[0].strip().casefold())
            if len(aggregate_funcs) > 1:
                unsafe = True
            continue
        if _unsafe_definition_cell(key) or _unsafe_definition_cell(folded):
            unsafe = True
        if has_header and index == first:
            continue
        if _UNIT_KEY.fullmatch(key):
            units.update(re.findall(r"(?<![A-Za-z0-9_])[A-Z]{2,6}(?![A-Za-z0-9_])", value))
        for role, pattern in _DEFINITION_KEYS.items():
            if pattern.fullmatch(key):
                roles.setdefault(role, []).append((index, value))
                break
        else:
            if any(
                "." in token and token not in allowed_paths
                for cell in cells
                for token in _RAW_IDENTIFIER.findall(
                    re.sub(r"`([a-z_][a-z0-9_]*)`", r"\1", _fold(cell))
                )
            ):
                unsafe = True
    if not has_pair:
        # Unmatched backticks can hide a two-cell row from the strict parser.
        if start == end and "`" in evidence and not table_cells(evidence, strict=True):
            return len(table_cells(evidence.replace("`", ""), strict=True)) != 2
        return True
    if (
        evidence != "\n".join(lines[start : end + 1])
        or candidate.proposed_predicate
        or _line_in_fence(lines, start)
    ):
        return False
    if not roles:
        cells = table_cells(lines[start], strict=True)
        if start != end or len(cells) != 2 or not table or not column:
            return False
        paths = set(_IDENTIFIER.findall(_unquote_identifier(_fold(cells[1]))))
        return (
            _fold(_cell_content(cells[0])) == _fold(candidate.term or "")
            and all(
                not _unsafe_definition_cell(_fold(cell))
                and _only_declared_identifiers(cell, table, column)
                for cell in cells
            )
            and (f"{table}.{column}" in paths or (table != column and {table, column} <= paths))
        )
    if unsafe or any(len(roles.get(role, ())) != 1 for role in _DEFINITION_KEYS):
        return False
    name_index = roles["term"][0][0]
    if not start <= name_index <= end:
        # A table-to-column citation may inherit its unique name, but may
        # not extend into prose or rely on any undeclared identifier.
        if not (
            table
            and column
            and end <= last
            and roles["proposed_table_ref"][0][0] < roles["proposed_column"][0][0]
        ):
            return False
        for index in range(first, last + 1):
            if index in aggregate_rows or (has_header and index == first + 1):
                continue
            key, value = table_cells(lines[index], strict=True)
            if not key or not value or not _only_declared_identifiers(value, table, column):
                return False
            declaration = any(
                pattern.fullmatch(_fold(_cell_content(key)).strip(" *_`:"))
                for pattern in _DEFINITION_KEYS.values()
            )
            if has_header and index == first and declaration:
                return False
            if not (
                declaration
                or _UNIT_KEY.fullmatch(_fold(key))
                or _only_declared_identifiers(key, table, column)
            ):
                return False
    for role, ((index, value),) in roles.items():
        proposed = getattr(candidate, role)
        if not proposed or (role != "term" and not start <= index <= end):
            return False
        if role == "term":
            base, _, unit = value.rpartition(" ")
            if proposed != value and not (
                base == proposed
                and (unit == "%" or (re.fullmatch(r"[A-Z]{2,6}", unit) and unit in units))
            ):
                return False
        else:
            identifier = _unquote_identifier(_fold(value))
            if (
                not _IDENTIFIER.fullmatch(identifier)
                or identifier != _unquote_identifier(_fold(proposed))
            ):
                return False
    return all(_safe_definition_tail(line, table, column) for line in lines[last + 1 : end + 1])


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


def _restore_inline(value, originals):
    if originals:
        raw = value.strip()
        for fragment in (raw, raw.rstrip("。.")):
            key = _inline_text(fragment)
            if key in originals:
                return originals[key]
    return value


def claims_text(claims, *, source=None, visible=None, originals=None):
    return "\n".join(
        visible if (source is not None and t == source) else project_markdown(t)
        for m in claims
        for t in (
            _restore_inline(m.summary_claim, originals),
            *m.conditions,
            *m.exceptions,
            m.applicable_scope,
            m.effective_from,
            m.effective_to,
        )
        if t
    )


_NEGATION = re.compile(
    r"没有|别只|并非|莫要|不要|不是|不可|不得|不能|不应|勿|不(?!同(?!意))|未(?!知)|无|非|禁止|除外|排除|剔除|以外|!=|<>|≠|"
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


_QUOTE_PATTERN = (
    r"'(?:''|[^'\n])*'|\"(?:\"\"|[^\"\n])*\"|“[^”\n]*”|"
    r"‘[^’\n]*’|「[^」\n]*」|『[^』\n]*』"
)
_QUOTED_TEXT = re.compile(f"({_QUOTE_PATTERN})")


def _outside_quotes(text, transform):
    return "".join(
        part if i % 2 else transform(part) for i, part in enumerate(_QUOTED_TEXT.split(text))
    )


def _normalize_bounds(text):
    return _outside_quotes(text, _normalize_unquoted_bounds)


def _normalize_unquoted_bounds(text):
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
                op == "/"
                or a_l == left
                or a_r == right
                or all(t.isascii() for t in (left, right, a_l, a_r))
            ):
                return True
    return False


_LOCAL_OPERATOR = r"[<>=!≤≥≠≈+*%÷×-]"
_FORMULA_PREFIX = re.compile(
    rf"(?:{_LOCAL_OPERATOR}|(?:公式|比值|率|除以|乘以|加上|减去)(?:为|是)?\s*[:：]?)\s*\(?\s*$"
)
_FORMULA_SUFFIX = re.compile(rf"^\s*\)?\s*(?:{_LOCAL_OPERATOR}|(?:乘以|除以|加上|减去))")
_QUANTITY = re.compile(r"(?:数|量|率|比值)$|^\d+(?:\.\d+)?(?:%|[\u4e00-\u9fff]+)?$")
_CJK_ARITH_OPS = tuple(
    (op, rf"(?:(?<=[\w)])|(?<=\w\s)){word}(?=[\w(]|\s+[\w(])")
    for op, word in (
        ("*", "乘(?!坐|法)"),
        ("/", "(?<![排剔移删])除(?!外|非|法)"),
        # Single symbols, parallel two-character labels, quantities and
        # explicit operand boundaries distinguish addition from running prose.
        (
            "+",
            r"(?<![施增添参附])(?:"
            r"(?<=[\dA-Za-z_)数量率])加|加(?=[\dA-Za-z_(])|(?<=\s)加(?=\s)|"
            r"(?<=\b\w)加(?=\s*\w\b)|(?<=\b\w\s)加(?=\w\b)|"
            r"(?<=\b\w{2})加(?=\s*\w{2}\b)|(?<=\b\w{2}\s)加(?=\w{2}\b)|"
            r"加(?=\s*\w+\s*等于)|"
            r"(?<=[乘除减加]\w)加(?=\w)|加(?=\w[乘除减加]))(?!法)",
        ),
        ("-", "减(?!少|法)"),
    )
)


_PROSE_SLASH_CHAIN = re.compile(rf"\b({_OPERAND})(?:[ \t]*/[ \t]*({_OPERAND})\b)+")
_SLASH_CHOICE_SUFFIX = re.compile(
    r"^\s*(?:共|共计|合计)?\s*(?:[一二两三四五六七八九十]+|\d+)(?:种|类|项|个|选一)"
)


def _prerequisite_rendering(raw, summary):
    """Only an ordered list of explicitly named conditions can lose its plus signs."""
    cells = table_cells(raw, strict=True)
    if not cells or not all(cells):
        return False
    if len(cells) > 1 and re.search(r"总分|合计|总计|求和|计算|公式", cells[0]):
        return False
    changed = False
    for i, cell in enumerate(cells):
        if "+" not in cell:
            continue
        parts = re.split(r"\s*\+\s*", cell)
        if not all(
            re.fullmatch(r"条件[甲乙丙丁一二三四0-9A-Z]?|[\u3400-\u9fff]{1,6}条件", part)
            and not re.search(r"条件.*(?:得分|分数|分|金额|额|值|数|量|率|比|合计|总分)", part)
            for part in parts
        ):
            return False
        cells[i] = "和".join(parts)
        changed = True
    if not changed:
        return False
    if table_cells(summary, strict=True) == cells:
        return True
    return bool(re.fullmatch(r"\s*[:：,，;；]\s*".join(map(re.escape, cells)) + r"[。.]?", summary))


def _slash_prose(raw, candidate):
    """Require an exact ordered restatement before treating a slash as punctuation."""
    synonym = re.fullmatch(r"([A-Za-z_]\w*\s*=\s*\d+(?:\.\d+)?)\s*/\s*([A-Za-z_]\w*)", raw)
    if synonym:
        return bool(re.fullmatch(rf"{re.escape(synonym[1])},\s*即\s*{synonym[2]}", candidate))
    quantity = r"[\u3400-\u9fff]+[数量]"
    identifier = r"`[A-Za-z_]\w*`"
    if not (
        re.fullmatch(rf"{quantity}(?:\s*/\s*{quantity})+", raw)
        and not re.search(r"公式|比值|比率|率为|除以", raw)
        or re.fullmatch(rf"{identifier}(?:\s*/\s*{identifier})+\s*[:：]\s*[\u3400-\u9fff]+", raw)
    ):
        return False
    labels = _normalize_bounds(project_markdown(raw)).split("/")
    return bool(
        re.fullmatch(
            r"\s*(?:、|,|和|与|及)\s*".join(re.escape(s.strip()) for s in labels), candidate
        )
    )


_INLINE_TOKEN = re.compile(
    _QUOTE_PATTERN + r"|(?<![\\`])(`+)([^`\n]+)\1(?!`)"
)


def _inline_text(text, *, approximation=False):
    """Remove only complete code delimiters, never ticks inside quoted payloads."""
    if "`" not in text:
        return text

    def unwrap(match):
        body = match[2]
        if not body:
            return match[0]
        if approximation and "≈" not in body:
            # A span covering just one side of an approximation is ambiguous.
            before, after = text[: match.start()], text[match.end() :]
            if re.search(r"≈[^,，;；。\n]*$", before) or re.match(r"[^,，;；。\n]*≈", after):
                return match[0]
        elif approximation:
            if body.count("≈") != 1:
                return match[0]
            for side in body.split("≈"):
                operand = re.sub(r"^[+-]\s*", "", side.strip())
                if parse_plain_formula_ast(operand) is None:
                    return match[0]
        # Delimiter removal must not fuse identifiers or operators.
        left = text[match.start() - 1 : match.start()]
        right = text[match.end() : match.end() + 1]
        if any(
            re.fullmatch(r"[A-Za-z_0-9]{2}|[<>=!+*/%&|^~?:.@#$\\≤≥≠≈÷×-]{2}", pair)
            for pair in (left + body[0], body[-1] + right)
        ):
            return match[0]
        return body

    return _INLINE_TOKEN.sub(unwrap, text)


def _approximations(text):
    if "≈" not in text:
        return []
    text = text.translate(str.maketrans("÷×", "/*"))
    text = _inline_text(text, approximation=True)
    # Keep each example's operands, signs and operators in their original order.
    return [
        re.findall(r"\w+|\S", part)
        for part in re.split(r"[;。\n]", text)
        if "≈" in part or re.search(r"\d", part)
    ]


def _arithmetic_text(text):
    text = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", text)
    text = re.sub(r"`([a-zA-Z_]\w*)`", r"\1", text)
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
    found = {"≈"} if "≈" in formula_text else set()
    # An explicit formula introduction supplies the left boundary even when
    # the operand is joined to the surrounding prose.
    if re.search(r"公式(?:为|是)?\s*[:：]?\s*\w+\s*加(?!法)\s*[\w(]", formula_text):
        found.add("+")
    if tree is not None:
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
    return found | {
        op
        for op, pattern in (
            *_CJK_ARITH_OPS,
            ("*", r"\*"),
            ("/", r"/"),
            ("+", r"\+"),
            ("-", r"[\w)]\s*-\s*[\w(]"),
        )
        if re.search(pattern, formula_text)
    }


def _terms(text):
    text = _NEGATION.sub(" ", text.casefold())
    tokens = set(re.findall(r"\b[a-z][a-z0-9_]{2,}\b", text))
    tokens.update(re.findall(r"(?=([\u4e00-\u9fff]{2}))", text))
    return tokens - {"the", "and", "for", "are", "from", "all", "any", "with", "include", "except"}


_CLAUSE_SCOPE = re.compile(
    r"(?:仅|只|限|若|如果|当|在|未|不).+?时$|(?:仅|只|限)(?!.*(?:不得|不能|禁止)).+"
)
_ASSERTION_TOKEN = re.compile(
    _INLINE_TOKEN.pattern + r"|[()]|[，,；;。\n|：:]|但是?|并且|而且|且|而|并(?=可|应|不得|不能)"
)


def _negative_continuation(part):
    return _NEGATION.match(part.removeprefix("也").removeprefix("并"))


def _outside_inline(text, transform):
    tokens = []

    def stash(match):
        tokens.append(match[0])
        return f"\x00{len(tokens) - 1}\x00"

    masked = _INLINE_TOKEN.sub(stash, text)
    transformed = transform(masked)
    return re.sub(r"\x00(\d+)\x00", lambda match: tokens[int(match[1])], transformed)


def _assertion_parts(text, *, sentences=False):
    if not sentences and "或" in text:
        text = _outside_inline(
            text,
            lambda s: re.sub(r"((?:不得|不能)(纳入|计入)[^，,；;。|或]+)或", r"\1且不得\2", s),
        )
    start = depth = 0
    for match in _ASSERTION_TOKEN.finditer(text):
        token = match[0]
        if token == "(":
            depth += 1
        elif token == ")":
            depth = max(0, depth - 1)
        elif not depth and token[0] not in "'\"`“‘「『":
            if sentences and (
                token != "。" or _negative_continuation(text[match.end() :].lstrip())
            ):
                continue
            if token == "|" and not _is_pipe_table_line(text):
                continue
            if token == "而" and text.startswith(("非", "不是"), match.end()):
                continue
            if part := text[start : match.start()].strip():
                yield part
            start = match.end()
    if part := text[start:].strip().rstrip("。."):
        yield part


def _inline_originals(source):
    """Restore code boundaries only on exact raw matches, before text folding."""
    if "`" not in source:
        return {}
    originals = {}
    for fragment in (
        source,
        *source.splitlines(),
        *_assertion_parts(source, sentences=True),
        *_assertion_parts(source),
    ):
        # Strip sentence punctuation before opening code spans, never from their payload.
        fragment = fragment.strip().rstrip("。.")
        plain = _inline_text(fragment)
        if plain != fragment:
            originals.setdefault(plain, fragment)
    return originals


_ALIAS_OWNER = r"((?<![\u4e00-\u9fff])[\u4e00-\u9fff]+|(?<![A-Za-z_0-9])[A-Za-z_][A-Za-z_0-9]*)"
_ALIAS_NAME = r"([A-Za-z_][A-Za-z_0-9]*)"
_PAREN_ALIAS = re.compile(rf"{_ALIAS_OWNER}[(（]{_ALIAS_NAME}[)）]")
_FLAT_ALIAS = re.compile(rf"{_ALIAS_OWNER}[ \t]+{_ALIAS_NAME}")
_PROSE_ALIAS = re.compile(rf"(?<=[\u4e00-\u9fff])[(（]{_ALIAS_NAME}[)）](?![A-Za-z0-9_])")


def _alias_drift(source, rendered):
    """An ASCII call is never a noun phrase, even with the same argument."""
    source, rendered = (text.strip().rstrip("。.") for text in (source, rendered))
    if source == rendered or not any(c in source or c in rendered for c in "(（"):
        return False

    def ascii_calls(text):
        return [(m[1].casefold(), m[2]) for m in _PAREN_ALIAS.finditer(text) if m[1].isascii()]

    if ascii_calls(source) != ascii_calls(rendered):
        return True

    def ordered_pairs(text):
        matches = [
            *(m for m in _PAREN_ALIAS.finditer(text) if not m[1].isascii()),
            *(
                m
                for m in _FLAT_ALIAS.finditer(text)
                if not m[1].isascii()
                and text[m.end():m.end() + 1] not in {"(", "（"}
                and not text[m.end():].lstrip().startswith("类型")
            ),
        ]
        matches.sort(key=lambda m: m.start())
        return [(m[1], m[2]) for m in matches]

    source_paren = [(m[1], m[2]) for m in _PAREN_ALIAS.finditer(source) if not m[1].isascii()]
    rendered_paren = [(m[1], m[2]) for m in _PAREN_ALIAS.finditer(rendered) if not m[1].isascii()]
    if source_paren == rendered_paren:
        return False
    # Only flag alias drift when a parenthetical alias actually converts to/from a flat form.
    if [a for _, a in source_paren] == [a for _, a in rendered_paren]:
        return False
    if any(
        re.search(rf"(?<![A-Za-z0-9_]){re.escape(alias)}\s*类型", rendered if src_has else source)
        for (_, alias), src_has in (
            *((p, True) for p in source_paren if p not in rendered_paren),
            *((p, False) for p in rendered_paren if p not in source_paren),
        )
    ):
        return False
    return ordered_pairs(source) != ordered_pairs(rendered)


def _prose_restatement(source, rendered):
    """Compare the complete assertion, including its governor and clause separators."""
    source, rendered = (text.rstrip("。.") for text in (source, rendered))
    if _alias_drift(source, rendered):
        return False

    def canonical(text):
        if _ASSERTION_CALL.search(text):
            return text
        text = _PROSE_ALIAS.sub(r" \1", text)
        return text.replace("不要", "不得")

    return source != rendered and _outside_inline(source, canonical) == _outside_inline(
        rendered, canonical
    )


def _assertion_form(part):
    def normalize_clause(text):
        text = re.sub(r"并不是|并非", "不是", text)
        text = re.sub(r"不能|不可(?!能)", "不得", text)
        text = re.sub(r"请勿", "不要", text)
        return (
            text.replace("不得再次", "不得再")
            .replace("不得把", "不得将")
            .replace("可能非空", "可能不为空")
            .replace("并不代表", "不代表")
            .replace("不把", "不将")
            .replace("而非", "而不是")
            .replace("不要使用", "不要用")
            .replace("计入", "纳入")
        )

    # Locate the verb outside the argument, even if the argument quotes a verb.
    if part.startswith("禁止将"):
        for match in re.finditer(_INLINE_TOKEN.pattern + r"|纳入|计入", part):
            if match[0] in ("纳入", "计入") and match.start() > 3:
                part = part[3 : match.start()] + "不得纳入" + part[match.end() :]
                break
    return _outside_inline(part, normalize_clause).removeprefix("也")


def _sentence_form(text):
    return tuple(_assertion_form(part) for part in _assertion_parts(text))


def _same_assertion_context(clauses, sentence, conditions, raw_line):
    """A synonym may change the wording, but must preserve its owning clauses."""
    expected = tuple(_assertion_form(part) for part in clauses)
    rendered = _sentence_form(sentence)
    # Only an explicitly marked leading label may be detached from its assertion.
    label = re.match(r"\s*(?:[-+*]\s+)?\*\*([^*\n]+)\*\*\s*[：:]", raw_line)
    label_prefix = (
        label
        and _assertion_view(label[1]).strip() == clauses[0]
        and not re.search(
            r"若|如果|当|仅|只|限|除|除非|否则|不|非|未|无|禁止|条件|成立|满足|时$", clauses[0]
        )
    )
    return rendered == expected or (
        (clauses[0] in conditions or label_prefix) and rendered == expected[1:]
    )


_COMPARATIVE = re.compile(r"([^与和跟]+)[与和跟]([^与和跟]+?)(?:完全)?(不同|相同)")


def _competes(target, part, preceding):
    target, part = _inline_text(target), _inline_text(part)
    marker = _NEGATION.search(target)
    if not marker:
        negative = _COMPARATIVE.fullmatch(target)
        positive = _COMPARATIVE.fullmatch(part)
        return bool(
            negative
            and positive
            and negative[3] == "不同"
            and positive[3] == "相同"
            and {negative[1], negative[2]} == {positive[1], positive[2]}
        )
    subject = target[: marker.start()].strip()
    tail = target[marker.end() :].strip()
    # In a contrast the positive clause supplies the omitted subject and verb.
    if subject.endswith("而") and marker[0] == "不是" and tail and part.endswith(tail):
        shared = part[: -len(tail)]
        if shared and subject[:-1].startswith(shared):
            return True
    if marker[0] == "没有" and not tail.startswith("有"):
        alternatives = (tail, "有" + tail)
    elif tail.startswith("将"):
        alternatives = (tail, "把" + tail[1:])
    elif tail.startswith("再"):
        alternatives = (tail, "再次" + tail[1:])
    elif marker[0] == "不要" and tail.startswith("用"):
        alternatives = (tail, "使" + tail)
    else:
        alternatives = (tail,)
    for relation in alternatives:
        if not relation:
            continue
        # A coordinated operand can be first or share the verb of an earlier operand.
        if not part.endswith(relation):
            operands = re.split(r"和|或|与|及|、", part)
            if len(operands) < 2:
                continue
            head, *others = operands
            if not head.endswith(relation):
                shared = next(
                    (
                        relation[: -len(value)]
                        for value in others
                        if value and relation.endswith(value)
                    ),
                    None,
                )
                if not shared or shared not in head:
                    continue
                head = head[: head.index(shared)] + relation
            prefix = head[: -len(relation)].strip()
        else:
            prefix = part[: -len(relation)].strip()
        if not prefix or prefix in {"可", "可以", "允许", "应", "必须"}:
            return True
        if not subject and preceding and not _NEGATION.search(prefix):
            explicit = re.sub(r"(?:可以?|允许|应|必须)$", "", prefix)
            if explicit and preceding.startswith(explicit):
                return True
        if subject and (
            prefix.startswith(subject)
            or re.fullmatch(rf"(?:可以?|允许|应|必须)?[将把]?{re.escape(subject)}", prefix)
        ):
            return True
    return False


def _section_titles(span, fenced_lines):
    """Index open headings at each physical line, including the heading itself."""
    lines = span.text.splitlines()
    first = span.start_line
    fenced = set(_fenced_lines(enumerate(lines, first)))
    fenced.update(fenced_lines or ())
    stack = []
    result = {}
    titles = ()
    for i, line in enumerate(lines):
        number = first + i
        if number in fenced:
            continue
        level = None
        if match := re.match(r"^ {0,3}(#{1,6})(?:[ \t]+|$)", line):
            level = len(match[1])
        elif (
            i + 1 < len(lines)
            and number + 1 not in fenced
            and line.strip()
            and not line.startswith(("    ", "\t"))
            and not _is_pipe_table_line(line)
            and not re.fullmatch(r" {0,3}(?:-+|=+)\s*", line)
            and (underline := re.fullmatch(r" {0,3}(=+|-+)[ \t]*", lines[i + 1]))
        ):
            level = 1 if underline[1].startswith("=") else 2
        if level:
            while stack and stack[-1][0] >= level:
                stack.pop()
            stack.append((level, project_markdown(line).strip()))
            titles = tuple(title for _, title in stack if title)
        result[number] = titles
    return result


def _qualification_context(line, number, anchor, span, fenced_lines, sections):
    """Only a governing heading and a verified table header extend a physical line."""
    context = [line]
    if (
        not span
        or not hasattr(anchor, "start_line")
        or (span.section_id != anchor.section_id or span.source_id != anchor.source_id)
    ):
        return context, ()
    lines = span.text.splitlines()
    pos = number - span.start_line
    if not 0 <= pos < len(lines) or number in (fenced_lines or ()):
        return context, ()
    titles = sections.get(number, ())
    if titles:
        context.extend(titles)
    if _is_pipe_table_line(lines[pos]):
        header = _table_header(lines, pos, len(table_cells(lines[pos], strict=True)))
        if header:
            context.extend(header)
    return context, titles


def _table_conditional(cells, field):
    if len(cells) != 2 or not all(cells):
        return False
    antecedent, separator, consequence = field.partition("时,")
    if not separator or antecedent != cells[0] or _NEGATION.search(consequence):
        return False
    value = re.escape(cells[1])
    return bool(
        re.fullmatch(rf'[^,;|]*?(?:为|是|=)\s*(?:“{value}”|"{value}"|{value})', consequence)
    )


_ASSERTION_CALL = re.compile(r"((?<![a-zA-Z_0-9])[a-zA-Z_][a-zA-Z_0-9]*\s*\([^\n)]*\))")
_PROSE_EMPHASIS = re.compile(
    r"(?<![\\*a-zA-Z0-9_ \t+-])[ \t]*(?:(\*\*)|(?<!\w)\*)"
    r"([\u4e00-\u9fffA-Za-z0-9_]+)(?(1)\*\*|\*(?!\w))[ \t]*(?![*a-zA-Z0-9_ \t])"
)
_CJK_SPACE = re.compile(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])")


def _assertion_view(text):
    # Protect literal widths and whitespace before projection and NFKC folding.
    def visible(prose):
        if "*" in prose:
            prose = "".join(
                part if i % 2 else _PROSE_EMPHASIS.sub(r"\2", part)
                for i, part in enumerate(_ASSERTION_CALL.split(prose))
            )
        return _CJK_SPACE.sub("", _normalize_bounds(project_markdown(prose)))

    return _outside_inline(text, visible)


_EXCLUSION_KEYS = {"不包含", "不包括", "不含", "排除", "剔除"}


def _negative_row_forms(cells):
    """None leaves ordinary rows to the clause checks. Otherwise require a full row."""
    if len(cells) != 2 or not all(cells):
        return None
    key, value = cells
    if key in _EXCLUSION_KEYS:
        return {key + sep + value for sep in ("", ":", ": ")}
    value = value.rstrip("。.").rstrip()
    plain = value
    if value.count("`") == 2 and _QUOTED_IDENTIFIER.search(value):
        plain = _inline_text(value)

    # Recognize the protected shape independently of the exact renderings.
    # A spacing variant must never fall through to isolated clause matching.
    shape = re.sub(r"\s+", "", value)
    if not (
        re.search(r",表示.+,(?:不是|并非)", shape)
        or re.search(r";(?:不在本场景声明|不据此声明)", shape)
    ):
        return None
    forms = {key + sep + v for sep in (":", ": ") for v in (value, plain)}
    # Only explicit nominal labels with an optional enumeration may detach.
    if not re.fullmatch(r"(?:字段|属性|名称|项)[甲乙丙丁戊己庚辛壬癸一二三四五六七八九十]?", key):
        return forms
    parts = list(_assertion_parts(plain))
    description = (
        len(parts) == 3
        and plain == ",".join(parts)
        and _IDENTIFIER.fullmatch(_fold(parts[0]))
        and parts[1].startswith("表示")
        and parts[2].startswith(("不是", "并非"))
    )
    declaration = (
        len(parts) == 2
        and plain == ";".join(parts)
        and parts[1].startswith("不在本场景声明")
        and re.fullmatch(r"以\s*([a-zA-Z_][a-zA-Z_0-9]*)\s*为([\u4e00-\u9fff]+)", parts[0])
    )
    if description:
        forms.update(f"{parts[0]} {parts[1]},{verb}{parts[2][2:]}" for verb in ("不是", "并非"))
    elif declaration and key.startswith(declaration[2]):
        conclusion = parts[1].removeprefix("不在本场景")
        forms.add(f"{declaration[2]}为 {declaration[1]},不据此{conclusion}")
    return forms


def _assertion_polarity(assertion, src, linked, anchor, span, proved_rows, fenced_lines, sections):
    raw = getattr(anchor, "text", assertion)
    originals = _inline_originals(raw)
    raw_lines = raw.splitlines()
    emphasized = _PROSE_EMPHASIS.search(raw)
    lines = assertion.splitlines()
    first = getattr(anchor, "start_line", 1)
    units = [
        (i, sentence, list(_assertion_parts(sentence)))
        for i, line in enumerate(lines)
        for sentence in (
            [line] if _is_pipe_table_line(line) else _assertion_parts(line, sentences=True)
        )
    ]
    all_sentences = {sentence for _, sentence, _ in units}
    allowed_sentences = None
    negatives = [
        (i, sentence, pos, part)
        for i, sentence, clauses in units
        for pos, part in enumerate(clauses)
        if _NEGATION.search(part)
        or part.startswith("仅支持")
        or (part.endswith("不同") and _COMPARATIVE.fullmatch(part))
    ]
    if not negatives:
        return None  # Implicit exception or an excluded value without a written marker.
    targets = [
        (i, sentence, pos, part)
        for i, sentence, pos, part in negatives
        if src in part
        or part in src
        or (src in sentence and (_negative_continuation(part) or _CLAUSE_SCOPE.fullmatch(part)))
    ]
    # A label alone cannot prove the negative in another constituent. Require
    # the complete owning sentence or physical row in the same summary.
    require_complete = not targets
    if require_complete:
        owners = [(i, sentence) for i, sentence, _ in units if src in sentence]
        if len(owners) != 1:
            return False
        targets = [entry for entry in negatives if entry[:2] == owners[0]]
        if not targets:
            return False
    ordered_negatives = [_assertion_form(part) for _, _, _, part in negatives]
    source_negatives = set(ordered_negatives)
    if len(source_negatives) > 1:
        for claim in linked:
            remaining = iter(ordered_negatives)
            summary = _restore_inline(claim.summary_claim, originals)
            for part in _assertion_parts(_assertion_view(summary)):
                actual = _assertion_form(part)
                if actual in source_negatives and actual not in remaining:
                    return False
    for index, line, pos, raw_target in targets:
        context, titles = _qualification_context(
            line, first + index, anchor, span, fenced_lines, sections
        )
        clauses = list(_assertion_parts(line))
        preceding = clauses[pos - 1] if pos else ""
        governing = preceding if _CLAUSE_SCOPE.fullmatch(preceding) else None
        main = (
            clauses[pos + 1]
            if _CLAUSE_SCOPE.fullmatch(raw_target) and pos + 1 < len(clauses)
            else None
        )
        cells = table_cells(line, strict=True) if _is_pipe_table_line(line) else []
        # A complete rendering proves every predicate and note on this physical
        # row, including typed annotations whose punctuation differs from source.
        if (
            first + index in proved_rows
            and len(cells) == 2
            and raw_target == cells[1]
            and _COMPARISON.search(_predicate_syntax(cells[0]))
        ):
            continue
        row_forms = _negative_row_forms(cells)
        proved = False
        for claim in linked:
            owns = (
                not hasattr(anchor, "start_line")
                or claim.start_line <= first + index <= claim.end_line
            )
            summary = _restore_inline(claim.summary_claim, originals)
            substantive = [
                _assertion_view(v).strip().rstrip("。.")
                for v in (summary, *claim.conditions, *claim.exceptions)
                if v
            ]
            if owns and not cells and _prose_restatement(line, substantive[0]):
                substantive[0] = line
            scope = claim.applicable_scope
            if scope:
                title = _assertion_view(scope).strip()
                if title in titles:
                    scope = None
                elif owns and not (
                    title
                    and (
                        title in clauses
                        or title in context[1:]
                        or raw_target.startswith(title)
                        or (
                            re.fullmatch(r"在.+时", title)
                            and _NEGATION.match(raw_target.partition(title)[2])
                        )
                    )
                ):
                    return False
            fields = substantive + [
                _assertion_view(v).strip().rstrip("。.")
                for v in (scope, claim.effective_from, claim.effective_to)
                if v
            ]
            if owns and row_forms is not None:
                rendered = substantive[0]
                subject = getattr(claim, "normalized_term", "")
                if (
                    cells[0] in _EXCLUSION_KEYS and subject and rendered not in row_forms
                    and rendered.startswith(subject)
                ):
                    rendered = rendered[len(subject):]
                if len(fields) == 1 and rendered in row_forms:
                    proved = True
                    continue
                if substantive[0] != line or any(value not in context[1:] for value in fields[1:]):
                    return False
            target = raw_target
            if require_complete:
                owns = owns and line in _assertion_parts(substantive[0], sentences=True)
            if owns:
                for value in fields[1:]:
                    if not any(value in fragment for fragment in context):
                        return False
                    if (
                        value in target
                        and not _NEGATION.search(value)
                        and (_CLAUSE_SCOPE.fullmatch(value) or value == claim.applicable_scope)
                    ):
                        target = target.replace(value, "", 1)
            target = _assertion_form(target)
            structured = (
                main
                and owns
                and clauses == [raw_target, main]
                and assertion.count(raw_target) == 1
                and substantive == [main, raw_target]
                and len(claim.conditions) == 1
                and not claim.exceptions
                and len(fields) == 2
            )
            if main:
                # Each linked summary must carry its own complete conditional association.
                summary = substantive[0]
                if owns:
                    if not structured:
                        summary_sentences = list(_assertion_parts(summary, sentences=True))
                        if (
                            line not in summary_sentences
                            or raw_target not in _assertion_parts(summary)
                            or any(part not in all_sentences for part in summary_sentences)
                        ):
                            return False
                else:
                    # A sibling claim on another line linked to this conditional obligation
                    # cannot drop its own line's condition to state a bare consequence.
                    claim_sentences = list(_assertion_parts(summary, sentences=True))
                    if not any(part in all_sentences for part in claim_sentences) and not (
                        claim.conditions
                        and any(
                            line_parts == [cond, summary]
                            for other in all_sentences
                            for line_parts in [list(_assertion_parts(other))]
                            for cond in claim.conditions
                        )
                    ):
                        return False
            conditions = substantive[1 : 1 + len(claim.conditions)]
            for field_index, field in enumerate(substantive):
                sentences = list(_assertion_parts(field, sentences=True))
                candidates = [
                    (sentence, part)
                    for sentence in sentences
                    for part in _assertion_parts(sentence)
                ]
                parts = [part for _, part in candidates]
                for offset, (sentence, part) in enumerate(candidates):
                    actual = _assertion_form(part)
                    if (
                        owns
                        and _CLAUSE_SCOPE.fullmatch(part)
                        and not any(part in c for c in context)
                        and not (
                            field == substantive[0]
                            and any(
                                sentence == other
                                and (i == index or claim.start_line <= first + i <= claim.end_line)
                                for i, other, _ in units
                            )
                        )
                    ):
                        return False
                    table_cond = (
                        actual == target + "时"
                        and _table_conditional(cells, field)
                        and cells[0].endswith(raw_target)
                    )
                    if table_cond:
                        actual = target
                    if main and not _NEGATION.search(main) and _competes(actual, main, ""):
                        return False
                    if actual in {target, _assertion_form(raw_target)}:
                        if owns and len(sentences) > 1:
                            if allowed_sentences is None:
                                allowed_sentences = {_sentence_form(s) for s in all_sentences}
                            if any(
                                other != sentence and _sentence_form(other) not in allowed_sentences
                                for other in sentences
                            ):
                                return False
                        if (
                            owns
                            and not table_cond
                            and (
                                part != raw_target
                                or (
                                    sentence != line
                                    and not structured
                                    and (
                                        emphasized
                                        or _PROSE_EMPHASIS.search(summary)
                                        or ":" in line
                                        or (sentence != part and sentence not in cells)
                                    )
                                )
                            )
                            and actual == _assertion_form(raw_target)
                            and not _same_assertion_context(
                                clauses,
                                sentence,
                                conditions if field_index == 0 else (),
                                raw_lines[index] if index < len(raw_lines) else "",
                            )
                        ):
                            return False
                        bound = offset > 0 and candidates[offset - 1] == (sentence, governing)
                        other_line_bound = not owns and (
                            (offset > 0 and sentence in all_sentences)
                            or (
                                field_index == 0
                                and any(
                                    list(_assertion_parts(other)) == [cond, part]
                                    for other in all_sentences
                                    for cond in conditions
                                )
                            )
                        )
                        if (
                            governing
                            and not bound
                            and not other_line_bound
                            and not (field_index == 0 and governing in conditions)
                        ):
                            return False
                        if main and not structured and parts[offset + 1 : offset + 2] != [main]:
                            return False
                        if (
                            preceding
                            and src in preceding
                            and _negative_continuation(raw_target)
                            and not _CLAUSE_SCOPE.fullmatch(preceding)
                            and (
                                not offset
                                or _assertion_form(parts[offset - 1]) != _assertion_form(preceding)
                            )
                        ):
                            return False
                        if (
                            _negative_continuation(raw_target)
                            and preceding
                            and not _CLAUSE_SCOPE.fullmatch(preceding)
                            and offset > 0
                        ):
                            prior = parts[offset - 1]
                            # Reject subject substitution on the clause supplying an elided subject.
                            if _assertion_form(prior) != _assertion_form(
                                preceding
                            ) and not _CLAUSE_SCOPE.fullmatch(prior):
                                shared = 0
                                while (
                                    shared < min(len(prior), len(preceding))
                                    and prior[-1 - shared] == preceding[-1 - shared]
                                ):
                                    shared += 1
                                if shared >= 3:
                                    return False
                        if len(cells) == 2 and all(cells) and _is_pipe_table_line(field):
                            field_cells = table_cells(field, strict=True)
                            if len(field_cells) == 2 and field_cells[1] != cells[1]:
                                return False
                        if owns:
                            proved = True
                    elif _NEGATION.search(actual):
                        if actual not in source_negatives and not _table_conditional(cells, field):
                            return False
                    elif part not in clauses and _competes(target, actual, preceding):
                        return False
        if not proved:
            return False
    return True


def _searched_case_polarity(source, anchor, span, linked):
    """Only an intact searched CASE supplies implicit polarity without a marker."""
    sql = source.strip()
    if not re.match(r"(?:SUM\s*\(\s*)?CASE\s+WHEN\b", sql, re.I):
        return None
    if (
        span is None
        or len(linked) != 1
        or getattr(anchor, "text", None) != source
        or re.search(r"--|/\*|#|;", sql)
    ):
        return False
    claim = linked[0]
    if not (
        anchor.source_id == span.source_id
        and anchor.section_id == span.section_id == claim.section_id
        and claim.start_line == anchor.start_line
        and claim.end_line == anchor.end_line
        and claim.start_offset == anchor.start_offset
        and claim.end_offset == anchor.end_offset
        and _contains(span, claim)
        and _anchored(claim, span) == anchor.text
        and claim.summary_claim.strip() == sql
        and not (
            claim.conditions or claim.exceptions or claim.applicable_scope
            or claim.effective_from or claim.effective_to
        )
    ):
        return False
    tree = _parse_expression_tree(sql, allow_placeholder=False)
    case = tree.this if isinstance(tree, exp.Sum) else tree
    return (
        isinstance(case, exp.Case)
        and case.this is None
        and len(list(case.find_all(exp.Case))) == 1
        and len(case.args.get("ifs", ())) == 1
        and isinstance(case.args.get("default"), (exp.Literal, exp.Boolean, exp.Null))
    )


def _negation_preserved(
    src,
    linked,
    *,
    assertion=None,
    anchor=None,
    span=None,
    proved_rows=(),
    fenced_lines=None,
    sections=None,
    case_source=None,
):
    if assertion:
        result = _assertion_polarity(
            assertion, src, linked, anchor, span, proved_rows, fenced_lines, sections or {}
        )
        if result is not None:
            return result
    if case_source and not _NEGATION.search(case_source):
        polarity = _searched_case_polarity(case_source, anchor, span, linked)
        if polarity is not None:
            return polarity
    terms = _terms(src)

    def related(value):
        return bool(terms & _terms(value))

    def polarity_text(value):
        text = project_markdown(value)
        return _SQL_STRING.sub(" ", text) if proved_rows else text

    direct = [
        polarity_text(t)
        for m in linked
        for t in (m.summary_claim, *m.conditions, m.applicable_scope)
    ]
    exceptions = [polarity_text(t) for m in linked for t in m.exceptions]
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


def _complete_comparison_node(expr):
    stack = [expr]
    while stack:
        node = stack.pop()
        if node is None:
            return False
        node = node.unnest()
        if isinstance(node, exp.Not):
            stack.append(node.this)
        elif isinstance(node, exp.Connector):
            stack.extend((node.expression, node.this))
        elif not isinstance(node, exp.Predicate):
            return False
    # sqlglot can nest a predicate inside a function, tuple or arithmetic operand.
    for node in expr.walk():
        if (
            isinstance(node, exp.Star)
            and not (isinstance(node.parent, exp.Count) and node.parent.this is node)
        ) or (isinstance(node, exp.Tuple) and not node.expressions):
            return False
        if isinstance(node, exp.Predicate) and not _complete_predicate_leaf(node):
            return False
    return True


def _complete_predicate_leaf(expr):
    if expr.this is None:
        return False
    if isinstance(expr, exp.In):
        return bool(expr.expressions) and None not in expr.expressions
    if isinstance(expr, exp.Between):
        return expr.args.get("low") is not None and expr.args.get("high") is not None
    return expr.expression is not None


def _complete_comparison(predicate_cell):
    predicate = _cell_content(predicate_cell)
    # Missing arguments disappear from the parsed expression list.
    if re.search(r"\(\s*,|,\s*[,)]", _predicate_syntax(predicate)):
        return False
    tree = _sql_expression(predicate)
    return tree is not None and _complete_comparison_node(tree)


def _predicate_references(text):
    outside = _QUOTED_LITERAL.sub(" ", _fold(text)).replace("`", "")
    names = {name for name in _COMPARISON.findall(outside) if name}
    names.update(re.findall(r"([\w.]+)\s*\(", outside))
    names.update(re.findall(r"[=<>!≠≤≥]\s*([\w.]+)", outside))
    return names


# Keep comment delimiters atomic outside quotes so whitespace cannot turn
# two operators into a comment during predicate comparison.
_PREDICATE_TOKEN = re.compile(
    r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"|`(?:``|[^`])*`|--|/\*|\*/|[\w.]+|<=|>=|!=|<>|\S"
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


def _numeric_annotation(cell, *, exact_operator=False):
    match = _NUMERIC_NOTE.fullmatch(cell)
    if not match:
        return None
    label, opening, operator, qualification, closing = match.groups()
    folded_label = _fold(label)
    if (
        folded_label.isascii()
        or _IDENTIFIER.fullmatch(folded_label)
        or opening + closing
        not in {
            "()",
            "（）",
        }
    ):
        return None
    # Only punctuation and the spelling of the comparison may vary. Never fold
    # digits, units, label or qualifier through Unicode compatibility mappings.
    if not exact_operator and operator in {">=", "≥"}:
        operator = "(?:>=|≥)"
    elif not exact_operator and operator in {"<=", "≤"}:
        operator = "(?:<=|≤)"
    body = rf"\s*{operator}\s*{re.escape(qualification)}"
    return re.compile(rf"{re.escape(label)}\s*(?:\({body}\s*\)|（{body}\s*）|[,，:：;；]{body})")


def _annotation_parts(note):
    """Split only paired prose annotations, preserving the original qualifier."""
    normalized = note
    if note.endswith("）") and note.count("（") == 1:
        normalized = note.replace("（", "(")[:-1] + ")"
    match = _ANNOTATION.fullmatch(normalized)
    if match and (_prose_note(match[1], match[2]) or _numeric_annotation(note)):
        return match[1], match[2].strip()
    return None


def _matches_note_value(note, value):
    if value == note:
        return True
    parts = _annotation_parts(note)
    return parts is not None and value == parts[1]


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


_SQL_STRING = re.compile(r"'(?:''|[^'\n])*'|\"(?:\"\"|[^\"\n])*\"")


def _predicate_syntax(text):
    return re.sub(_SQL_STRING.pattern + r"|`(?:``|[^`\n])*`", "__Q__", text)


def _safe_separator(separator, note):
    if "-" not in separator:
        return True
    # An identifier or number beside a minus can still be an operand.
    match = _ANNOTATION.fullmatch(normalize("NFKC", note))
    return bool(match and _prose_note(match[1], match[2]))


def _predicate_field(field, expected, forms, fields, *, owned=False):
    if owned and expected and forms:
        # Work backwards from the exact suffix. No punctuation inside a literal
        # or an annotation can split the executable expression.
        sentence = field.removesuffix("。").removesuffix(".").rstrip()
        if sentence.endswith("`"):
            code = re.search(r"(`+)([^`]+)\1$", sentence)
            if (
                code
                and _PREDICATE_TOKEN.findall(code[2]) == expected
                and re.search(r"[;；,，、:：|—\s]$", sentence[: code.start()])
            ):
                sentence = sentence[: code.start()] + code[2].strip()
        tokens = list(_PREDICATE_TOKEN.finditer(sentence))
        if len(tokens) > len(expected):
            suffix = tokens[-len(expected) :]
            prefix = sentence[: suffix[0].start()]
            if [t[0] for t in suffix] == expected:
                separator = re.search(r"[;；,，、:：|—]\s*$|\s-\s+$|\s+$", prefix)
                if (
                    separator
                    and _safe_separator(separator[0], prefix[: separator.start()])
                    and _annotation_matches(prefix[: separator.start()], forms)
                ):
                    return True, True
    if (code := _CODE_PREFIX.match(field)) and _PREDICATE_TOKEN.findall(code[2]) == expected:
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
        if not _safe_separator(separator[0], note):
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
                or ("|" in lines[pos - 2] and len(table_cells(lines[pos - 2], strict=True)) >= 2)
            ):
                break
            header = table_cells(lines[pos - 1], strict=True)
            labels = [_cell_content(cell).strip() for cell in header]
            if (
                len(header) == width
                and all(labels)
                and len(set(labels)) == width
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


_FLAT_SEPARATORS = (re.compile(r"[ \t]+"), re.compile(r"[ \t]*[|,，;；:：、—][ \t]*|[ \t]+-[ \t]+"))
_PROSE_SEPARATORS = (*_FLAT_SEPARATORS, re.compile(r" ?的 ?"))
_LABEL_SEPARATORS = (re.compile(r"[ \t]+"), re.compile(r"[ \t]*[:：为][ \t]*"))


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
                for left in ("", " ")
                for right in ("", " ")
            )
        starts = (
            positions
            if not index
            else [
                (match.end(), labeled)
                for pos, labeled in positions
                for separator in (_PROSE_SEPARATORS if labeled else _FLAT_SEPARATORS)
                if (match := separator.match(field, pos)) and (labeled or "-" not in match[0])
            ]
        )
        budget -= len(starts)
        if budget < 0:
            return False
        positions = []
        for pos, labeled in starts:
            if not labeled:
                if (end := _value_end(field, pos, value)) is not None:
                    positions.append((end, False))
                continue
            # The first value can stand alone before a labeled suffix. Keep
            # this distinct from the all-flat parse, including its separators.
            if (
                index == 0
                and len(cells) in (2, 4)
                and all(re.fullmatch(r"[\u3400-\u9fff]+", name) for name in header[1:])
                and (end := _value_end(field, pos, value)) is not None
                and re.match(r"[ \t]*[，；：的]", field[end:])
            ):
                positions.append((end, True))
            if field.startswith(label, pos):
                boundary = pos + len(label)
                if field.startswith(value, boundary):
                    positions.append((boundary + len(value), True))
                for separator in _LABEL_SEPARATORS:
                    match = separator.match(field, boundary)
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


@dataclass(frozen=True)
class _TableRow:
    number: int
    raw: str
    cells: tuple[str, ...]
    header: tuple[str, ...]
    starts: frozenset[int]
    heading: str
    titles: tuple[str, ...]


def _resolve_table_rows(anchor, span, fenced_lines, sections, *, covered_headings=()):
    """Resolve complete physical rows. Only the first row can own a table prefix."""
    lines = span.text.split("\n")
    start = anchor.start_line - span.start_line
    end = anchor.end_line - span.start_line
    if not (
        0 <= start <= end < len(lines)
        and anchor.end_line <= span.end_line
        and anchor.source_id == span.source_id
        and anchor.section_id == span.section_id
        and span.start_offset is None
        and span.end_offset is None
        and anchor.text.split("\n") == lines[start : end + 1]
        and (
            (anchor.start_offset, anchor.end_offset) == (None, None)
            or (start == end and (anchor.start_offset, anchor.end_offset) == (0, len(lines[end])))
        )
    ):
        return {}
    # Trim only after matching every original line and offset. Keep physical
    # numbering so delimiter, heading and fence checks use the full context.
    while start <= end and not lines[start].strip():
        start += 1
    while end >= start and not lines[end].strip():
        end -= 1
    if start > end:
        return {}
    first = end
    while first and _is_pipe_table_line(lines[first - 1]):
        first -= 1
    width = len(table_cells(lines[end], strict=True))
    if not 2 <= width <= 128:
        return {}
    header = _table_header(lines, end, width) or []
    if not header and first < end:
        # A headerless block must start with data, not an unresolved table prefix.
        if any(not _COMPARISON.search(_predicate_syntax(lines[i])) for i in range(first, end)):
            return {}
    data = first + 2 if header else first
    heading_at = first - 1
    while heading_at >= 0 and not lines[heading_at].strip():
        heading_at -= 1
    heading = ""
    if heading_at >= 0 and re.match(r"^ {0,3}#{1,6}\s+", lines[heading_at]):
        heading = lines[heading_at].lstrip(" #").strip()
    prefix = {first} if header else set()
    if heading and header:
        prefix.add(heading_at)
    # A separately covered heading can own its restriction for the entire table.
    if heading and any(
        number == span.start_line + heading_at
        and (
            value == heading
            or (
                (title := re.fullmatch(rf"([^（(]+)[（(]{re.escape(value)}[）)]", heading))
                and not _binding_heading(title[1])
            )
        )
        for number, value in covered_headings
    ):
        heading = ""
    if (start < data and start not in prefix) or (start < end and not header):
        return {}
    if _line_in_fence(lines, end) or any(
        span.start_line + i in (fenced_lines or ()) for i in range(min(start, first), end + 1)
    ):
        return {}
    titles = sections.get(first + span.start_line, ())
    rows = {}
    for i in range(data, end + 1):
        raw = lines[i]
        cells = table_cells(raw, strict=True)
        if (
            not _is_pipe_table_line(raw)
            or not raw.rstrip().endswith("|")
            or len(cells) != width
            or any(re.fullmatch(r":?-{2,}:?", c) for c in cells)
            or cells == header
        ):
            return {}
        if i < start:
            continue
        number = i + span.start_line
        starts = {number}
        if i == data:
            starts.update(k + span.start_line for k in prefix)
        rows[number] = _TableRow(
            number,
            raw,
            tuple(cells),
            tuple(header),
            frozenset(starts),
            heading,
            titles,
        )
    return rows


def _binding_heading(heading):
    # WHERE alone introduces a section. The remainder can still restrict every row.
    body = re.sub(r"^where\b", "", heading, flags=re.I).strip()
    return bool(
        _RESTRICTION_LOGIC.search(body)
        or re.search(r"\d|[<>≤≥]|不得|禁止|不能|不可|排除|剔除|不含|不包括|除外", body)
        or re.search(r"=\s*(?:'[^']*'|\"[^\"]*\"|-?\d+)", body)
        or any(
            not match[1] or match[1].isascii()
            for match in _COMPARISON.finditer(_predicate_syntax(body).replace("`", ""))
        )
    )


def _presentations(owner, content):
    return {
        f"{owner}({content})",
        f"{owner}（{content}）",
        f"{owner}，{content}",
        f"{owner}：{content}",
    }


def _has_malformed_parens(text: str) -> bool:
    pairs = {"(": ")", "（": "）"}
    closers = {")", "）"}
    stack = []
    for ch in text:
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closers:
            if not stack or stack.pop() != ch:
                return True
    return bool(stack)


def _complete_predicate_note(summary, predicate, note):
    if "\n" in summary or "\r" in summary:
        return False
    if _has_malformed_parens(note):
        return False
    if summary.startswith("|") and summary.endswith("|"):
        return tuple(map(_cell_content, table_cells(summary, strict=True))) == (predicate, note)
    if (
        not summary.startswith("|")
        and not summary.endswith("|")
        and "|" in summary
        and tuple(map(_cell_content, table_cells(f"| {summary} |", strict=True)))
        == (predicate, note)
    ):
        return True
    if not (parts := _annotation_parts(note)):
        return False
    owner, inner = parts
    note_pat = re.compile(
        rf"{re.escape(owner)}\s*(?:\(\s*{re.escape(inner)}\s*\)|（\s*{re.escape(inner)}\s*）|"
        rf"[,，:：;；—]\s*{re.escape(inner)}|\s+{re.escape(inner)})"
    )
    sep_pat = re.compile(r"^\s*[,，;；:：、—]\s*|\s+")
    end_sep_pat = re.compile(r"(?:\s*[,，;；:：、—]\s*|\s+)$")
    expected = _PREDICATE_TOKEN.findall(predicate)
    sentence = summary.removesuffix("。").removesuffix(".").strip()
    if match := note_pat.match(sentence):
        rest = sentence[match.end() :]
        if sep := sep_pat.match(rest):
            candidate = _cell_content(rest[sep.end() :].strip())
            if _PREDICATE_TOKEN.findall(candidate) == expected:
                return True
    for match in note_pat.finditer(sentence):
        if match.end() == len(sentence):
            prefix = sentence[: match.start()]
            if sep := end_sep_pat.search(prefix):
                candidate = _cell_content(prefix[: sep.start()].strip())
                if _PREDICATE_TOKEN.findall(candidate) == expected:
                    return True
    return False


def _prove_row_rendering(row, claim, span, *, excluded=False):
    if not (
        claim.start_line in row.starts
        and claim.end_line == row.number
        and claim.section_id == span.section_id
        and getattr(claim, "source_id", span.source_id) == span.source_id
        and (
            (claim.start_offset, claim.end_offset) == (None, None)
            or (
                claim.start_line == row.number
                and (claim.start_offset, claim.end_offset) == (0, len(row.raw))
            )
        )
    ):
        return False
    if claim.effective_from or claim.effective_to:
        return False
    if excluded and claim.conditions:
        return False
    if not excluded and (claim.exceptions or claim.statement_type == "exception"):
        return False
    indexed = list(enumerate(claim.exceptions if excluded else claim.conditions))
    scope = project_markdown(claim.applicable_scope).strip() if claim.applicable_scope else None
    if claim.applicable_scope and not scope:
        return False
    if row.heading and _binding_heading(row.heading):
        if row.heading == scope:
            scope = ""
        else:
            pos = next((i for i, (_, item) in enumerate(indexed) if item == row.heading), None)
            if pos is None:
                return False
            indexed.pop(pos)
    conditions = [item for _, item in indexed]
    if scope and scope not in row.titles:
        return False
    cells, header = row.cells, row.header
    values = tuple(map(_cell_content, cells))
    syntax = [_predicate_syntax(v) for v in values]
    if any(re.search(r"['\"`]", s) for s in syntax):
        return False
    summary = claim.summary_claim.strip()
    exact_row = (
        summary.startswith("|")
        and summary.endswith("|")
        and (tuple(map(_cell_content, table_cells(summary, strict=True))) == values)
    )
    if not conditions and exact_row:
        return True
    if not all(values):
        return False
    predicates = [i for i, s in enumerate(syntax) if _COMPARISON.search(s)]
    if len(values) == 2 and 0 in predicates:
        predicate, note = values
        expected = _PREDICATE_TOKEN.findall(predicate)
        forms, _ = _annotation_forms(note)

        def same_predicate(value):
            if "\n" in value or "\r" in value:
                return False
            return _PREDICATE_TOKEN.findall(_cell_content(value.strip())) == expected

        # Only a complete summary can own a repeated qualifier or split note.
        parts = _annotation_parts(note)
        if (
            not excluded
            and parts
            and _complete_comparison(row.cells[0])
            and _complete_predicate_note(summary, predicate, note)
        ):
            # Legacy numeric prose may translate operators. Repetitions may not.
            repeated_forms = _numeric_annotation(note, exact_operator=True) or forms

            owner, inner = parts
            fields = iter(indexed)
            for idx, field in fields:
                if "\n" in field or "\r" in field:
                    return False
                value = _cell_content(field.strip())
                if (
                    same_predicate(field)
                    or value == inner
                    or _annotation_matches(value, repeated_forms)
                ):
                    continue
                if field != owner:
                    return False
                pair = next(fields, None)
                if pair is None or pair[0] != idx + 1 or pair[1] != inner:
                    return False
            return True
        # Split annotations require complete predicate and exact adjacent pair.
        if parts and any(field.strip() == parts[0] for field in conditions):
            if not _complete_comparison(row.cells[0]) or not (
                len(indexed) == 2
                and indexed[0][1] == parts[0]
                and indexed[1][1] == parts[1]
                and indexed[1][0] == indexed[0][0] + 1
            ):
                return False

        # The full row and its structured repetition must each stand on their own.
        if (
            len(conditions) == 2
            and "\n" not in summary
            and "\r" not in summary
            and same_predicate(conditions[0])
        ):
            repeated = _cell_content(conditions[1].strip())
            suffix = summary[len(note) :].lstrip()
            if repeated == note and (
                exact_row
                or summary in (f"{predicate}，{note}", f"{predicate}；{note}")
                or (
                    summary.startswith(note)
                    and suffix.startswith((":", "："))
                    and same_predicate(suffix[1:])
                )
                or (forms and _predicate_field(summary, expected, forms, [])[1])
            ):
                return True
            if exact_row and parts and repeated == parts[1]:
                return True
        note_fields = bool(conditions) and _annotation_matches("，".join(conditions), forms)
        pred_field = len(conditions) == 1 and same_predicate(conditions[0])
        if same_predicate(summary) or (
            summary.endswith(("。", ".")) and same_predicate(summary[:-1])
        ):
            if note_fields or (not forms and not conditions):
                return True
            notes = [value for value in conditions if not same_predicate(value)]
            return (
                bool(notes)
                and len(notes) == len(conditions) - 1
                and _annotation_matches("，".join(notes), forms)
            )
        if pred_field and _annotation_matches(summary, forms):
            return True
        if (
            len(conditions) >= 2
            and re.fullmatch(r"[A-Za-z_]\w*", summary)
            and re.match(rf"{re.escape(summary)}\b", predicate)
            and same_predicate(conditions[0])
            and _annotation_matches("，".join(conditions[1:]), forms)
        ):
            return True
        if conditions and not (note_fields or pred_field):
            return False
        if exact_row or _predicate_field(summary, expected, forms, [], owned=True)[1]:
            return True
        match = _ANNOTATION.fullmatch(note)
        if match and _prose_note(match[1], match[2]):
            surround = re.fullmatch(
                rf"{re.escape(match[1])}\s*[:：]\s*(.+?)\s*(?:\({re.escape(match[2])}\)|（{re.escape(match[2])}）)[。.]?",
                summary,
            )
            if surround and same_predicate(surround[1]):
                return True
    elif conditions:
        if len(conditions) != 1 or len(predicates) != 1 or not header:
            return False
        index = predicates[0]
        if _PREDICATE_TOKEN.findall(_cell_content(conditions[0])) != _PREDICATE_TOKEN.findall(
            values[index]
        ):
            return False
        if exact_row or _matches_header_prose(
            summary,
            cells[:index] + cells[index + 1 :],
            header[:index] + header[index + 1 :],
            allow_flat=True,
        ):
            return True
    if header:
        return _matches_header_prose(summary, cells, header, allow_flat=len(cells) > 2)
    return len(cells) > 2 and bool(_complete_row(cells, None).fullmatch(summary))


def _prove_table_coverage(rows, linked, span, *, excluded=False, note_value=None):
    covered = set()
    for claim in linked:
        row = rows.get(claim.end_line)
        if not row or not _prove_row_rendering(row, claim, span, excluded=excluded):
            return None
        covered.add(row.number)
    if not rows or covered != rows.keys():
        return None
    # Rebuild only proved cells. Separate a prose qualification from its label
    # so the shared call extractor cannot mistake the label for a function.
    comparison = []
    heading = next(iter(rows.values())).heading
    if heading and any(heading == m.applicable_scope or heading in m.conditions for m in linked):
        comparison.append(heading)
    for row in rows.values():
        values = list(map(_cell_content, row.cells))
        if len(values) == 2 and _COMPARISON.search(_predicate_syntax(values[0])):
            note = values[1]
            # A citation spanning multiple data rows cannot assign a note to
            # one of them. Reject ambiguous ownership even for plain text.
            if len(rows) > 1 and note_value and _matches_note_value(note, note_value):
                return None
            if numeric := _NUMERIC_NOTE.fullmatch(note):
                if _numeric_annotation(note):
                    values[1] = f"{numeric[1]}，{numeric[3]}{numeric[4]}"
            else:
                values[1] = _annotation_forms(note)[1]
        comparison.append(" | ".join(values))
        if row.heading and _binding_heading(row.heading) and row.heading not in comparison:
            comparison.append(row.heading)
    return _normalize_bounds(project_markdown("\n".join(comparison)))


def _proved_neighbor(claim, anchor, span, fenced_lines, sections, *, excluded=False):
    if not (claim.end_line < anchor.start_line or claim.start_line > anchor.end_line):
        return False
    start = claim.start_line - span.start_line
    end = claim.end_line - span.start_line
    lines = span.text.splitlines()
    if not 0 <= start <= end < len(lines):
        return False
    evidence = replace(
        anchor,
        start_line=claim.start_line,
        end_line=claim.end_line,
        start_offset=claim.start_offset,
        end_offset=claim.end_offset,
        text="\n".join(lines[start : end + 1]),
    )
    rows = _resolve_table_rows(evidence, span, fenced_lines, sections)
    return len(rows) == 1 and _prove_row_rendering(
        rows[claim.end_line], claim, span, excluded=excluded
    )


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
    source, original, linked, *, excluded, raw, anchor, span, fenced_lines=None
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
        span is not None
        and start is not None
        and len(raw_lines) >= 2
        and _is_delimiter_cells(table_cells(raw_lines[1], strict=True))
    )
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
                        if matched:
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
                owns_row = _claim_owns_row(claim, anchor, raw_line, line_number)
                opposite_fields = claim.conditions if excluded else claim.exceptions
                if opposite_fields and (
                    owns_row or any(_EXTRA_EXEC.search(x) for x in opposite_fields)
                ):
                    return original, True
                claim_complete = False
                pending_subject_keys = []
                for field in fields:
                    item_key = (id(claim), field)
                    if field in (row.strip(), exact.strip()):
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


_HEADING_PREFIX = re.compile(r"^ {0,3}#{1,6}[ \t]+")
_CIRCLED_ORDINAL = re.compile(r"[①-⑳]")


def _is_executable_heading(body):
    """Only outer calls own the heading. Prose may contain nested examples."""
    text = _INLINE_TOKEN.sub("?", body)
    depth = 0
    for token in re.finditer(r"(?<![A-Za-z_0-9])[A-Za-z_][A-Za-z_0-9]*\s*[(（]|[()（）]", text):
        if token[0][-1] in ")）":
            depth = max(0, depth - 1)
            continue
        if not depth and len(token[0]) > 1:
            # A fullwidth pair can qualify an ASCII section label with Chinese prose.
            if token[0].endswith("(") or not re.match(
                r"\s*[\u3400-\u9fff][\u3400-\u9fff，。、；：①-⑳\s]*）", text[token.end() :]
            ):
                return True
        depth += 1
    return False


def _heading_parts(body):
    """Find a single outer pair without splitting quoted or nested calls."""
    match = re.fullmatch(r"([^()（）\n]+)([（(])(.+)([）)])", body)
    if not match:
        return None
    pairs = {"(": ")", "（": "）"}
    if pairs[match[2]] != match[4]:
        return None
    stack = []
    for char in _INLINE_TOKEN.sub("", match[3]):
        if char in pairs:
            stack.append(pairs[char])
        elif char in ")）" and (not stack or stack.pop() != char):
            return None
    return None if stack else (match[1], match[3])


def _heading_ordinal_preserved(source, summary):
    body = _HEADING_PREFIX.sub("", source).strip()
    rendered = _HEADING_PREFIX.sub("", summary).strip()
    if parts := _heading_parts(body):
        owner, content = parts
        if _is_executable_heading(body):
            return rendered == body
        forms = _presentations(owner, content)
        if not owner.endswith((" ", "\t")):
            for gap in (" ", "\t"):
                forms.update((f"{owner}{gap}({content})", f"{owner}{gap}（{content}）"))
        if rendered in forms:
            return True
        if rendered.endswith(("。", ".")):
            if content.endswith(("。", ".")):
                return False
            rendered = rendered[:-1]
            if rendered in forms:
                return True
        # Earlier ordinal spellings apply only to paired headings, never to
        # flattened prose or to a change in nested punctuation.
        if not _CIRCLED_ORDINAL.search(body):
            return False
        other = _heading_parts(rendered)
        if not other or other[0] != owner:
            return False
        if re.findall(r"[()（）]", content) != re.findall(r"[()（）]", other[1]):
            return False
    elif rendered.endswith(("。", ".")) and not body.endswith(("。", ".")):
        rendered = rendered[:-1]
    if body == rendered:
        return True

    def presentation(text):
        # Preserve the complete argument list of every executable call. Only
        # prose parentheses and the spaces touching a circled ordinal may vary.
        chunks = []
        depth = start = 0
        for token in re.finditer(r"[A-Za-z_][A-Za-z_0-9]*[ \t]*[(（]|[()（）]", text):
            if not depth and len(token[0]) > 1:
                chunks.append(prose(text[start:token.start()]))
                start = token.start()
                depth = 1
            elif depth:
                depth += 1 if token[0][-1] in "(（" else -1
                if not depth:
                    chunks.append(text[start:token.end()])
                    start = token.end()
        chunks.append(text[start:] if depth else prose(text[start:]))
        return "".join(chunks)

    def prose(text):
        text = text.translate(str.maketrans("（）", "()"))
        return re.sub(r"[ \t]*([①-⑳])[ \t]*", r"\1", text)

    if _outside_inline(body, presentation) == _outside_inline(rendered, presentation):
        return True
    if re.search(r"[①-⑳]{2}", body) or any(
        _CIRCLED_ORDINAL.search(token[0]) for token in _INLINE_TOKEN.finditer(body)
    ):
        return False
    if any(
        name.isascii() and any(_CIRCLED_ORDINAL.search(arg) for arg in args)
        for _, name, args in _extract_calls(body, raw=True, include_annotations=True)
    ):
        return False
    return rendered == _CIRCLED_ORDINAL.sub(lambda m: normalize("NFKC", m[0]), body)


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
    neighbor_cache = {}
    authenticated_headings = set()
    covered_headings = set()
    local_fences = None
    if not legacy and span is not None and evidence_by_id is not None:
        for disposition in vote.dispositions:
            ev = evidence_by_id.get(disposition.obligation_id)
            if disposition.disposition != "COVERED" or not hasattr(ev, "start_line"):
                continue
            if ev.start_line != ev.end_line or not ev.text.lstrip().startswith("#"):
                continue
            if local_fences is None:
                local_fences = set(_fenced_lines(enumerate(span.text.split("\n"), span.start_line)))
            if ev.start_line in local_fences or ev.start_line in (fenced_lines or ()):
                continue
            for mid in disposition.claim_ids:
                claim = claims[mid]
                if (
                    ev.source_id == span.source_id == getattr(claim, "source_id", span.source_id)
                    and ev.section_id == span.section_id == claim.section_id
                    and claim.start_line == claim.end_line == ev.start_line
                    and claim.start_offset is None
                    and claim.end_offset is None
                    and ev.start_offset is None
                    and ev.end_offset is None
                ):
                    covered_headings.add((ev.start_line, claim.summary_claim.strip()))
                    if (
                        _HEADING_PREFIX.match(ev.text)
                        and span.start_offset is None
                        and span.end_offset is None
                        and _anchored(claim, span) == ev.text
                    ):
                        authenticated_headings.add((disposition.obligation_id, id(claim), ev.text))

    section_index = None

    def check(d, codes):
        nonlocal section_index
        o = obligations[d.obligation_id]
        linked = [claims[k] for k in d.claim_ids]
        sections = {}
        if (
            not legacy
            and span is not None
            and any(m.applicable_scope or m.conditions or m.exceptions for m in linked)
        ):
            if section_index is None:
                section_index = _section_titles(span, fenced_lines)
            sections = section_index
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
        originals = (
            _inline_originals(o.source_span)
            if not legacy and o.kind in {"NEGATION", "EXCEPTION"}
            else None
        )

        def comparison_text(group):
            return _normalize_bounds(
                claims_text(
                    group, source=o.source_span, visible=visible_source, originals=originals
                )
            )

        text = comparison_text(linked)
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
            and "|" in _QUOTED_LITERAL.sub("__Q__", o.source_span)
            and (
                _COMPARISON.search(_predicate_syntax(o.source_span))
                or _COMPARISON.search(_QUOTED_LITERAL.sub("__Q__", o.source_span).replace("`", ""))
            )
        )
        proved_neighbors = set()
        note_value = None
        if o.kind in {"FACT", "SCOPE", "FILTER", "CLASSIFICATION", "BOUNDARY", "CONDITION"}:
            note_value = getattr(o, "value_or_operator", None)
        if (
            table_predicate
            and span is not None
            and hasattr(anchor(o.id), "start_line")
            # Detached pre-V3 claims can lack a section binding. Never send
            # a materialized mention through the unbound comparison path.
            and any(
                m.section_id == span.section_id
                or m.mention_id in claims
                or re.fullmatch(r"m_[0-9a-f]{40}", m.mention_id)
                for m in linked
            )
        ):
            ev = anchor(o.id)
            rows = (
                _resolve_table_rows(
                    ev, span, fenced_lines, sections, covered_headings=covered_headings
                )
                if ev.text == o.source_span
                else {}
            )
            if len(linked) > 1 and rows:
                predicate_claims = []
                for m in linked:
                    if m.end_line < ev.start_line or m.start_line > ev.end_line:
                        if id(m) not in neighbor_cache:
                            neighbor_cache[id(m)] = _proved_neighbor(
                                m,
                                ev,
                                span,
                                fenced_lines,
                                sections,
                                excluded=o.polarity == "EXCLUDED",
                            )
                        if neighbor_cache[id(m)]:
                            proved_neighbors.add(id(m))
                            continue
                    predicate_claims.append(m)
            rendering = _prove_table_coverage(
                rows,
                predicate_claims,
                span,
                excluded=o.polarity == "EXCLUDED",
                note_value=note_value,
            )
            if rendering is not None:
                structured_source = rendering
            else:
                drift = True
        elif table_predicate and o.kind in {"FILTER", "CONDITION", "FORMULA", "BOUNDARY"}:
            structured_source, drift = _predicate_annotations(
                visible_source,
                original,
                predicate_claims,
                excluded=o.polarity == "EXCLUDED",
                raw=o.source_span,
                anchor=anchor(o.id),
                span=span,
                fenced_lines=fenced_lines,
            )
        if proved_neighbors and not drift:
            text = comparison_text(predicate_claims)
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
        related_text = comparison_text(related_claims)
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
        if (
            not legacy
            and o.kind == "FORMULA"
            and len(linked) == 1
            and local_text == text
            and (
                ("/" in original and _slash_prose(o.source_span.strip(), local_text))
                or (
                    "+" in original
                    and not table_predicate
                    and _prerequisite_rendering(o.source_span, linked[0].summary_claim)
                    and local_text == _normalize_bounds(project_markdown(linked[0].summary_claim))
                )
            )
        ):
            structured_source = expression = local_text
        if o.kind == "FORMULA" and (
            (not legacy and _approximations(original) != _approximations(related_text))
            or not _operators(expression) <= _operators(text)
            or (
                not _matches(expression, _fold(text), legacy=legacy)
                and _operand_drift(expression, text)
            )
        ):
            yield defect("FORMULA_OR_UNIT_DRIFT", quote=o.source_span)
        # A placeholder cannot establish polarity or hide an explicit negative in another cell.
        negative_source = content if content is not None else lit_norm or src
        assertion = None
        if not legacy and o.kind in {"NEGATION", "EXCEPTION"}:
            assertion = original
            if content is None:
                assertion = _assertion_view(o.source_span)
                negative_source = _assertion_view(o.value_or_operator) if lit_norm else assertion
        if rendering is not None and o.kind == "FILTER":
            negative_source = lit_norm or rendering
        if rendering is not None:
            negative_source = _SQL_STRING.sub(" ", negative_source)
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
            negative_source,
            linked,
            anchor=anchor(o.id),
            span=span,
            proved_rows=rows if rendering is not None else (),
            fenced_lines=fenced_lines,
            sections=sections,
            assertion=assertion,
            case_source=(
                o.source_span
                if not legacy and (o.kind == "EXCEPTION" or o.polarity == "EXCLUDED")
                else None
            ),
        ):
            yield defect("NEGATION_INVERSION", quote=o.source_span)
        if (
            o.kind in {"CONDITION", "FILTER"}
            and not lit_vals
            and (rendering is None or (lit_norm and lit_norm not in rendering))
        ):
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
        # A header may precede the data row, but multiple data rows cannot
        # authenticate a single annotation by their combined text.
        proved_note = False
        if rendering is not None:
            ev = anchor(o.id)
            row = rows.get(ev.end_line)
            if row is not None and ev.start_line in row.starts and len(row.cells) == 2:
                note_text = _cell_content(row.cells[1])
                if re.search(r"筛选|过滤", note_text) and _has_malformed_parens(note_text):
                    drift = True
                elif note_value and _matches_note_value(note_text, note_value):
                    if not _complete_comparison(row.cells[0]):
                        if o.kind == "CONDITION":
                            drift = True
                    else:
                        proved_note = all(
                            _complete_predicate_note(
                                claim.summary_claim.strip(), *map(_cell_content, row.cells)
                            )
                            for claim in predicate_claims
                        )
        literal_source = lit_norm
        if len(linked) == 1 and (o.id, id(linked[0]), o.source_span) in authenticated_headings:
            body = _HEADING_PREFIX.sub("", o.source_span).strip()
            if o.value_or_operator in (body, o.source_span):
                if _is_executable_heading(body):
                    if o.kind == "FACT":
                        drift = True
                elif _heading_ordinal_preserved(o.source_span, linked[0].summary_claim):
                    # Recover the Markdown prefix only for a complete, preserved heading.
                    literal_source = original
        if proved_note:
            calls = ((original, related_text, norm_intervals, related_claims),)
        elif lit_norm and _extract_calls(lit_norm):
            calls = (
                (literal_source, local_text, None, linked),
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
            heading_lines = None
            if (
                raw_src is not None
                and len(claim_scope) == 1
                and (o.id, id(claim_scope[0]), o.source_span) in authenticated_headings
            ):
                heading_lines = (o.source_span, claim_scope[0].summary_claim)
            qualified_heading = (
                raw_src is not None
                and _HEADING_PREFIX.match(o.source_span)
                and _heading_parts(_HEADING_PREFIX.sub("", o.source_span).strip())
            )
            # A single-line rendering must have its own unfenced evidence.
            if (
                qualified_heading
                and not heading_lines
                and len(claim_scope) == 1
                and claim_scope[0].start_line == claim_scope[0].end_line
            ):
                drift = True
            scope_key = tuple(getattr(c, "mention_id", None) or id(c) for c in claim_scope)
            key = (
                role,
                vote_source_id,
                ev_key,
                rel_key,
                expected,
                raw_src,
                heading_lines,
                o.value_or_operator if heading_lines else None,
                actual,
                call_intervals,
                scope_key,
            )
            results = structured_cache.get(key)
            if results is None:
                ordinal = (
                    raw_src is not None
                    and bool(_HEADING_PREFIX.match(o.source_span))
                    and bool(_CIRCLED_ORDINAL.search(o.source_span))
                )
                # A single-letter section marker can introduce a literal subclaim
                # whose entire evidence is the unmodified parenthetical text.
                if (
                    qualified_heading
                    and heading_lines
                    and re.fullmatch(r"[A-Za-z]", qualified_heading[0])
                    and heading_lines[1] == qualified_heading[1]
                    and o.value_or_operator
                    and o.value_or_operator in qualified_heading[1]
                ):
                    qualified_heading = None
                preserved = (
                    (ordinal or qualified_heading)
                    and heading_lines
                    and _heading_ordinal_preserved(*heading_lines)
                )
                comparison_claims = claim_scope
                alias_drift = False
                if raw_src is not None and len(claim_scope) == 1:
                    summary = project_markdown(claim_scope[0].summary_claim)
                    alias_drift = _alias_drift(raw_src, summary)
                    # The shared checker also reads claim fields. Restore both
                    # views only for a complete, presentation-only restatement.
                    if (
                        not alias_drift
                        and actual == _normalize_bounds(summary)
                        and (
                            preserved
                            or (
                                _PROSE_ALIAS.search(raw_src + summary)
                                and _prose_restatement(raw_src, summary)
                            )
                        )
                    ):
                        actual = expected
                        comparison_claims = [raw_src]
                results = tuple(
                    structured_defects(
                        expected,
                        actual,
                        intervals=call_intervals,
                        claims=comparison_claims,
                        raw_source=raw_src,
                        heading_lines=heading_lines,
                    )
                )
                if (
                    alias_drift
                    or (ordinal and not preserved)
                    or (qualified_heading and heading_lines and not preserved)
                ):
                    results += (defect("FORMULA_OR_UNIT_DRIFT", quote=o.source_span),)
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
