import json
import re
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Self
from unicodedata import normalize

from pydantic import Field, PrivateAttr, model_validator

from semantica_agent.semantic_audit.contracts import AuditDefect, Key, Record, Text
from semantica_agent.semantic_audit.coverage import index_sources
from semantica_agent.semantic_audit.grounding import _extract_calls, structured_defects

from .migrator import _normalize_anchor
from .review import _PHYSICAL_CHECK
from .statements import NARRATIVE_TYPES, STATEMENT_ROLES, TRIAGE_BY_ROLE, validate_statement_route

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

        def included(item):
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

    def merge(self, patch):
        _validate_ownership(self.source_coverage + patch.source_coverage)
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

    def sanitize(self, spans, project_type, *, tokens=()):
        candidates, blocked, private = [], [], set()
        for c in self.candidates:
            span = _owner(c, spans)
            text = _fold(_anchored(c, span))
            data = c.model_dump(exclude_none=True)
            rejected = list(c._blocked_fields) or [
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
            if safe_question(q.model_dump(), private, tokens=tokens):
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
        mentions = {m.mention_id: m for m in self.mentions}
        for item in self.unresolved_items:
            result[item.source_id].append(defect("UNRESOLVED_REFERENCE", detail=item.reason))
        for row in self.source_coverage:
            errors = result[row.source_id]
            if row.disposition == "UNRESOLVED":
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
                    errors.append(defect("TEMPORAL_DRIFT", detail="TEMPORAL_OR_SCOPE_AMBIGUOUS"))
                if m.unresolved_terms:
                    errors.append(defect("UNRESOLVED_REFERENCE"))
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


def _token_hash(salt: str, token: str) -> str:
    return sha256(f"{salt}:{token}".encode()).hexdigest()[:32]


def _is_ident_char(ch: str) -> bool:
    return ("a" <= ch <= "z") or ("0" <= ch <= "9") or ch == "_"


def redaction_tokens(salt: str, values: set[str]) -> list:
    entries = set()
    for raw in values:
        folded = _fold(raw).strip()
        if not folded:
            continue
        collapsed = " ".join(folded.split())
        kind = -1 if re.fullmatch(r"[a-z0-9_]+", collapsed) else len(collapsed)
        entries.add((kind, len(collapsed), _token_hash(salt, collapsed)))
        if "." in collapsed:
            for part in collapsed.split("."):
                part = part.strip()
                if len(part) >= 2:
                    pk = -1 if re.fullmatch(r"[a-z0-9_]+", part) else len(part)
                    entries.add((pk, len(part), _token_hash(salt, part)))
    return [salt, sorted([kind, length, digest] for kind, length, digest in entries)]


def _disclosed_by_tokens(folded: str, token_sets) -> bool:
    if not token_sets:
        return False
    compact = " ".join(folded.split())
    for salt, entries in token_sets:
        ident_by_len: dict[int, set[str]] = {}
        raw_by_len: dict[int, set[str]] = {}
        for kind, length, digest in entries:
            if length <= 0:
                continue
            (ident_by_len if kind < 0 else raw_by_len).setdefault(length, set()).add(digest)
        for text in (folded, compact):
            n = len(text)
            for length, digests in ident_by_len.items():
                if length > n:
                    continue
                for i in range(n - length + 1):
                    if (i == 0 or not _is_ident_char(text[i - 1])) and (
                        i + length == n or not _is_ident_char(text[i + length])
                    ):
                        if _token_hash(salt, text[i : i + length]) in digests:
                            return True
            for length, digests in raw_by_len.items():
                if length > n:
                    continue
                for i in range(n - length + 1):
                    if _token_hash(salt, text[i : i + length]) in digests:
                        return True
    return False


def disclosed(text, private, *, tokens=()):
    folded = _fold(text)
    compact = " ".join(folded.split())
    return (
        bool(_PHYSICAL_CHECK.search(compact))
        or any(_matches(v, folded, identifier=True) or _matches(v, folded) for v in private)
        or _disclosed_by_tokens(folded, tokens)
    )


def safe_question(question, private, *, tokens=()):
    return not any(
        question[k] == REDACTED_MAPPING or disclosed(question[k], private, tokens=tokens)
        for k in ("question", "impact", "left_quote", "right_quote", "first", "second")
        if k in question
    )


def _owner(item, spans):
    for s in spans:
        if _contains(s, item):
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
    if errors or item.section_id != span.section_id or not _contains(span, item):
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
    return {date or (Decimal(value), unit) for date, value, unit in _LITERAL.findall(text)}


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
    text = text.replace("≥", ">=").replace("≤", "<=").replace("≠", "!=")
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
    text = _ISO_DATE.sub(" ", _fold(text))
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
                a_l == left or a_r == right or all(t.isascii() for t in (left, right, a_l, a_r))
            ):
                return True
    return False


