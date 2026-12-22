import json
import re
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Self
from unicodedata import normalize

from pydantic import Field, model_validator

from semantica_agent.semantic_audit.contracts import AuditDefect, Key, Record, Text
from semantica_agent.semantic_audit.coverage import index_sources
from semantica_agent.semantic_audit.grounding import structured_defects

from .migrator import _normalize_anchor
from .review import _PHYSICAL_CHECK
from .statements import NARRATIVE_TYPES, STATEMENT_ROLES, TRIAGE_BY_ROLE, validate_statement_route

Term = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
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
        digest = sha256(
            json.dumps({k: data[k] for k in keys}, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        return dict(data, source_authority=None, claim_sha256=digest)


class Stage1Candidate(Range):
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

        def included(line):
            return any(s.contains(line, line) for s in spans)

        return Stage1ExtractResponse(
            mentions=[m for m in self.mentions if included(m.start_line)],
            candidates=[c for c in self.candidates if included(c.start_line)],
            source_coverage=[r for r in self.source_coverage if r.source_id in ids],
            unresolved_items=[r for r in self.unresolved_items if r.source_id in ids],
            business_questions=[
                q
                for q in self.business_questions
                if included(q.left_line) and included(q.right_line)
            ],
        )

    def merge(self, patch):
        if (
            len({m.mention_id for m in patch.mentions}) != len(patch.mentions)
            or len({c.candidate_id for c in patch.candidates}) != len(patch.candidates)
            or len({q.question_id for q in patch.business_questions})
            != len(patch.business_questions)
        ):
            raise ValueError("候选或提及编号重复")

        def rekey(prefix, existing, incoming):
            taken = set(existing) | set(incoming)
            mapping = {}
            idx = 1
            for raw in incoming:
                if raw not in existing:
                    mapping[raw] = raw
                    continue
                while f"{prefix}{idx}" in taken:
                    idx += 1
                key = f"{prefix}{idx}"
                taken.add(key)
                mapping[raw] = key
            return mapping

        m_map = rekey(
            "rm", {m.mention_id for m in self.mentions}, [m.mention_id for m in patch.mentions]
        )
        c_map = rekey(
            "rc",
            {c.candidate_id for c in self.candidates},
            [c.candidate_id for c in patch.candidates],
        )
        q_map = rekey(
            "rq",
            {q.question_id for q in self.business_questions},
            [q.question_id for q in patch.business_questions],
        )
        return Stage1ExtractResponse(
            mentions=self.mentions
            + [m.model_copy(update=dict(mention_id=m_map[m.mention_id])) for m in patch.mentions],
            candidates=self.candidates
            + [
                c.model_copy(update=dict(candidate_id=c_map[c.candidate_id]))
                for c in patch.candidates
            ],
            source_coverage=self.source_coverage
            + [
                r.model_copy(
                    update=dict(mention_ids=[m_map.get(mid, mid) for mid in r.mention_ids])
                )
                for r in patch.source_coverage
            ],
            unresolved_items=self.unresolved_items + patch.unresolved_items,
            business_questions=self.business_questions
            + [
                q.model_copy(update=dict(question_id=q_map[q.question_id]))
                for q in patch.business_questions
            ],
        )

    def validate_sources(self, spans, *, question_spans=None):
        if len({q.question_id for q in self.business_questions}) != len(self.business_questions):
            raise ValueError("业务问题编号重复")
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

    def sanitize(self, spans, project_type):
        candidates, blocked, private = [], [], set()
        for c in self.candidates:
            span = _owner(c, spans)
            text = _fold(_anchored(c, span))
            data = c.model_dump(exclude_none=True)
            rejected = [
                k
                for k in MAPPING_FIELDS
                if k in data
                and (
                    project_type == "knowledge_only"
                    or not data[k].strip()
                    or not _matches(data[k], text, identifier=k != "proposed_predicate")
                )
            ]
            if rejected:
                for k in MAPPING_FIELDS:
                    value = data.pop(k, None)
                    if value and value.strip():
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
        for q in self.business_questions:
            if safe_question(q.model_dump(), private):
                safe.append(q)
                continue
            span = next((s for s in spans if s.contains(q.left_line, q.left_line)), spans[0])
            blocked.append(
                dict(
                    code="FABRICATED_MAPPING_BLOCKED",
                    source_id=span.source_id,
                    message="业务问题包含未确认的物理信息，已拦截",
                )
            )
        self.business_questions = safe
        return candidates, blocked, private

    def deterministic(self, spans):
        result = {s.source_id: [] for s in spans}
        by_id = {s.source_id: s for s in spans}
        mentions = {m.mention_id: m for m in self.mentions}
        for item in self.unresolved_items:
            result[item.source_id].append(defect("UNRESOLVED_REFERENCE", detail=item.reason))
        for row in self.source_coverage:
            errors = result[row.source_id]
            if row.disposition == "UNRESOLVED":
                errors.append(defect("UNRESOLVED_REFERENCE"))
            span = by_id[row.source_id]
            if row.disposition == "SKIPPED_NON_SEMANTIC" and (
                _has_restriction(span.text) or SKIP_RESTRICTION.search(span.text)
            ):
                errors.append(defect("MISSING_OBLIGATION"))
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
                    m.conditions
                    or m.exceptions
                    or m.effective_from
                    or m.effective_to
                    or (
                        m.statement_type != "reference"
                        and (
                            _has_restriction(m.summary_claim)
                            or _has_restriction(_anchored(m, span))
                        )
                    )
                ):
                    errors.append(
                        defect(
                            "CLASSIFICATION_LOSS",
                            claim_id=m.mention_id,
                            detail=_CLASSIFICATION_HINT,
                        )
                    )
                if m.triage_category == "DISCUSSION_OR_TEMPORAL" and not (
                    (m.effective_from or "").strip() and m.applicable_scope.strip()
                ):
                    errors.append(defect("TEMPORAL_DRIFT", detail="TEMPORAL_OR_SCOPE_AMBIGUOUS"))
                if m.unresolved_terms:
                    errors.append(defect("UNRESOLVED_REFERENCE"))
            if claims:
                intervals = {(m.effective_from, m.effective_to) for m in claims}
                errors.extend(
                    structured_defects(
                        by_id[row.source_id].text, claims_text(claims), intervals=intervals
                    )
                )
        return result


def _anchored(item, span):
    return "\n".join(
        r["text"] for r in span.lines if item.start_line <= r["line_no"] <= item.end_line
    )


def _fold(value):
    return normalize("NFKC", value).casefold()


def _matches(value, text, *, identifier=False):
    v = _fold(value).strip()
    if not v:
        return False
    prefix = suffix = ""
    if identifier:
        prefix, suffix = r"(?<![a-z0-9_])", r"(?![a-z0-9_])"
    else:
        if v[0] in "=<>!":
            prefix = r"(?<![=<>!])"
        elif re.match(r"[a-z0-9_]", v[0]):
            prefix = r"(?<![a-z0-9_.])"
        if v[-1].isdigit():
            suffix = r"(?![0-9.eE])"
        elif re.match(r"[a-z0-9_]", v[-1]):
            suffix = r"(?![a-z0-9_])"
        elif v[-1] in "=<>!":
            suffix = r"(?![=<>!])"
    return re.search(prefix + re.escape(v) + suffix, text) is not None


def disclosed(text, private):
    folded = _fold(text)
    compact = " ".join(folded.split())
    return bool(_PHYSICAL_CHECK.search(compact)) or any(
        _matches(v, folded, identifier=True) or _matches(v, folded) for v in private
    )


def safe_question(question, private):
    return not any(
        disclosed(question[k], private)
        for k in ("question", "impact", "left_quote", "right_quote", "first", "second")
        if k in question
    )


def _owner(item, spans):
    for s in spans:
        if s.contains(item.start_line, item.end_line):
            return s
    raise ValueError("锚点越界")


def _anchor(item, span):
    local = item.model_dump()
    local["start_line"] -= span.start_line - 1
    local["end_line"] -= span.start_line - 1
    *_, errors = _normalize_anchor(
        local,
        lines=span.lines,
        valid_section_ids={span.section_id},
        default_section_id=span.section_id,
    )
    if (
        errors
        or item.section_id != span.section_id
        or (item.start_offset, item.end_offset) != (span.start_offset, span.end_offset)
    ):
        raise ValueError("锚点无效")


def defect(code, **kwargs):
    return AuditDefect(code=code, severity="SUBSTANTIVE", **kwargs)


def claims_text(claims):
    return "\n".join(
        t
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


_CLASSIFICATION_HINT = (
    "Use non-narrative statement_type (definition/filter/formula/boundary/exception) "
    "with triage_category=DEFINITIONAL (or DISCUSSION_OR_TEMPORAL for scoped dated changes), "
    "not process/scenario/reference/skip"
)
_ISO_DATE = re.compile(r"\b\d{4}-\d{1,2}-\d{1,2}\b")
_FORMULA_EQ = re.compile(r"(?<![<>!=])=(?!=)[^=\n]*[*×/÷+\-]")
_NON_EQ_RESTRICTION = re.compile(
    r"(?:>=|<=|>|<|≥|≤)\s*[+-]?\d|\b(?:in|sum|count|avg|min|max)\s*\(|"
    r"不得|禁止|除外|排除|剔除|不计入|不包括|不纳入|!=|<>|≠|\b(?:not|never|exclude\w*|except\w*|unless|without|forbidden|prohibited)\b|"
    r"\d{4}[-年/]\d{1,2}(?:[-月/]\d{1,2}日?)?\s*(?:至|到|[-~—–,/]|and|to|through)\s*\d{4}",
    re.I,
)
RESTRICTION = re.compile(
    r"(?:>=|<=|>|<|≥|≤)\s*[+-]?\d|\b(?:in|sum|count|avg|min|max)\s*\(|(?<![<>!=])=(?!=)[^=\n]*[*×/÷+\-]|"
    r"不得|禁止|除外|排除|剔除|不计入|不包括|不纳入|!=|<>|≠|\b(?:not|never|exclude\w*|except\w*|unless|without|forbidden|prohibited)\b|"
    r"\d{4}[-年/]\d{1,2}(?:[-月/]\d{1,2}日?)?\s*(?:至|到|[-~—–,/]|and|to|through)\s*\d{4}",
    re.I,
)


def _has_restriction(text):
    return bool(_NON_EQ_RESTRICTION.search(text) or _FORMULA_EQ.search(_ISO_DATE.sub(" ", text)))


SKIP_RESTRICTION = re.compile(
    r"仅限|仅适用于|只有|仅当|必须|须满足|\b(?:only|must|mandatory|required)\b", re.I
)
CONDITION = re.compile(
    r"仅|只|当|限|满足|前提|要求|\b(?:only|when|if|must|require\w*|eligible|active|valid)\b", re.I
)
_QUALIFIER = re.compile(
    r"\b(?:only|must be|require\w*)\s+(?:the\s+)?([a-z][a-z0-9_]{2,})\b|"
    r"(?:仅统计|仅适用于|仅限|只有|仅|限于|要求|满足)([\u4e00-\u9fff]{2})",
    re.I,
)
_NEGATION = re.compile(
    r"不|未|无|非|禁止|除外|排除|剔除|以外|!=|<>|≠|"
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


def _literals(text):
    text = re.sub(
        r"^#{1,6}[^\S\n]+\d+(?:\.\d+)*\.[^\S\n]+|^[^\S\n]*\d+[.)][^\S\n]+",
        "",
        text,
        flags=re.MULTILINE,
    )
    return {date or (Decimal(value), unit) for date, value, unit in _LITERAL.findall(text)}


def _normalize_bounds(text):
    text = re.sub(
        r"(?:不低于|不少于|至少|\b(?:at least|no less than))(?=\s*-?\d)", ">=", text, flags=re.I
    )
    return re.sub(
        r"(?:不高于|不超过|至多|\b(?:at most|no more than))(?=\s*-?\d)", "<=", text, flags=re.I
    )


_DATE_OR_CODE = re.compile(r"\d{4}[-/]\d{1,2}[-/]\d{1,2}|\b(?:[A-Z][A-Z_0-9]+-\d+|[a-z_]+-0\d+)\b")
_OPERAND = r"(?:\d+\.\d+|\w+)"
_ORDERED_PAIR = re.compile(rf"\(?\b({_OPERAND})\b\)?\s*([/-])\s*(?=\(?\b({_OPERAND})\b\)?)")


def _ordered_pairs(text):
    text = _fold(_DATE_OR_CODE.sub(" ", text))
    text = text.replace("除以", "/").replace("÷", "/").replace("减", "-")
    return set(_ORDERED_PAIR.findall(text))


def _reversed_operands(src, text):
    actual = _ordered_pairs(text)
    return any((right, op, left) in actual for left, op, right in _ordered_pairs(src) - actual)


def _operators(text):
    text = _DATE_OR_CODE.sub("0", text)
    return {
        op
        for op, pattern in (
            ("*", r"[*×乘]"),
            ("/", r"[/÷]|(?<![排剔])除(?!外|非)"),
            ("+", r"[+加]"),
            ("-", r"减|[\w)]\s*-\s*[\w(]"),
        )
        if re.search(pattern, text)
    }


def _terms(text):
    text = _NEGATION.sub(" ", text.casefold())
    tokens = set(re.findall(r"\b[a-z][a-z0-9_]{2,}\b", text))
    tokens.update(re.findall(r"(?=([\u4e00-\u9fff]{2}))", text))
    return tokens - {"the", "and", "for", "are", "from", "all", "any", "with", "include", "except"}


def _negation_preserved(src, linked):
    terms = _terms(src)

    def related(value):
        return bool(terms & _terms(value))

    direct = [t for m in linked for t in (m.summary_claim, *m.conditions, m.applicable_scope)]
    exceptions = [t for m in linked for t in m.exceptions]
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
        or any(m.statement_type == "exception" and related(m.summary_claim) for m in linked)
    )


def trace_defects(inventory, vote, claims):
    obligations = {o.id: o for o in inventory.obligations}
    for d in vote.dispositions:
        if d.disposition != "COVERED":
            continue
        o = obligations[d.obligation_id]
        linked = [claims[k] for k in d.claim_ids]
        if not linked:
            yield defect("MISSING_OBLIGATION", quote=o.source_span)
            continue
        if o.kind in {
            "FORMULA",
            "EXCEPTION",
            "CONDITION",
            "NEGATION",
            "FILTER",
            "BOUNDARY",
        } and all(m.statement_type in NARRATIVE_TYPES for m in linked):
            yield defect("CLASSIFICATION_LOSS", quote=o.source_span, detail=_CLASSIFICATION_HINT)
        text = _normalize_bounds(claims_text(linked))
        src = _normalize_bounds(o.source_span)
        if o.kind == "FORMULA" and (
            not _operators(src) <= _operators(text) or _reversed_operands(src, text)
        ):
            yield defect("FORMULA_OR_UNIT_DRIFT", quote=o.source_span)
        if o.kind in {"CONDITION", "FILTER"}:
            qualifiers = _QUALIFIER.findall(src)
            folded = _fold(text)
            if any(not _matches(a or b, folded) for a, b in qualifiers) or (
                not qualifiers
                and CONDITION.search(src)
                and not any(m.conditions for m in linked)
                and not CONDITION.search(text)
            ):
                yield defect("CONDITION_OMISSION", quote=o.source_span)
        if (
            o.kind in {"NEGATION", "EXCEPTION"} or o.polarity == "EXCLUDED" or _NEGATION.search(src)
        ) and not _negation_preserved(src, linked):
            yield defect("NEGATION_INVERSION", quote=o.source_span)
        if not _literals(src) <= _literals(text) or any(
            re.search(op, src) and not re.search(pattern, text, re.I)
            for op, pattern in _COMPARISONS
        ):
            yield defect("MISSING_OBLIGATION", quote=o.source_span)
        yield from structured_defects(src, text)