def _operators(text):
    text = _ISO_DATE.sub(" ", text)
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


def trace_defects(inventory, vote, claims, *, evidence_by_id=None):
    obligations = {o.id: o for o in inventory.obligations}

    def anchor(oid):
        return evidence_by_id[oid] if evidence_by_id is not None else obligations[oid].source_span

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
            yield defect(
                "CLASSIFICATION_LOSS",
                quote=o.source_span,
                detail="Qualified statements require a substantive route",
            )
        text = _normalize_bounds(claims_text(linked))
        literal = getattr(o, "value_or_operator", None)
        original = _normalize_bounds(o.source_span)
        lit_norm = _normalize_bounds(literal) if literal else None
        lit_vals = _literals(lit_norm) if lit_norm else set()
        src = lit_norm if lit_vals else original
        if literal and re.fullmatch(r"[+-]?\d+(?:\.\d+)?%?", literal):
            literal_with_unit = literal
            if not literal.endswith("%"):
                value = Decimal(literal)
                values = _literals(original)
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
        related_claims = [claims[mid] for mid in related_ids] if related_ids else linked
        related_text = _normalize_bounds(claims_text(related_claims))
        original_values = _literals(original)
        shared_values = (
            not lit_vals
            and original_values
            and any(
                row.disposition == "COVERED"
                and row.obligation_id != o.id
                and anchor(row.obligation_id) == anchor(o.id)
                and original_values
                <= _literals(
                    getattr(obligations[row.obligation_id], "value_or_operator", None) or ""
                )
                for row in vote.dispositions
            )
        )
        if shared_values or (
            not literal and (len(original_values) > 1 or len(_extract_calls(src)) > 1)
        ):
            text = related_text
        expression = (
            lit_norm
            if lit_norm and _operators(lit_norm) and len(lit_norm.strip()) > 1
            else original
        )
        if o.kind == "FORMULA" and (
            not _operators(expression) <= _operators(text)
            or (not _matches(expression, _fold(text)) and _operand_drift(expression, text))
        ):
            yield defect("FORMULA_OR_UNIT_DRIFT", quote=o.source_span)
        if (
            o.kind in {"NEGATION", "EXCEPTION"}
            or o.polarity == "EXCLUDED"
            or (o.kind == "FILTER" and _NEGATION.search(lit_norm or src))
        ) and not _negation_preserved(lit_norm or src, linked):
            yield defect("NEGATION_INVERSION", quote=o.source_span)
        if o.kind in {"CONDITION", "FILTER"} and not lit_vals:
            if literal and not _matches(lit_norm, _fold(local_text)):
                yield defect("CONDITION_OMISSION", quote=o.source_span)
            elif not literal and _condition_omitted(original, local_text, related_text, linked):
                yield defect("CONDITION_OMISSION", quote=o.source_span)
        if not _literals(src) <= _literals(text) or any(
            (
                re.search(rf"(?:{op})(?=\s*[+-]?\d)", src)
                or re.search(rf"[\w)]\s*(?:{op})\s*\w", src)
            )
            and not re.search(pattern, text, re.I)
            for op, pattern in _COMPARISONS
        ):
            yield defect("MISSING_OBLIGATION", quote=o.source_span)
        intervals = {
            (m.effective_from, m.effective_to)
            for m in related_claims
            if m.effective_from or m.effective_to
        }
        if lit_norm and _extract_calls(lit_norm):
            yield from structured_defects(lit_norm, local_text)
            yield from structured_defects(original, related_text, intervals=intervals or None)
        else:
            yield from structured_defects(src, text)
            yield from structured_defects(original, related_text, intervals=intervals or None)
