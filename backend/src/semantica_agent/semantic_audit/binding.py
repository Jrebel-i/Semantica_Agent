"""Deterministic checks on independently inventoried semantic dimensions."""

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum, auto
from functools import cache
from itertools import pairwise

import sqlglot
from sqlglot import exp

from .contracts import AuditDefect, ObligationItem
from .grounding import (
    _CALENDAR_PARTS,
    _COMPARISON,
    _extract_calls,
    _sql_annotations,
    _strip_assignment,
    plain_structured_defects,
)
from .grounding import _facts_plain as _facts
from .grounding import _plain_calendar_dates as extract_calendar_dates
from .grounding import extract_plain_calendar_date_list as extract_calendar_date_list
from .grounding import extract_plain_numeric_facts as extract_numeric_facts
from .grounding import parse_plain_formula_ast as parse_formula_ast
from .markdown_projection import project_markdown
from .wire import ResolvedEvidence


@dataclass(frozen=True)
class SemanticClaimView:
    statement_type: str
    assertion: str
    conditions: tuple[str, ...] = ()
    exceptions: tuple[str, ...] = ()
    formula: str = ""
    unit: str = ""
    interval: tuple[str | None, str | None] = (None, None)
    filters: tuple[str, ...] = ()
    scope: str = ""
    precision: str = ""
    grain: str = ""
    target: str = ""
    object_name: str = ""
    defaulted_fields: tuple[str, ...] = ()

    @classmethod
    def from_rule(cls, rule, physical=None, *, defaulted_fields=()):
        return cls(
            rule.statement_type,
            rule.assertion,
            tuple(getattr(rule, "conditions", ())),
            tuple(getattr(rule, "exceptions", ())),
            getattr(rule, "formula", None) or "",
            getattr(rule, "unit", ""),
            (getattr(rule, "effective_from", None), getattr(rule, "effective_to", None)),
            tuple(f.expression for f in physical.filters if f.kind == "REQUIRED")
            if physical
            else (),
            rule.applicable_scope or "",
            precision="" if "precision" in defaulted_fields else getattr(rule, "precision", ""),
            grain="" if "grain" in defaulted_fields else getattr(rule, "grain", ""),
            target=getattr(rule, "target", ""),
            object_name=getattr(rule, "object", ""),
            defaulted_fields=tuple(defaulted_fields),
        )

    @property
    def text(self):
        # Measurements have their own binding rules. Adding them here would let
        # their numbers, identifiers or dates discharge unrelated obligations.
        return "\n".join(
            v
            for v in (
                self.assertion,
                self.formula,
                self.unit,
                *self.conditions,
                *self.exceptions,
                *self.filters,
                self.scope,
                *self.interval,
            )
            if v
        )


_DATE = re.compile(r"\d{4}-\d\d-\d\d")
_NUMBER = re.compile(r"(?<![a-zA-Z_\d])([+-]?\d+(?:\.\d+)?)\s*(%?)")
_EXCLUSION_WORDS = (
    r"exclude[ds]?|excluding|except|excepted|excepting|omit\w*|without|forbidden|prohibited"
)
_NEGATIVE = re.compile(
    rf"不|未|无|非|禁止|除外|排除|剔除|以外|!=|<>|≠|\b(?:no|not|never|cannot|[a-z]+n['’]t|unless|{_EXCLUSION_WORDS})\b",
    re.I,
)
_EXCLUSION_MARKER = re.compile(
    rf"除外|排除|剔除|以外|禁止|不含|不计入|不统计|不纳入|\b(?:{_EXCLUSION_WORDS})\b",
    re.I,
)
_EXC_COND_PREFIX = re.compile(r"^(?:如果|若是|若|当|凡是|凡|对于|针对)+")
_EXC_COND_SUFFIX = re.compile(r"(?:的情况下|情况下|情形下|条件下|的时候|情况|情形|条件|时候|时)+$")
_PREDICATE_NEGATOR = re.compile(r"不|未|无|非|!=|<>|≠|\b(?:no|not|never|unless)\b", re.I)
_NUMERIC_COMPARAND = r"(?=\s*[+-]?\d)"
_LOWER_BOUND = r"不得?(?:低于|小于|少于|早于)"
_UPPER_BOUND = r"不得?(?:高于|大于|超过|晚于)"
# The trailing English alternative has a word boundary only for symbolic comparisons.
_GREATER = r"大于|高于|晚于|超过|\b(?:more|greater) than"
_LESS = r"小于|低于|早于|\bless than"
_AT_LEAST = r"大于或?等于|至少|\b(?:at least|no less than)"
_AT_MOST = r"小于或?等于|至多|\b(?:at most|no more than)"
_COMPARATORS = (
    (re.compile(_LOWER_BOUND), ">="),
    (re.compile(_UPPER_BOUND), "<="),
    (re.compile(rf"(?:≥|{_AT_LEAST}){_NUMERIC_COMPARAND}", re.I), ">="),
    (re.compile(rf"(?:≤|{_AT_MOST}){_NUMERIC_COMPARAND}", re.I), "<="),
    (re.compile(rf"(?:{_GREATER}){_NUMERIC_COMPARAND}", re.I), ">"),
    (re.compile(rf"(?:{_LESS}){_NUMERIC_COMPARAND}", re.I), "<"),
)
_SYMBOLIC_COMPARATORS = (
    (re.compile(rf"≥|{_LOWER_BOUND}|{_AT_LEAST}\b", re.I), ">="),
    (re.compile(rf"≤|{_UPPER_BOUND}|{_AT_MOST}\b", re.I), "<="),
    (re.compile(rf"{_GREATER}\b", re.I), ">"),
    (re.compile(rf"{_LESS}\b", re.I), "<"),
)
# All verbal comparators above require a Latin letter or one of these characters.
_COMPARATOR_HINT = re.compile(r"[A-Za-z≥≤不至大小高低晚早超]")
_QUOTED_LIT = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")
_SYMBOLIC_OP = re.compile(r">=|<=|(?<![<>!])>(?!=)|(?<![<>!])<(?!=)")
_PLAIN_NUMBER = re.compile(r"[ \t]*[+-]?\d+(?:\.\d+)?%?(?=$|[，,；;。\r\n])")
_SUBJECT_COMPARISON = re.compile(r"(?<![\w.])([\w.]+)[^\S\n]*(?=" + _COMPARISON.pattern + ")")
_OP_STOP_CHARS = frozenset(" \t\r\n，,；;。:：|\"'<>!=且和与或")
_ASCII_OPERAND = re.compile(r"^[a-z0-9_.+\-*/×÷%(),]+")
_CALL_OPERAND = re.compile(r"^[a-z_][a-z0-9_.]*\(.*\)$")
_NON_ASCII_SUFFIX = re.compile(r"^[^\W\d_A-Za-z]+$")
_NON_ASCII_MATH = re.compile(r"[+\-*/×÷%()]")
_DIGITS = re.compile(r"\d+")
_MATH_SPACE = re.compile(r"(?<=[\w.)）])[ \t]*([+\-*/×÷%])[ \t]*(?=[+\-]?[\w.(（])")
_CALL_SPACE = re.compile(r"(?<=[A-Za-z0-9_.])[ \t]+(?=[（(])")
_LEADING_PROSE_PREFIX = re.compile(r"^[^\W\d_A-Za-z]+(?=[A-Za-z_(])")
_SINGLE_CHAR_PARTICLES = frozenset("的了是在为与和或及对按由从至到得地着过")
_LEADING_DOT_SLASH = re.compile(r"^(?:\./)+")
_PURE_NUM_LITERAL = re.compile(r"^[+-]?\d+(?:\.\d+)?%?(?:[^\W\d_]{1,4})?$")
_NUMERIC_TOKEN = re.compile(r"^[+-]?\d")
_REF_INTRO = re.compile(
    r"(?:^|(?<=[\s，,；;。:：|]))(?:详见于|详见|参见|参考|请见|使用|引用|见|\b(?:refer\s+to|see|reference)\b)\s*",
    re.I,
)
_REF_TOKEN_SEP = re.compile(r"[\s，,；;。:：|\"']+")
_FILE_TOKEN = re.compile(r".+\.[A-Za-z0-9]{1,8}$")
_PHRASE_PUNCT = re.compile(r"[\s，,；;。.:：!！?？\"'‘’“”`()（）\[\]|]+")
_CODE_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)*")
_MD_LINK_LABEL = re.compile(r"\[([^\[\]\r\n]*)\]\(")


def _paren_pairs(text, opening="(", closing=")", *, single_line=False):
    pairs, stack = {}, []
    for i, ch in enumerate(text):
        if single_line and ch in "\r\n":
            stack.clear()
        elif ch == opening:
            stack.append(i)
        elif ch == closing and stack:
            pairs[stack.pop()] = i
    return pairs


def _extract_md_links(text):
    """Match the innermost label and its balanced, single-line target."""
    if "](" not in text or "[" not in text or ")" not in text:
        return []
    pairs = _paren_pairs(text, single_line=True)
    links = []
    end = -1
    for match in _MD_LINK_LABEL.finditer(text):
        if match.start() <= end or match.end() - 1 not in pairs:
            continue
        end = pairs[match.end() - 1]
        if match[1] and match.end() < end:
            links.append((match[1], text[match.end() : end]))
    return links


def _normalize(text, comparators=_COMPARATORS):
    if not text:
        return text
    text = text.replace("＞", ">").replace("＜", "<").replace("＝", "=")
    if not _COMPARATOR_HINT.search(text):
        return text
    for pattern, op in comparators:
        text = pattern.sub(op, text)
    return text


def _claim_affirmative(claim):
    return "\n".join(
        v for v in (claim.assertion, claim.formula, *claim.conditions, *claim.filters) if v
    )


def _claims_affirmative(claims):
    return "\n".join(part for c in claims if (part := _claim_affirmative(c)))


def _strip_outer_parens(expr):
    expr = expr.strip()
    if not expr.startswith(("(", "（")) or not expr.endswith((")", "）")):
        return expr
    # Count each kind separately, as the operand scanner does for mixed widths.
    pairs = _paren_pairs(expr)
    if "（" in expr:
        pairs.update(_paren_pairs(expr, "（", "）"))
    left, right = 0, len(expr) - 1
    while left < right and pairs.get(left) == right:
        left += 1
        right -= 1
        while left <= right and expr[left].isspace():
            left += 1
        while left <= right and expr[right].isspace():
            right -= 1
    return expr[left : right + 1]


def _canonical_calendar_date(value: str) -> str | None:
    match = _CALENDAR_PARTS.fullmatch(value)
    if not match:
        return None
    year, _, month, day = match.groups()
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def _matching_paren(text, start, step):
    opening = text[start]
    closing = {"(": ")", "（": "）", "）": "（"}[opening]
    depth = 1
    for i in range(start + step, len(text) if step > 0 else -1, step):
        if text[i] in "\r\n":
            break
        if text[i] == opening:
            depth += 1
        elif text[i] == closing:
            depth -= 1
            if depth == 0:
                return i
    return None


def _peek_parens_before_math(text, start):
    pos = start
    while pos < len(text) and text[pos] in "(（":
        close = _matching_paren(text, pos, 1)
        if close is None:
            return False
        pos = close + 1
        while pos < len(text) and text[pos] in " \t":
            pos += 1
    return pos > start and pos < len(text) and text[pos] in "+-*/×÷%"


def _scan_operand(text, edge, *, left):
    """Scan away from an operator. Parentheses never carry across claim boundaries."""
    if left:
        pos, stop, step = edge - 1, -1, -1
        opening, closing, wide_open, wide_close = ")(）（"
    else:
        pos, stop, step = edge, len(text), 1
        opening, closing, wide_open, wide_close = "()（）"
    depth = wide_depth = 0
    while pos != stop:
        ch = text[pos]
        if ch in "\r\n":
            break
        if ch == opening:
            depth += 1
        elif ch == closing:
            if not depth:
                break
            depth -= 1
        elif ch == wide_open:
            if (
                not left
                and not depth
                and not wide_depth
                and pos > edge
                and not text[edge:pos].isascii()
                and not _peek_parens_before_math(text, pos)
            ):
                break
            wide_depth += 1
        elif ch == wide_close:
            if not wide_depth:
                break
            wide_depth -= 1
        elif not depth and not wide_depth and ch in _OP_STOP_CHARS:
            if not left and ch in " \t":
                while pos < stop and text[pos] in " \t":
                    pos += 1
                if _peek_parens_before_math(text, pos):
                    continue
            break
        pos += step
    if depth or wide_depth:
        return ""
    raw = text[pos + 1 : edge] if left else text[edge:pos]
    return _strip_outer_parens(
        raw.replace(" ", "").replace("\t", "").replace("（", "(").replace("）", ")")
    )


def _scan_left_operand(text, pos):
    while pos and text[pos - 1] in " \t":
        pos -= 1
    if not pos:
        return ""
    if text[pos - 1] == "）":
        start = _matching_paren(text, pos - 1, -1)
        if start is None:
            return ""
        if start == 0 or text[start - 1] in _OP_STOP_CHARS:
            return _strip_outer_parens(text[start:pos].replace("（", "(").replace("）", ")"))
        if not text[start - 1].isascii():
            pos = start
    raw = _strip_outer_parens(_LEADING_PROSE_PREFIX.sub("", _scan_operand(text, pos, left=True)))
    if date := _canonical_calendar_date(raw):
        return date
    return "" if _NUMERIC_TOKEN.match(raw) and not _DATE.fullmatch(raw) else raw


def _scan_right_operand(text, pos):
    while pos < len(text) and text[pos] in " \t":
        pos += 1
    return _scan_operand(text, pos, left=False)


_UNIT_ANNOTATION = re.compile(
    r"\s*(?P<subject>[\w.-]+(?:[ \t]+[\w.-]+)*)[ \t]*[（(]"
    r"(?P<unit>[^()（）\n<>=!]+)[)）]"
)


def _split_top_level_clauses(
    text, *, sentences=False, split_commas=True, split_cells=True, extra_separators=""
):
    separators = "；;。\n" + ("，," if split_commas else "") + extra_separators
    if sentences:
        separators += "！？?" + ("|" if split_cells else "")
    clauses = []
    start = 0
    depth = 0
    quote = None
    for idx, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch == "'" and idx and re.fullmatch(r"[a-zA-Z]'[a-zA-Z]", text[idx - 1:idx + 2]):
            continue
        if ch in "'\"":
            quote = ch
        elif ch in "(（":
            depth += 1
        elif ch in ")）" and depth > 0:
            depth -= 1
        elif sentences and ch in "“‘`「":
            quote = {"“": "”", "‘": "’", "`": "`", "「": "」"}[ch]
        elif depth == 0:
            if sentences and ch == ".":
                # Keep decimal points (including .5) and qualified identifiers intact.
                if idx + 1 < len(text) and (
                    text[idx + 1].isdigit()
                    or (idx and re.match(r"\w\.\w", text[idx - 1 : idx + 2]))
                ):
                    continue
            elif ch not in separators and not (
                sentences and ch == "!" and not text.startswith("!=", idx)
            ):
                continue
            part = text[start:idx].strip()
            if part:
                clauses.append(part)
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        clauses.append(tail)
    return clauses


def _obligation_clause(original: str, literal: str) -> str | None:
    literal = literal.strip()
    if (
        not literal
        or original.casefold().count(literal.casefold()) != 1
        or _PURE_NUM_LITERAL.fullmatch(literal)
        or extract_numeric_facts(literal)
        or extract_calendar_dates(literal)
    ):
        return None
    # A literal may itself span a comma, but never a sentence boundary.
    clauses = _split_top_level_clauses(
        original, sentences=True, split_commas=not re.search(r"[,，]", literal)
    )
    matches = [clause for clause in clauses if _contains_term(literal, clause)]
    return matches[0] if len(matches) == 1 else None


def _symbolic_comparisons(text):
    cleaned = _normalize(_QUOTED_LIT.sub(" ", text).replace("`", ""), _SYMBOLIC_COMPARATORS)
    if not _SYMBOLIC_OP.search(cleaned):
        return []
    if " " in cleaned or "\t" in cleaned:
        cleaned = _CALL_SPACE.sub("", _MATH_SPACE.sub(r"\1", cleaned))
    items = []
    has_raw = False
    for match in _SYMBOLIC_OP.finditer(cleaned):
        op = match.group(0)
        if _PLAIN_NUMBER.match(cleaned, match.end()):
            has_raw = True
            continue
        rhs_raw = _scan_right_operand(cleaned, match.end())
        if not rhs_raw:
            continue
        has_raw = True
        rhs = rhs_raw.rstrip(".").casefold()
        canonical_date = _canonical_calendar_date(rhs)
        if canonical_date is not None:
            rhs = canonical_date
        elif _NUMERIC_TOKEN.match(rhs) and not _DATE.fullmatch(rhs):
            continue
        subj = _scan_left_operand(cleaned, match.start()).rstrip(".").casefold()
        is_call = bool(_CALL_OPERAND.fullmatch(rhs))
        items.append((subj, op, rhs, is_call))
    if not has_raw:
        return [(None, op, None, False) for op in _SYMBOLIC_OP.findall(cleaned)]
    return items


_FLIP_OP = {">=": "<=", "<=": ">=", ">": "<", "<": ">"}


def _ascii_operand_matches(expected, actual):
    if not actual:
        return False
    lead = _ASCII_OPERAND.match(actual)
    if not lead or lead.group(0) != expected:
        return False
    rest = actual[lead.end() :]
    return not rest or bool(_NON_ASCII_SUFFIX.fullmatch(rest))


def _non_ascii_operand_matches(expected, actual):
    if not actual:
        return False
    if _NON_ASCII_MATH.search(expected) or _NON_ASCII_MATH.search(actual):
        return expected == actual
    if _DIGITS.findall(expected) != _DIGITS.findall(actual):
        return False
    return expected in actual or actual in expected


def _build_ac(entries_by_key):
    children = [{}]
    out = [[]]
    fail = [0]
    dict_link = [0]
    for key, entries in entries_by_key.items():
        state = 0
        for ch in key:
            nxt = children[state].get(ch)
            if nxt is None:
                nxt = len(children)
                children[state][ch] = nxt
                children.append({})
                out.append([])
                fail.append(0)
                dict_link.append(0)
            state = nxt
        out[state].append((len(key), entries))
    queue = deque()
    for nxt in children[0].values():
        queue.append(nxt)
    while queue:
        state = queue.popleft()
        for ch, nxt in children[state].items():
            queue.append(nxt)
            f = fail[state]
            while f and ch not in children[f]:
                f = fail[f]
            fail[nxt] = children[f].get(ch, 0)
            dict_link[nxt] = fail[nxt] if out[fail[nxt]] else dict_link[fail[nxt]]
    return children, out, fail, dict_link


def _ac_substring_buckets(automaton, text):
    children, out, fail, dict_link = automaton
    matched = []
    state = 0
    for ch in text:
        while state and ch not in children[state]:
            state = fail[state]
        state = children[state].get(ch, 0)
        node = state if out[state] else dict_link[state]
        while node:
            matched.extend(out[node])
            node = dict_link[node]
    if len(matched) > 1:
        matched.sort(key=lambda item: item[0], reverse=True)
    return [entries for _, entries in matched]


class _OperandIndex:
    """Narrow one side of a comparison before checking both actual operands."""

    def __init__(self):
        self.exact = {}
        self.ascii = {}
        self.grouped = {}
        self.substring = {}

    def add(self, op, value, pair):
        if not value:
            return
        self.exact.setdefault((op, value), []).append(pair)
        if lead := _ASCII_OPERAND.match(value):
            self.ascii.setdefault((op, lead[0]), []).append(pair)
        signature = op, tuple(_DIGITS.findall(value))
        self.grouped.setdefault(signature, {}).setdefault(value, []).append(pair)

    def buckets(self, op, value):
        if value.isascii():
            return [self.ascii.get((op, value), ())]
        if _NON_ASCII_MATH.search(value):
            return [self.exact.get((op, value), ())]
        signature = op, tuple(_DIGITS.findall(value))
        group = self.grouped.get(signature, {})
        if len(group) <= 1:
            return list(group.values())

        # A longer match must contain every gram. A shorter one must occur inside value.
        width = min(3, len(value))
        key = signature, width
        if key not in self.substring:
            grams = {}
            for token, pairs in group.items():
                for gram in _grams(token, width):
                    grams.setdefault(gram, []).extend(pairs)
            self.substring[key] = grams, _build_ac(group)
        grams, automaton = self.substring[key]
        rarest = min((grams.get(g, ()) for g in _grams(value, width)), key=len)
        return [rarest, *_ac_substring_buckets(automaton, value)]


def _grams(value, width):
    return {value[i : i + width] for i in range(len(value) - width + 1)}


def _operand_matcher(value):
    if value and not value.isascii():
        return _non_ascii_operand_matches
    if value and _ASCII_OPERAND.fullmatch(value):
        return _ascii_operand_matches
    return None


def _same_operand(expected, actual):
    if expected == actual:
        return True
    match = _operand_matcher(expected)
    return match is not None and match(expected, actual)


def _symbolic_preserved(orig_items, cand_items, cand_numeric_ops=(), orig_dates=()):
    if not orig_items:
        return True
    original = dict.fromkeys(orig_items)
    candidates = dict.fromkeys((s, op, r) for s, op, r, _ in cand_items)
    direct_ops = {op for _, op, _ in candidates} | set(cand_numeric_ops)
    if any(not s and not r and op not in direct_ops for s, op, r, _ in original):
        return False
    expanded = candidates.copy()
    expanded.update(
        ((r, _FLIP_OP[op], s), None) for s, op, r in candidates if s and r and op in _FLIP_OP
    )
    unmatched = [item for item in original if (item[0] or item[2]) and item[:3] not in expanded]
    if not unmatched:
        return True
    # Aligned comparisons need no reverse index if every pair already has a witness.
    if len(original) == len(candidates) and all(
        op == other and _same_operand(s, a) and _same_operand(r, b)
        for (s, op, r, _), (a, other, b) in zip(original, candidates, strict=True)
    ):
        return True

    orig_ops = {op for _, op, _, _ in original}
    orig_date_set = set(orig_dates)
    unknown_date = orig_date_set and any(
        _DATE.fullmatch(r or "") and r not in orig_date_set for _, _, r in candidates
    )
    translated = set()
    date_ops = set()
    for s, op, r in candidates:
        if s and r and not _ASCII_OPERAND.match(s):
            if not _ASCII_OPERAND.match(r):
                translated.add(op)
            elif _DATE.fullmatch(r) and r in orig_date_set:
                date_ops.add(op)

    subjects, values = _OperandIndex(), _OperandIndex()
    by_op = {}
    needed = {item[1] for item in unmatched}
    for s, op, r in expanded:
        if op not in needed:
            continue
        pair = (s, r)
        by_op.setdefault(op, []).append(pair)
        subjects.add(op, s, pair)
        values.add(op, r, pair)
    for subj, op, rhs, rhs_is_call in unmatched:
        if op not in by_op and op not in direct_ops:
            return False
        left, right = _operand_matcher(subj), _operand_matcher(rhs)
        if not left and not right:
            continue
        if left is _ascii_operand_matches and right is _ascii_operand_matches:
            opposite = _FLIP_OP.get(op)
            if (
                not unknown_date
                and (opposite in orig_ops or opposite not in translated | date_ops)
                and (op in translated or (rhs_is_call and op in date_ops))
            ):
                continue

        plans = [
            index.buckets(op, operand)
            for index, operand, matcher in ((subjects, subj, left), (values, rhs, right))
            if matcher and (operand.isascii() or len(operand) >= 2)
        ]
        buckets = min(plans, key=lambda p: sum(map(len, p)), default=[by_op.get(op, ())])
        if not any(
            (not left or left(subj, s)) and (not right or right(rhs, r))
            for bucket in buckets
            for s, r in bucket
        ):
            return False
    return True


def _contains_term(term, text):
    if not term:
        return False
    if term.isascii():
        return bool(re.search(rf"(?<![a-z0-9_]){re.escape(term)}(?![a-z0-9_])", text, re.I))
    return term.casefold() in text.casefold()


def _clean_phrase(text):
    return _PHRASE_PUNCT.sub("", text).casefold()


def _reference_preserved(original, literal, text, *, line_start):
    src = literal or original
    links = _extract_md_links(src)
    visible_src = project_markdown(src, line_start=line_start and original.startswith(src))
    src_nums = extract_numeric_facts(visible_src)
    if src_nums and not src_nums <= extract_numeric_facts(project_markdown(text)):
        return False
    if not links and src != original:
        links = _extract_md_links(original)
    if not links:
        cleaned = _PHRASE_PUNCT.sub(" ", _REF_INTRO.sub(" ", src)).strip()
        if not cleaned:
            return bool(text.strip())
        if cleaned.isascii() and (codes := _CODE_TOKEN.findall(cleaned)):
            return all(_contains_term(code, text) for code in codes)
        return _contains_term(_clean_phrase(cleaned), _clean_phrase(text))

    # Explicit targets take precedence over paths, filenames and prose labels.
    linked = [(label.strip(), url.strip()) for label, url in links]
    if candidates := _extract_md_links(text):
        urls, by_label = set(), {}
        for label, url in candidates:
            urls.add(url.strip())
            by_label.setdefault(label.strip(), set()).add(url.strip())
        return all(url in by_label.get(label, urls) for label, url in linked)

    stripped = _REF_INTRO.sub(" ", text)
    tokens = _REF_TOKEN_SEP.split(stripped)
    paths = {_LEADING_DOT_SLASH.sub("", tok) for tok in tokens if "/" in tok and tok.strip("/")}
    if paths:
        return all(_LEADING_DOT_SLASH.sub("", url) in paths for _, url in linked)
    files = {tok.rsplit("/", 1)[-1] for tok in tokens if _FILE_TOKEN.fullmatch(tok)}
    if files:
        return all(url.rsplit("/", 1)[-1].strip() in files for _, url in linked)

    lowered = text.casefold()

    def named(term):
        return (
            term
            and term.casefold() in lowered
            and (not term.isascii() or _contains_term(term, text))
        )

    check_words = False
    for label, url in linked:
        stem = url.rsplit("/", 1)[-1].strip().rsplit(".", 1)[0].strip()
        if not named(stem):
            if not named(label):
                return False
            check_words = True
    if not check_words:
        return True
    original_words = {tok.casefold() for tok in _PHRASE_PUNCT.split(original)}
    original_clean = _clean_phrase(original)
    return all(
        len(word) < 2 or word in original_words or word in original_clean
        for word in map(str.casefold, _PHRASE_PUNCT.split(stripped))
    )


_ALPHANUM_CODE_LITERAL = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9_./-]+$")


def _alphanumeric_code_literal(literal: str) -> str | None:
    stripped = literal.strip()
    if len(stripped) >= 2 and stripped[0] == stripped[-1] and stripped[0] in {"'", '"', "`"}:
        stripped = stripped[1:-1].strip()
    if not stripped or _DATE.fullmatch(stripped) or extract_calendar_dates(stripped):
        return None
    if _ALPHANUM_CODE_LITERAL.fullmatch(stripped):
        return stripped
    return None


def _contains_code_literal(code: str, text: str) -> bool:
    if not code:
        return False
    return bool(
        re.search(
            rf"(?<![A-Za-z0-9_])(?<![A-Za-z0-9_][.-]){re.escape(code)}(?![A-Za-z0-9_]|[.-][A-Za-z0-9_])",
            text,
            re.I,
        )
    )


_QUALIFIED_OPERAND = re.compile(
    r"(?:仅限|排除|剔除|不含|非|\b(?:only|exclude|except)\s+)([^\W\d_]+)"
    r"|(?<![^\W\d_])([^\W\d_]+?)(?:除外|以外)",
    re.I,
)


def _constraint_operands(text):
    return {(before or after).casefold() for before, after in _QUALIFIED_OPERAND.findall(text)}


def _constraint_text(claims, excluded, visible_source, original):
    values = []
    for claim in claims:
        if (
            not excluded
            and claim.statement_type == "definition"
            and any(
                not _contains_term(_normalize(condition).strip(), original)
                for condition in claim.conditions
            )
        ):
            # An invented condition containing the literal is not direct evidence.
            continue
        values.extend(claim.exceptions if excluded else claim.conditions)
        if claim.statement_type in {"exception", "boundary", "filter", "enum"}:
            values.append(claim.assertion)
        values.extend(f for f in claim.filters if f in visible_source)
    return _normalize("\n".join(values))


def _definition_condition_consequence_preserved(claim, *, original, literal) -> bool:
    if claim.statement_type != "definition" or not claim.conditions:
        return False
    source = _obligation_clause(original, literal)
    assertion = _obligation_clause(_normalize(claim.assertion), literal)
    if not source or not assertion or _NEGATIVE.search(source):
        return False
    # Require the complete relationship, including any operators and time markers.
    if source != assertion:
        return False
    antecedent, found, _ = source.partition(literal)
    conditions = [_normalize(c).strip() for c in claim.conditions]
    return bool(found) and all(_contains_term(c, antecedent) for c in conditions)


_START = re.compile(
    r"(?:自|从)\s*\d{4}[/-]\d{1,2}[/-]\d{1,2}|起|开始|生效|\b(?:since|from|starting)\b", re.I
)
_END = re.compile(r"截至|截止|至.*止|\b(?:until|through|before|effective\s+to)\b", re.I)
_HISTORICAL = re.compile(r"历史|曾经|已下线|\b(?:historical|formerly|previously)\b", re.I)
_CURRENT = re.compile(r"当前|现行|目前|\b(?:current(?:ly)?|now)\b", re.I)
_YEAR_BOUND = re.compile(
    r"(?:(截至|截止[至到]?|[<>]=?)[ \t]*)?(?<![A-Za-z0-9_.])(\d{4})(?!\d|[/-]\d)"
    r"(?:[ \t]*(年))?"
    r"(?:[ \t]*(之前|以前|之后|以后|以来|起|[前后](?![ \t]*[\d一二三四五六七八九十半期端续])))?"
)


def _year_bounds(text, *, allow_short=False):
    bounds = {}
    for prefix, year, unit, suffix in _YEAR_BOUND.findall(text):
        sides = bounds.setdefault(year, set())
        if prefix and (unit or prefix.startswith("截")):
            sides.add("后" if prefix.startswith(">") else "前")
        # A bare 前 or 后 can abbreviate a known boundary, but cannot establish one.
        if len(suffix) > 1 or (unit and suffix and (allow_short or suffix == "起")):
            sides.add("前" if suffix.endswith("前") else "后")
    return bounds


def _year_bounds_preserved(original, literal, text):
    source = _year_bounds(original)
    if not any(source.values()):
        return True
    linked = _year_bounds(literal)
    years = source.keys() & linked.keys()
    if not years and extract_calendar_dates(literal):
        return True
    actual = _year_bounds(text, allow_short=True)
    # A shared line can bind separate obligations to opposite sides of the same year.
    return all(
        (linked.get(y) or source[y]) <= actual.get(y, set()) <= source[y]
        for y in years or source
        if source[y]
    )


def _normalize_interval(interval):
    start, end = interval
    return (
        (_canonical_calendar_date(start) or start) if isinstance(start, str) else start,
        (_canonical_calendar_date(end) or end) if isinstance(end, str) else end,
    )


def claim_intervals(claims):
    intervals = {_normalize_interval(c.interval) for c in claims}
    for c in claims:
        if c.statement_type == "boundary":
            dates = extract_calendar_date_list(c.assertion)
            if len(dates) == 2:
                intervals.add(tuple(dates))
    return intervals


def _period_preserved(original, claims, text):
    for before, after in ((_HISTORICAL, _CURRENT), (_CURRENT, _HISTORICAL)):
        if (
            before.search(original)
            and not after.search(original)
            and after.search(text)
            and not before.search(text)
        ):
            return False
    dates = extract_calendar_date_list(original)
    if len(dates) == 2:
        return tuple(dates) in claim_intervals(claims)
    if len(dates) != 1:
        return not dates or set(dates) <= set(extract_calendar_date_list(text))
    date = dates[0]
    for i, marker in enumerate((_START, _END)):
        if marker.search(original):
            return any(
                _normalize_interval(c.interval)[i] == date
                or (
                    c.statement_type == "boundary"
                    and date in extract_calendar_date_list(c.assertion)
                    and marker.search(c.assertion)
                )
                for c in claims
            )
    return any(
        date in _normalize_interval(c.interval)
        or (c.statement_type == "boundary" and date in extract_calendar_date_list(c.assertion))
        for c in claims
    )


def _comparison_subjects(text, covered=None):
    """Index each comparison's preceding token, without crossing a claim boundary."""
    subjects = {}
    for subject, op, value, unit in _SUBJECT_COMPARISON.findall(text):
        fact = op, Decimal(value), unit
        name = subject.casefold()
        if covered is None or name not in covered.get(fact, ()):
            subjects.setdefault(fact, set()).add(name)
    return subjects


def _overlap(before, after):
    return any(a in b or b in a for a in before for b in after)


def _covers(before, after):
    return all(any(a in b or b in a for a in after) for b in before - after)


def _comparisons_preserved(
    original, literal, numbers, text, *, single_claim=True, combined_text="", facts=_facts
):
    if not literal and text == original and (not combined_text or combined_text == original):
        return True
    orig_facts = facts(original)[0]
    if not orig_facts:
        return True
    expected = facts(literal)[0]
    cand_facts = facts(text)[0]
    if not expected and not _alphanumeric_code_literal(literal):
        candidates = {fact for fact in orig_facts if not numbers or fact[1:] in numbers}
        if len(candidates) == 1 or (single_claim and not literal and candidates):
            expected = candidates
    if not expected <= cand_facts <= orig_facts:
        return False
    if not literal and combined_text and not orig_facts <= facts(combined_text)[0]:
        return False
    check_facts = expected or cand_facts
    if not check_facts:
        return True
    local = _comparison_subjects(literal) if literal else {}
    candidate = _comparison_subjects(text)
    # Only a single claim with no literal requires every original subject.
    # Exact matches already satisfy this requirement, leaving substring checks.
    covered = candidate if not literal and single_claim else None
    source = candidate if text == original else _comparison_subjects(original, covered)
    combined = None
    for fact in check_facts:
        before = local.get(fact) or source.get(fact)
        after = candidate.get(fact)
        if not before or not after:
            continue
        if not literal and single_claim and len(before) > 1:
            if not _covers(before, after):
                return False
        elif before.isdisjoint(after) and not _overlap(before, after):
            return False
        if not literal and not single_claim and combined_text and len(before) > 1:
            if combined is None:
                combined = _comparison_subjects(combined_text)
            after_all = combined.get(fact)
            if after_all and not _covers(before, after_all):
                return False
    return True


def _numeric_clause_key(clause):
    # Projection pads removed Markdown with spaces to preserve source offsets.
    clause = " ".join(clause.split())
    return re.sub(r"\s*([<>=]+)\s*", r"\1", clause)


def _numeric_clauses(text):
    # Keep row keys and comma-prefixed qualifiers with their predicate. Include quantities
    # omitted by extract_numeric_facts, such as dates, 10kg and 1e3.
    return [
        _numeric_clause_key(clause)
        for clause in _split_top_level_clauses(
            text, sentences=True, split_commas=False, split_cells=False
        )
        if _DIGITS.search(clause) or re.search(r"[<>=≠]", clause)
    ]


def _unpadded_projection(raw, visible):
    # The projection preserves offsets. Only close gaps made entirely of masked
    # inline syntax adjacent to non-ASCII letters. Keep real spaces and digits.
    def gap(match):
        start, end = match.span()
        masked = raw[start:end]
        adjacent = visible[start - 1] + visible[end]
        if (
            any(ch.isalpha() and not ch.isascii() for ch in adjacent)
            and masked.startswith(("[", "](", "*", "_", "~"))
            and not any(ch.isspace() for ch in masked)
        ):
            return ""
        return match[0]

    return re.sub(r"(?<=\w) +(?=\w)", gap, visible)


def _sibling_preserves_numeric_fact(
    facts, *, original, local_clause, linked_claims, related_claims, raw, visible
) -> bool:
    if _DIGITS.search(local_clause):
        return False
    owners = [
        clause for clause in _numeric_clauses(original) if facts & extract_numeric_facts(clause)
    ]
    if len(owners) != 1:
        return False
    owner = owners[0]
    tokens = list(_NUMBER.finditer(owner))
    if len(tokens) != len(facts) or len({Decimal(m[1]) for m in tokens}) != len(tokens):
        return False
    # Multiple facts qualify only as one intact, ordered sequence. Never use
    # Markdown gap removal to join or rearrange its tokens.
    sequence = len(facts) > 1
    if sequence and any(
        not owner[left.end(1):right.start()].isspace()
        for left, right in pairwise(tokens)
    ):
        return False
    alternate = None
    if not sequence and raw != visible and original == _normalize(visible):
        compact = _normalize(_unpadded_projection(raw, visible))
        projected = [c for c in _numeric_clauses(compact) if facts == extract_numeric_facts(c)]
        if len(projected) == 1:
            alternate = projected[0]
    # A standalone value (including a separate table cell) has no subject.
    subject = owner[: _DIGITS.search(owner).start()].strip()
    if not re.search(r"[^\W\d_]", subject):
        return False
    dates = extract_calendar_dates(owner)
    linked_identities = {
        _normalize(name).strip().casefold()
        for c in linked_claims
        for name in (c.object_name, c.target)
        if name and name.strip()
    }
    for claim in related_claims:
        if claim in linked_claims or claim.statement_type in {
            "skip",
            "reference",
            "scenario",
            "process",
            "exception",
        }:
            continue
        obj = _normalize(claim.object_name).strip()
        tgt = _normalize(claim.target).strip()
        if obj and not _contains_term(obj, subject):
            if not linked_identities or obj.casefold() not in linked_identities:
                continue
            if tgt and _contains_term(tgt, subject) and obj.casefold() != tgt.casefold():
                continue
        if claim.unit and "unit" not in claim.defaulted_fields:
            units = {unit for _, unit in facts}
            if units != {claim.unit} and (
                units != {""} or not re.search(rf"\d[ \t]+{re.escape(claim.unit)}(?!\w)", owner)
            ):
                continue
        if not extract_calendar_dates(claim.text) <= dates or any(
            marker.search(claim.text) and not marker.search(owner)
            for marker in (_START, _END, _HISTORICAL, _CURRENT)
        ):
            continue
        text = _normalize(claim.assertion)
        if (
            extract_numeric_facts(text) != facts
            or _NEGATIVE.search(text)
            or claim.exceptions
            or any(_NEGATIVE.search(_normalize(c)) for c in claim.conditions)
        ):
            continue
        # Match subject, operator and unit together. A second occurrence of
        # the same number can assert a different relationship.
        if _numeric_clauses(text) not in ([owner], [alternate]):
            continue
        if any(
            _numeric_clauses(_normalize(field))
            for field in (
                *claim.conditions,
                *claim.exceptions,
                *claim.filters,
                claim.formula,
                claim.scope,
            )
        ):
            continue
        if (
            _comparisons_preserved(owner, "", facts, text)
            and _period_preserved(owner, [claim], text)
            and _year_bounds_preserved(owner, "", text)
            and not _positive_clause_inverted(owner, "", text, [claim])
        ):
            return True
    return False


def _mentions(term, cleaned, text, compact):
    return _contains_term(term, text) if term.isascii() else cleaned in compact


def _exception_steals_phrase(claim, original, phrases, symbols, dates):
    affirmative = _claim_affirmative(claim)
    compact, positive = _clean_phrase(original), _clean_phrase(affirmative)
    for exc in claim.exceptions:
        # A negated repetition is allowed only if the statement also affirms it.
        body = _EXCLUSION_MARKER.sub(" ", exc).strip()
        clean = _clean_phrase(exc)
        for phrase, normalized in phrases:
            if _contains_term(normalized, clean) or _contains_term(phrase, exc):
                affirmed = _contains_term(normalized, positive) or _contains_term(
                    phrase, affirmative
                )
                if not affirmed or not _PREDICATE_NEGATOR.search(body):
                    return True

        if symbols and _symbolic_preserved(symbols, _symbolic_comparisons(exc), orig_dates=dates):
            return True
        condition = _EXC_COND_SUFFIX.sub("", _PHRASE_PUNCT.sub(" ", body).strip()).strip()
        condition = _EXC_COND_PREFIX.sub("", condition).strip()
        for variant in (exc.strip(), _normalize(exc).strip(), body, condition):
            cleaned = _clean_phrase(variant)
            if not cleaned or cleaned in _SINGLE_CHAR_PARTICLES:
                continue
            if len(cleaned) == 1 and variant.isascii() and not cleaned.isalnum():
                continue
            if _mentions(variant, cleaned, original, compact):
                return True

        stripped = _NEGATIVE.sub(" ", exc).strip()
        clean = _clean_phrase(stripped)
        minimum = 1 if stripped.isascii() and re.fullmatch(r"[a-z0-9]+", clean) else 2
        if len(clean) >= minimum and _mentions(stripped, clean, original, compact):
            if not _mentions(stripped, clean, affirmative, positive):
                return True
    return False


def _embedded_negative(clause):
    return clause and _NEGATIVE.search(clause) and (
        clause.endswith("时") or re.match(r"^(?:必须|须|应当|应|must\b)", clause, re.I)
    )


def _embedded_negative_preserved(original, literal, clause, claim):
    # Preserve the governing sentence, including the other side of the condition.
    sentences = _split_top_level_clauses(original, sentences=True, split_commas=False)
    sentence = next((s for s in sentences if clause in s), None)
    assertion = _normalize(claim.assertion)
    if not sentence or assertion.count(literal) != 1 or sentence not in _split_top_level_clauses(
        assertion, sentences=True, split_commas=False
    ):
        return False
    parts = _split_top_level_clauses(sentence, sentences=True)
    conditions = {_normalize(c).strip() for c in claim.conditions}
    exceptions = {_normalize(e).strip() for e in claim.exceptions}
    if clause not in parts:
        return False
    boundary = parts.index(clause)
    if clause.endswith("时"):
        boundary += 1
    return conditions == set(parts[:boundary]) and exceptions <= set(parts[boundary:])


def _affirmed_positive_clause(original, literal, linked_claims, pos_clauses) -> bool:
    clause = _obligation_clause(original, literal)
    if not clause or not _NEGATIVE.search(original):
        return False
    embedded = bool(_NEGATIVE.search(clause))
    if embedded and not (
        _embedded_negative(clause) and _NEGATIVE.search(literal)
        and all(_embedded_negative_preserved(original, literal, clause, c) for c in linked_claims)
    ):
        return False
    protected = pos_clauses if embedded else (literal, *pos_clauses)
    phrases = [(phrase, _clean_phrase(phrase)) for phrase in protected]
    positive = "\n".join(pos_clauses)
    symbols = _symbolic_comparisons(positive)
    dates = extract_calendar_date_list(positive)
    affirmed = embedded
    for claim in linked_claims:
        if not embedded and any(
            _contains_term(literal, _normalize(exc)) for exc in claim.exceptions
        ):
            return False
        if _exception_steals_phrase(claim, positive, phrases, symbols, dates):
            return False
        # Punctuation immediately after a negator cannot end its scope.
        affirmative = _normalize(_claim_affirmative(claim))
        affirmative = re.sub(
            rf"({_NEGATIVE.pattern})(?:\s+longer)?[ \t,，;；。.!！？?—:：-]+",
            r"\1 ",
            affirmative,
            flags=re.I,
        )
        for part in _split_top_level_clauses(affirmative, sentences=True):
            if _NEGATIVE.search(part) and any(
                _contains_term(phrase, part) or clean and clean in _clean_phrase(part)
                for phrase, clean in phrases
            ):
                return False
        assertion = _obligation_clause(_normalize(claim.assertion), literal)
        if assertion and not _NEGATIVE.search(assertion):
            affirmed = True
    return affirmed


_FALLBACK = re.compile(
    r"(?:当|若|如果)?(?:上述|以上)?条件(?:不成立|未满足|不满足|未命中)时?[,，\s]*"
    r"(?:取值为|取值|取|为|返回)\s*(.+?)\s*[。.]?"
    r"|(?:if|when) (?:the )?condition (?:fails|is false|is not met),? "
    r"(?:return|use|take) (.+?)[.]?",
    re.I,
)
_CONDITIONAL = re.compile(
    r"(?:(?:如果|若|当|在)(.+?)(?:则|时|情况下|[,，])|(.+?)时(?=[,，\s]|则)"
    r"|(?:if|when) (.+?)(?:,| then ))"
    r"[,，\s]*(.+)",
    re.I,
)


def _sql_expression(value):
    try:
        (tree,) = sqlglot.parse(value, read="doris")
        return tree
    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
        return None


def _case_repetitions(original, claim):
    if not claim.formula or not re.search(r"\bcase\b", original, re.I):
        return set()
    tree = _sql_expression(original)
    if tree is None or tree != _sql_expression(claim.formula):
        return set()
    cases = list(tree.find_all(exp.Case))
    if len(cases) != 1 or not cases[0].args.get("default"):
        return set()
    if re.search(r"\bcase\b", claim.assertion, re.I):
        assertion = _sql_expression(claim.assertion)
        if assertion is None or list(assertion.find_all(exp.Case)) != cases:
            return set()
    return {
        text
        for text in set(claim.conditions).intersection(claim.exceptions)
        if (match := _FALLBACK.fullmatch(text.strip()))
        and _sql_expression(match[1] or match[2]) == cases[0].args["default"]
    }


def _alternatives(text):
    for sentence in _split_top_level_clauses(text, sentences=True, split_commas=False):
        if _NEGATIVE.search(sentence):
            continue
        # Retain any leading applicability qualifier when matching the assertion.
        for part in re.split(r"(?<=[,，])\s*(?=(?:如果|若|当|if |when ))", sentence, flags=re.I):
            clause = part.strip(" ,，")
            if match := _CONDITIONAL.fullmatch(clause):
                if match[2] and not _time_branch(clause):
                    continue
                yield clause, sentence, (match[1] or match[2] or match[3]).strip(), match[4].strip()


class _PairProof(Enum):
    UNRELATED = auto()
    INVALID = auto()
    PRESERVED = auto()


def _time_branch(branch):
    parts = _split_top_level_clauses(
        branch, sentences=True, split_commas=False, extra_separators="时"
    )
    if len(parts) != 2 or not branch.startswith(parts[0] + "时"):
        return None
    trigger = parts[0] + "时"
    if trigger.startswith(("必须", "应当", "不得")) or re.search(
        r"[准按及随同暂临实定历耗平]时$", trigger
    ):
        return None
    result = parts[1].strip(" ,，")
    if not result or branch[len(trigger):].strip(" ,，") != result:
        return None
    return trigger, result


def _paired_alternative(original, claim):
    """Prove two adjacent trigger/result branches even without a comma after the trigger."""
    branches = _split_top_level_clauses(original, sentences=True, split_commas=False)
    if len(branches) != 2 or _NEGATIVE.search(original):
        return _PairProof.UNRELATED
    first, second = map(_time_branch, branches)
    if not first or not second:
        return _PairProof.UNRELATED
    # Without punctuation require a conditional lead or an explicit contrast
    # between the general case and the restricted alternative.
    if not second[0].startswith("仅") and not all(
        trigger.startswith(("当", "若", "如果", "在", "条件"))
        or branch[len(trigger):].lstrip().startswith(("，", ",", "则"))
        for branch, (trigger, _) in zip(branches, (first, second), strict=True)
    ):
        return _PairProof.UNRELATED
    triggers = {first[0], second[0]}
    conditions = {_normalize(c).strip() for c in claim.conditions}
    if (
        len(triggers) == 2 and first[1] != second[1]
        and second[0] in conditions
        and conditions <= triggers
        and branches == _split_top_level_clauses(
            _normalize(claim.assertion), sentences=True, split_commas=False
        )
        and [_normalize(e).strip(" 。.") for e in claim.exceptions] == branches[1:]
    ):
        return _PairProof.PRESERVED
    return _PairProof.INVALID


def _polarity_view(original, claim):
    if not claim.exceptions or claim.statement_type == "exception":
        return claim
    pair = _paired_alternative(original, claim)
    if pair is _PairProof.INVALID:
        return None
    if pair is _PairProof.PRESERVED:
        return replace(claim, exceptions=())
    repeated = _case_repetitions(original, claim)
    # Exact whole-clause agreement keeps both sides of the conditional and any
    # scope qualifier. A predicate alone is never a redundant alternative.
    alternatives = {
        clause
        for clause, *_ in set(_alternatives(original)).intersection(
            _alternatives(_normalize(claim.assertion))
        )
    }
    return replace(
        claim,
        conditions=tuple(c for c in claim.conditions if c not in repeated),
        exceptions=tuple(
            e
            for e in claim.exceptions
            if e not in repeated and _normalize(e).strip(" 。.") not in alternatives
        ),
    )


def _positive_clause_inverted(original, literal, statements, linked_claims):
    if any(c.exceptions for c in linked_claims):
        linked_claims = [_polarity_view(original, c) for c in linked_claims]
        if None in linked_claims:
            return True
        statements = _normalize(_claims_affirmative(linked_claims))
    positive_only = not _NEGATIVE.search(original)
    if positive_only:
        if statements != original and _NEGATIVE.search(statements):
            return True
        if any(c.statement_type != "exception" and not c.exceptions for c in linked_claims):
            return False

    clauses = _split_top_level_clauses(original, sentences=True)
    pos_clauses, neg_clauses = [], []
    if positive_only:
        pos_clauses = clauses or [original]
    else:
        for clause in clauses:
            (neg_clauses if _NEGATIVE.search(clause) else pos_clauses).append(clause)
    only_exceptions = all(c.statement_type == "exception" for c in linked_claims)
    embedded = not positive_only and _embedded_negative(_obligation_clause(original, literal))
    if not pos_clauses and not embedded:
        return False
    if (only_exceptions or embedded) and (
        positive_only
        or not _affirmed_positive_clause(original, literal, linked_claims, pos_clauses)
    ):
        return True

    positive_facts = {}
    for clause in pos_clauses:
        subjects = _comparison_subjects(clause)
        for fact in _facts(clause)[0]:
            positive_facts.setdefault(fact, []).append(subjects.get(fact))
    neg_ops = set().union(*(_constraint_operands(c) for c in neg_clauses))
    pos_ops = set().union(*(_constraint_operands(c) for c in pos_clauses)) - neg_ops

    def hits_positive(clause_text):
        if positive_facts and (common := _facts(clause_text)[0] & positive_facts.keys()):
            subjects = _comparison_subjects(clause_text)
            for fact in common:
                after = subjects.get(fact)
                if not after or any(
                    not before or _overlap(before, after) for before in positive_facts[fact]
                ):
                    return True
        if pos_ops:
            if _overlap(pos_ops, _constraint_operands(clause_text) - neg_ops):
                return True
            if positive_only and any(_contains_term(op, clause_text) for op in pos_ops):
                return True
        return False

    if positive_only:
        phrases = {
            (phrase.strip(), clean)
            for phrase in (*pos_clauses, literal or "")
            if len(clean := _clean_phrase(phrase)) >= 2
        }
        symbols = _symbolic_comparisons(original)
        dates = extract_calendar_date_list(original)
    else:
        for clause in _split_top_level_clauses(statements, sentences=True):
            if _NEGATIVE.search(clause) and hits_positive(clause):
                return True

    if only_exceptions:
        return any(hits_positive(_normalize(exc)) for c in linked_claims for exc in c.exceptions)

    for claim in linked_claims:
        if positive_only and claim.statement_type == "exception":
            continue
        if not claim.exceptions:
            return False
        if positive_only and any(
            predicate == other_predicate or result == other_result or clause in exc
            for clause, _, predicate, result in _alternatives(original)
            for exc in claim.exceptions
            for _, _, other_predicate, other_result in _alternatives(_NEGATIVE.sub("", exc))
        ):
            continue
        if positive_only and _exception_steals_phrase(claim, original, phrases, symbols, dates):
            continue
        if any(_matches_positive_condition(c, claim.conditions) for c in pos_clauses):
            return False
        if not any(hits_positive(_normalize(exc)) for exc in claim.exceptions):
            return False
    return True


def _matches_positive_condition(original, conditions):
    if not conditions:
        return False
    operands = _constraint_operands(original)
    values = extract_numeric_facts(original)
    for condition in conditions:
        candidate = _normalize(condition)
        if candidate and candidate in original:
            return True
        if operands & _constraint_operands(candidate):
            return True
        if (
            values
            and values <= extract_numeric_facts(candidate)
            and _comparisons_preserved(original, "", values, candidate)
        ):
            return True
    return False


def _backtick_calls(text: str) -> set[str]:
    return {m.group(1).casefold() for m in re.finditer(r"`([^`]+)`\s*\(", text)}


def _filter_call_preserved(original, linked):
    calls = _extract_calls(original)
    if not calls:
        return False
    # Locate the complete predicate even if the evidence also contains a
    # separate table cell or sentence describing the filter.
    clauses = [
        (part.strip(), _extract_calls(part))
        for part in _split_top_level_clauses(original, sentences=True)
    ]
    has_ascii_call = any(name.isascii() for _, name, _ in calls)
    annotations = set(_sql_annotations(original)) - calls if has_ascii_call else set()
    annotation_clauses = {
        part
        for part, found in clauses
        if found and found <= annotations and found.isdisjoint(calls)
    }
    spans = [part for part, found in clauses if calls <= found]
    if len(spans) != 1:
        return False
    expected = _sql_expression(spans[0])
    if annotation_clauses and expected is None:
        return False
    extra_predicates = []
    for part, _ in clauses:
        if part == spans[0] or part in annotation_clauses:
            continue
        expr = _sql_expression(part)
        if isinstance(expr, (exp.Predicate, exp.Connector, exp.Not)):
            extra_predicates.append(expr)
    orig_bt_calls = _backtick_calls(original)
    preserved = False
    for claim in linked:
        if claim.statement_type not in {"filter", "condition", "boundary"} or claim.formula:
            continue
        claim_fields = (*claim.filters, *claim.conditions, claim.assertion)
        claim_clauses = []
        for field in claim_fields:
            if not field:
                continue
            if _backtick_calls(field) - orig_bt_calls:
                return False
            if annotation_clauses and re.search(r"\|\|", field):
                return False
            field_annotations = set(_sql_annotations(field)) if annotation_clauses else set()
            for part in _split_top_level_clauses(field, sentences=True):
                stripped = part.strip()
                claim_clauses.append(stripped)
                part_calls = _extract_calls(part)
                if not part_calls:
                    continue
                if (
                    annotations
                    and part_calls <= annotations
                    and part_calls <= field_annotations
                    and stripped in annotation_clauses
                ):
                    continue
                if part != spans[0]:
                    actual = _sql_expression(part)
                    if expected is None or not (
                        expected == actual
                        or (
                            isinstance(expected, exp.Func)
                            and isinstance(actual, exp.Predicate)
                            and actual.this == expected
                            and part_calls == calls
                        )
                    ):
                        return False
                elif expected is None and annotation_clauses:
                    return False
                preserved = True
        if extra_predicates and preserved:
            seen_exprs = [
                expr
                for clause in claim_clauses
                if (expr := _sql_expression(clause)) is not None
            ]
            if not all(any(expr == req for expr in seen_exprs) for req in extra_predicates):
                return False
    return preserved


def _formula_preserved(original, literal, linked, related, tree, facts):
    if not any(c.formula for c in linked) and _filter_call_preserved(original, linked):
        return True
    if tree and tree[0] != "value":
        local = [parse_formula_ast(c.formula, allow_assignment=True) for c in linked if c.formula]
        if not local:
            return False
        if any(actual != tree for actual in local):
            component = parse_formula_ast(literal, allow_assignment=True)
            if not component or any(actual not in (tree, component) for actual in local):
                return False
            if not any(
                parse_formula_ast(c.formula, allow_assignment=True) == tree
                for c in related
                if c.formula
            ):
                return False
    else:
        combined = "\n".join(c.formula for c in related if c.formula)
        if facts(original)[1] and not facts(original)[1] <= facts(combined)[1]:
            return False
    formulas = "\n".join(c.formula for c in linked if c.formula)
    # A fragment beginning with a binary operator has no complete AST. The
    # call-only fallback must still require that operator in a linked formula.
    if not tree and (leading := re.match(r"\s*([*/×÷])", original)):
        operators = "*×" if leading[1] in "*×" else "/÷"
        if not any(op in formulas for op in operators):
            return False
    if not literal and (not tree or tree[0] == "value") and len(related) > len(linked):
        return bool(formulas)
    expected = literal if _extract_calls(literal) else original
    return facts(expected)[1] <= facts(formulas)[1]


def _source_comparisons(source, normalized, literal, literal_numbers, facts):
    """Bind a local operand or operator before falling back to its source clause."""
    local = _symbolic_comparisons(literal)
    if local:
        if all(not left and not right for left, _, right, _ in local):
            operators = {item[1] for item in local}
            return [item for item in _symbolic_comparisons(source) if item[1] in operators] or local
        return local
    if facts(literal)[0] or (
        literal_numbers
        and _PURE_NUM_LITERAL.fullmatch(literal.strip())
        and literal_numbers <= {(v, u) for _, v, u in facts(normalized)[0]}
    ):
        return []

    comparisons = _symbolic_comparisons(source)
    if not literal or not comparisons:
        return comparisons
    term = literal.strip().casefold()
    exact = [item for item in comparisons if term in (item[0], item[2])]
    if exact:
        return exact
    partial = [
        item
        for item in comparisons
        if any(value and (term in value or value in term) for value in (item[0], item[2]))
    ]
    return partial or [
        item
        for clause in _split_top_level_clauses(source)
        if term in clause.casefold()
        for item in _symbolic_comparisons(clause)
    ]


# The inventory represents measurement fields as facts, without separate wire kinds.
_FIELD_SEPARATOR = r"\s*(?:(?:is\b|of\b|为|[:：=])\s*)?"
_DECIMALS = r"(?:decimal(?:s|\s+places?)?\b|位小数)"
_GRAIN_VALUE = r"(?:(?:\d+|per)[ \t]+)?\w+(?:[.-]\w+)*"
_QUOTED_GRAIN = "|".join(
    f"{left}{_GRAIN_VALUE}{right}" for left, right in ("``", "''", '""', "“”", "‘’")
)
_MEASUREMENT = re.compile(
    rf"(?:\bprecision\b|精度){_FIELD_SEPARATOR}(?P<precision>\d+(?:\.\d+)?(?:\s*{_DECIMALS})?)"
    rf"|(?P<decimals>(?<![\w.])\d+\s*{_DECIMALS})"
    rf"|(?:\bgrain\b|粒度){_FIELD_SEPARATOR}"
    rf"(?:[^\W\d_A-Za-z]{{0,4}}[ \t]*(?P<quoted>{_QUOTED_GRAIN})"
    rf"|(?:[^\W\d_A-Za-z]{{1,4}}[ \t]+(?=[A-Za-z_]))?(?P<grain>{_GRAIN_VALUE}))",
    re.I,
)


def _owner_matches(claim, subject, claims, original):
    subj = _normalize(subject).casefold()
    obj = _normalize(claim.object_name or "").strip()
    tgt = _normalize(claim.target or "").strip()
    if not obj and not tgt:
        return False
    if obj and obj.casefold() == subj:
        return True
    if obj and obj.casefold() != subj:
        if _contains_term(obj, original) or any(
            _normalize(other.object_name or "").strip().casefold() == subj for other in claims
        ):
            return False
    return tgt.casefold() == subj


def _unit_evidence(clauses, name, literal, subject, original):
    # Check the whole span before selecting the requested value. Peer claims
    # are optional and cannot establish absence of competing measurements.
    assignments = []
    annotations = []
    for part in clauses:
        if ann := _UNIT_ANNOTATION.match(part):
            annotations.append(ann)
        elif assignment := re.fullmatch(r"(.+?)(?:为|[:：=]|\bis\b)\s*(.+)", part, re.I):
            assignments.append(assignment)
    matches = [part for part in clauses if _contains_term(literal, part)]
    if len(matches) != 1 or literal not in matches[0]:
        return False
    part = matches[0]
    if annotations:
        return (
            not assignments and len(annotations) == 1
            and annotations[0][0] == part
            and annotations[0]["subject"].casefold() == name
            and annotations[0]["unit"].strip() == literal
        )
    role = subject.casefold().removeprefix(name).strip().removeprefix("的").strip()
    if assignments:
        if len(assignments) != 1 or assignments[0][2].strip() != literal:
            return False
        label = assignments[0][1].casefold().strip()
        if _contains_term(name, part):
            if not label.startswith(name):
                return False
            label = label.removeprefix(name).strip().removeprefix("的").strip()
            return label in {"", role}
        if label != role or any(_contains_term(name, p) for p in clauses):
            return False
        sentences = _split_top_level_clauses(original, sentences=True, split_commas=False)
        sentence = next((s for s in sentences if part in s), "")
        sent_clauses = _split_top_level_clauses(sentence, sentences=True) if sentence else []
        if sent_clauses and sent_clauses[0] != part and not _contains_term(name, sent_clauses[0]):
            return False
        return True
    if "|" in original and part == literal:
        cells = original.strip().strip("|").split("|")
        if len(cells) != 2 or not cells[1].strip().startswith(literal):
            return False
        label = cells[0].strip().casefold()
        field = re.split(r"与|和|、|\band\b", label, maxsplit=1)[0].strip()
        return field in {role, name + role, name + "的" + role}
    return bool(re.fullmatch(rf"{re.escape(name)}\s*{re.escape(literal)}", part, re.I))


def _described_owner(original, subject, linked, related, literal):
    """Resolve a descriptive subject only with independent, local field evidence."""
    names = {
        name.strip().casefold()
        for c in (*linked, *related)
        for name in (c.object_name, c.target)
        if name and name.strip() and _contains_term(name.strip(), subject)
    }
    if len(names) != 1:
        return None
    name = names.pop()
    candidates = [
        c
        for c in linked
        if c.statement_type not in {"reference", "skip", "scenario", "process"}
        and (c.object_name or c.target).strip().casefold() == name
    ]
    if len(candidates) != len(linked):
        return None
    for other in related:
        identity = (other.object_name or other.target).strip()
        if identity.casefold() == name:
            if any(
                field not in other.defaulted_fields
                and getattr(other, field)
                and any(getattr(c, field) != getattr(other, field) for c in candidates)
                for field in ("unit", "grain")
            ):
                return None
        elif identity and _contains_term(identity, original):
            return None
    clauses = _split_top_level_clauses(original, sentences=True)
    if any(
        (ann := _UNIT_ANNOTATION.match(part)) and ann["subject"].casefold() != name
        for part in clauses
    ):
        return None
    named = _contains_term(name, original)
    # A frozen target can be implicit in a field row. Require the owning
    # assertion itself to preserve that evidence, including its qualifiers.
    if not named and any(
        c.target.strip().casefold() != name or _normalize(c.assertion).strip() != original.strip()
        for c in candidates
    ):
        return None
    grains = [m for m in _MEASUREMENT.finditer(original) if m["grain"] or m["quoted"]]
    if grains and _contains_term(_grain_value(grains[0]), literal):
        if len(grains) != 1:
            return None
        grain = grains[0]
        if any(
            c.grain != _grain_value(grain) or "grain" in c.defaulted_fields for c in candidates
        ):
            return None
    elif (
        not literal
        or any(c.unit != literal or "unit" in c.defaulted_fields for c in candidates)
        or not _unit_evidence(clauses, name, literal, subject, original)
    ):
        return None
    return name


def _grain_value(match):
    return match["grain"] or match["quoted"][1:-1]


def _measurement_owners(original, subject, claims, unit):
    if not subject and unit and len(claims) > 1:
        annotated = {
            match["subject"]
            for clause in _split_top_level_clauses(original, sentences=True)
            if (match := _UNIT_ANNOTATION.match(clause)) and match["unit"].strip() == unit
        }
        if len(annotated) == 1:
            subject = next(iter(annotated))
    if subject:
        return [c for c in claims if _owner_matches(c, subject, claims, original)]
    return [
        c
        for c in claims
        if not (c.object_name or c.target) or _contains_term(c.object_name or c.target, original)
    ] or claims


def _measurement_source(original, subject, claims):
    """Carry the current subject across qualifiers until a distinct peer subject starts."""
    if subject:
        subjects = {subject} if _contains_term(subject, original) else set()
    else:
        subjects = set()
        for c in claims:
            for candidate in (c.object_name, c.target, c.assertion):
                if candidate and _contains_term(candidate, original):
                    subjects.add(candidate)
                    break
    if not subjects:
        return original
    norm_subjects = {_normalize(s).casefold() for s in subjects}
    target_units = {_normalize(c.unit).casefold() for c in claims if c.unit}
    local = []
    peer = False
    clauses = _split_top_level_clauses(original, sentences=True)
    for clause in clauses:
        annotation = _UNIT_ANNOTATION.match(clause)
        if annotation:
            ann_subj = _normalize(annotation["subject"]).casefold()
            if ann_subj in norm_subjects:
                peer = False
            else:
                tail = clause[annotation.end() :].lstrip()
                ann_unit = _normalize(annotation["unit"]).casefold()
                if tail.startswith((":", "：")) or (
                    tail.startswith("=") and not tail.startswith("==")
                ):
                    # Labelled qualifier like `minimum (inclusive): 10` stays with current subject.
                    pass
                elif re.match(r"^(?:<=|>=|!=|<>|[<>≤≥≠])", tail):
                    # A comparison clause with the same unit (e.g. `limit (kg) >= 10`) is a
                    # qualifier; a distinct unit (e.g. `Volume (L) >= 10`) starts a peer subject.
                    if target_units and ann_unit not in target_units:
                        peer = True
                else:
                    peer = True
        elif any(_contains_term(s, clause) for s in subjects):
            peer = False
        if not peer:
            local.append(clause)
    if len(local) == len(clauses):
        return original
    return "; ".join(local)


def _grain_context_preserved(source, match, owners, subject):
    # Commas can separate an owner from its field or continue an operand list.
    prefix = re.split(r"[;；。|\n]|\.\s", source[:match.start()])[-1].strip()
    if subject and prefix:
        labels = [
            lbl
            for lbl in _split_top_level_clauses(prefix, sentences=True)
            if not _MEASUREMENT.fullmatch(lbl) and not _UNIT_ANNOTATION.fullmatch(lbl)
        ]
        if labels and not _contains_term(subject, labels[-1]):
            return False
    suffix = re.split(r"[;；。|\n]|\.(?:\s|$)", source[match.end():], maxsplit=1)[0]
    tail, *continuations = re.split(r"[,，]", suffix)
    if tail.strip() and (
        not re.fullmatch(r"[^\W\d_A-Za-z]+", tail.strip())
        or re.search(r"[、/或及和]|\b(?:or|and)\b", tail, re.I)
    ):
        return False
    for part in continuations:
        # A comma alone does not terminate a list. Only cross it for a
        # separately identifiable field, quantity, comparison or instruction.
        part = part.strip()
        if re.search(r"[、/或]|\bor\b", part, re.I) or not (
            _MEASUREMENT.match(part)
            or re.fullmatch(r"[^\W\d_]+\s+(?:[<>=]+\s*)?\d+(?:\.\d+)?", part)
            or re.fullmatch(r"[^\W\d_A-Za-z]*(?:必须|不得|应当|须)[^\W\d_A-Za-z]+", part)
        ):
            return False
    if _NEGATIVE.search(source[match.start():match.start(match.lastgroup)]):
        return False
    sentences = _split_top_level_clauses(source, sentences=True, split_commas=False)
    constraints = {
        part
        for part in sentences
        if not _MEASUREMENT.search(part) and not _UNIT_ANNOTATION.match(part) and part != subject
    }
    subclauses = {
        part: _split_top_level_clauses(part, sentences=True) for part in sentences
    }
    for claim in owners:
        asserted = _split_top_level_clauses(
            _normalize(claim.assertion), sentences=True, split_commas=False
        )
        if not constraints.issubset(asserted):
            return False
        norm_conds = [_normalize(cond).strip() for cond in claim.conditions]
        for cond in norm_conds:
            if cond in sentences:
                continue
            parent = next((s for s, subs in subclauses.items() if cond in subs), None)
            if parent is None:
                return False
            subs = subclauses[parent]
            idx = subs.index(cond)
            if idx > 0 and any(
                (prev.endswith("时") or re.match(r"^(?:如果|若|当|存在|if\b|when\b)", prev, re.I))
                and prev not in norm_conds
                for prev in subs[:idx]
            ):
                return False
    return True


def _measurement_remainder(source, literal, owners, subject):
    """Remove only verified field occurrences, never all occurrences of a number."""
    parts = []
    start = 0
    covered = False
    for match in _MEASUREMENT.finditer(source):
        field = "grain" if match.lastgroup in {"grain", "quoted"} else "precision"
        value = match[match.lastgroup]
        if field == "grain":
            if not _grain_context_preserved(source, match, owners, subject):
                return None
            value = _grain_value(match)
        if not any(
            _contains_term(match[0], c.assertion)
            if (explicit := (getattr(c, field) or "").strip()) in {"", "不适用"}
            else value.casefold() == explicit.casefold()
            for c in owners
        ):
            return None
        if literal.casefold() in {match[0].casefold(), value.casefold(), field} or (
            _NUMBER.fullmatch(literal) and _contains_term(literal, value)
        ):
            covered = True
        parts.append(source[start : match.start()])
        start = match.end()
    parts.append(source[start:])
    remainder = " ".join(parts)
    return remainder, covered and not _contains_term(literal, remainder)


def _visible_claim(claim: SemanticClaimView, source: str, visible: str) -> SemanticClaimView:
    def project(value: str) -> str:
        # A verbatim claim shares the evidence fragment's line-start context.
        return visible if value == source else project_markdown(value)

    return replace(
        claim,
        assertion=project(claim.assertion),
        formula=project(claim.formula),
        conditions=tuple(map(project, claim.conditions)),
        exceptions=tuple(map(project, claim.exceptions)),
        filters=tuple(map(project, claim.filters)),
        scope=project(claim.scope),
    )


def _descriptive_count(original, literal, claims, subject):
    if not re.fullmatch(r"(?:\d+\s*)?[项个条种组类次份件位]", literal):
        return False
    number = literal[:-1].strip() or r"\d+"
    counts = [
        clause
        for clause in _split_top_level_clauses(original, sentences=True)
        if re.search(rf"(?<![A-Za-z0-9_.<>=]){number}\s*{literal[-1]}", clause)
    ]
    if len(counts) != 1:
        return False
    local = counts[0]
    # With no independent unit field, insist on the complete local statement,
    # including its owner. A bare number/classifier cannot establish ownership.
    compact = re.sub(r"\s+", "", original).strip("。")
    if re.fullmatch(r"\d+.", compact) or _MEASUREMENT.search(original):
        return False
    return any(
        compact == re.sub(r"\s+", "", _normalize(c.assertion)).strip("。")
        and (not c.unit or c.unit in {"不适用", literal[-1], literal})
        and (not c.target or _contains_term(c.target, local))
        and (not c.object_name or _contains_term(c.object_name, local))
        and (not subject or subject not in original or _owner_matches(c, subject, claims, original))
        for c in claims
    )


def _identifier_fragments(original, literal):
    if not literal.isdecimal():
        return set()
    return {
        m[0]
        for m in _CODE_TOKEN.finditer(original)
        if literal in _DIGITS.findall(m[0]) and _alphanumeric_code_literal(m[0])
    }


def validate_semantic_binding(
    obligation: ObligationItem,
    linked_claims: Sequence[SemanticClaimView],
    evidence: ResolvedEvidence,
    *,
    related_claims: Sequence[SemanticClaimView] = (),
) -> list[AuditDefect]:
    def defect(code):
        return [AuditDefect(code=code, severity="SUBSTANTIVE", quote=obligation.source_span)]

    if evidence.text != obligation.source_span or not linked_claims:
        return defect("MISSING_OBLIGATION")
    kind = obligation.kind
    required = obligation.polarity == "REQUIRED"
    excluded = obligation.polarity == "EXCLUDED" or kind in {"EXCEPTION", "NEGATION"}
    if all(
        c.statement_type in {"skip", "reference", "scenario", "process"} for c in linked_claims
    ) and (excluded or kind in {"FORMULA", "CONDITION", "FILTER", "BOUNDARY", "UNIT", "PERIOD"}):
        return defect("CLASSIFICATION_LOSS")
    if required and all(
        c.statement_type == "skip" or (c.statement_type == "reference" and kind != "REFERENCE")
        for c in linked_claims
    ):
        return defect("MISSING_OBLIGATION")
    line_start = evidence.start_offset in (None, 0)
    raw_literal = obligation.value_or_operator or ""
    if (
        required
        and kind == "REFERENCE"
        and all(c.statement_type in {"reference", "skip"} for c in linked_claims)
    ):
        ref_assertions = "\n".join(
            c.assertion for c in linked_claims if c.statement_type == "reference"
        )
        if not ref_assertions or not _reference_preserved(
            evidence.text, raw_literal, ref_assertions, line_start=line_start
        ):
            return defect("MISSING_OBLIGATION")
    # Project once. Reinterpreting a stripped heading or a fragment as a new line
    # would discard a leading number or arithmetic operator.
    visible_source = project_markdown(evidence.text, line_start=line_start)
    original = _normalize(visible_source)
    literal = _normalize(
        project_markdown(
            raw_literal, line_start=line_start and evidence.text.startswith(raw_literal)
        ).strip()
    )
    linked_claims = [_visible_claim(c, evidence.text, visible_source) for c in linked_claims]
    related_claims = [_visible_claim(c, evidence.text, visible_source) for c in related_claims]
    raw_claims = "\n".join(c.text for c in linked_claims)
    text = claim_text = _normalize(raw_claims)
    measurement_literal = False
    classifier = kind == "UNIT" and _descriptive_count(
        original, literal, linked_claims, obligation.applies_to
    )
    check_measurements = (
        not classifier
        and not excluded
        and kind in {"UNIT", "FACT", "DEFINITION", "SCOPE"}
        and (
            kind == "UNIT"
            or (literal and any(c.unit == literal for c in linked_claims))
            or _MEASUREMENT.search(original)
        )
    )
    if check_measurements:
        subject = obligation.applies_to
        owners = _measurement_owners(
            original, subject, linked_claims, literal if kind == "UNIT" else None
        )
        if not owners and subject:
            subject = _described_owner(original, subject, linked_claims, related_claims, literal)
            if subject:
                owners = linked_claims
        local = _measurement_source(original, subject, owners)
        if not owners or (_contains_term(literal, original) and not _contains_term(literal, local)):
            return defect("FORMULA_OR_UNIT_DRIFT")
        measurement = _measurement_remainder(local, literal, owners, subject)
        if measurement is None:
            return defect("FORMULA_OR_UNIT_DRIFT")
        original, measurement_literal = measurement
        if literal and literal in local:
            literal = _MEASUREMENT.sub(" ", literal).strip()
        # Keep the same separation in candidate facts across all text fields.
        linked_claims = [
            replace(
                c,
                assertion=_MEASUREMENT.sub(" ", c.assertion),
                conditions=tuple(_MEASUREMENT.sub(" ", v) for v in c.conditions),
                exceptions=tuple(_MEASUREMENT.sub(" ", v) for v in c.exceptions),
                scope=_MEASUREMENT.sub(" ", c.scope),
                filters=tuple(_MEASUREMENT.sub(" ", v) for v in c.filters),
            )
            for c in owners
        ]
        raw_claims = "\n".join(c.text for c in linked_claims)
        text = claim_text = _normalize(raw_claims)
    fragments = _identifier_fragments(original, literal)
    if fragments and not excluded:
        affirmed = _claims_affirmative(linked_claims)
        asserted = "\n".join(c.assertion for c in linked_claims)
        if not all(_contains_code_literal(code, asserted) for code in fragments):
            return defect("FORMULA_OR_UNIT_DRIFT")

        def outside_codes(value):
            return _CODE_TOKEN.sub(lambda m: " " if m[0] in fragments else m[0], value)

        independent = extract_numeric_facts(literal) & extract_numeric_facts(
            outside_codes(original)
        )
        if independent and not independent <= extract_numeric_facts(outside_codes(affirmed)):
            return defect("FORMULA_OR_UNIT_DRIFT")
        if not independent:
            literal = ""
    literal_numbers = extract_numeric_facts(literal)
    literal_dates = extract_calendar_dates(literal)
    literal_code = None if literal_numbers or literal_dates else _alphanumeric_code_literal(literal)
    src = (
        literal
        if literal_numbers
        or literal_dates
        or literal_code
        or _extract_calls(literal)
        or _DATE.search(literal)
        else original
    )
    check_symbolic = bool(literal_numbers) or kind in {
        "FORMULA",
        "CONDITION",
        "FILTER",
        "BOUNDARY",
        "FACT",
    }
    if not excluded and (required or check_symbolic):
        affirmative = _claims_affirmative(linked_claims)
        statements = text if affirmative == raw_claims else _normalize(affirmative)
        if required and _positive_clause_inverted(original, literal, statements, linked_claims):
            return defect("NEGATION_INVERSION")

    original_calendar_dates = extract_calendar_dates(original)
    if kind == "PERIOD" and not _year_bounds_preserved(original, literal, text):
        return defect("TEMPORAL_DRIFT")
    if (
        kind == "PERIOD"
        or (literal_dates and len(original_calendar_dates) == 2)
        or (_DATE.search(literal) and len(_DATE.findall(original)) == 2)
    ) and not _period_preserved(original, linked_claims, text):
        return defect("TEMPORAL_DRIFT")
    src_calendar_dates = literal_dates if src == literal else original_calendar_dates
    cand_calendar_dates = (
        original_calendar_dates if text == original else extract_calendar_dates(text)
    )
    if (
        (check_measurements and not original_calendar_dates <= cand_calendar_dates)
        or ((literal_dates or kind == "PERIOD") and not src_calendar_dates <= cand_calendar_dates)
    ) or (
        original_calendar_dates
        and cand_calendar_dates
        and not cand_calendar_dates <= original_calendar_dates
    ):
        return defect("TEMPORAL_DRIFT" if kind == "PERIOD" else "FORMULA_OR_UNIT_DRIFT")
    if kind == "UNIT" and not classifier and literal and not _NUMBER.fullmatch(literal):
        unit_literal = any(c.unit == literal for c in linked_claims)
        if not unit_literal and not (not any(ch.isalnum() for ch in literal) and literal in text):
            return defect("FORMULA_OR_UNIT_DRIFT")
    formula_ast = kind == "FORMULA" and parse_formula_ast(original, allow_assignment=True)
    # Keep source text and derived facts local to this obligation.
    facts = cache(_facts)
    # Keep full-source checks for conflicting comparisons, calls and intervals.
    # Only the missing-number and missing-comparison fallbacks can use a sibling.
    structured_source = _strip_assignment(src) if formula_ast else src
    errors = plain_structured_defects(
        structured_source,
        text,
        intervals=claim_intervals(linked_claims) if "-" in src else None,
        allow_subset=not literal,
        source_facts=facts(structured_source),
        candidate_facts=facts(text),
        claims=linked_claims,
    )
    if errors:
        return [d.model_copy(update={"quote": obligation.source_span}) for d in errors]
    if kind == "FORMULA":
        if not _formula_preserved(
            original, literal, linked_claims, related_claims or linked_claims, formula_ast, facts
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
        formulas = "\n".join(c.formula for c in linked_claims if c.formula)
        if formulas:
            text = _normalize(formulas)
    if excluded or (required and kind in {"CONDITION", "FILTER"}):
        text = _constraint_text(linked_claims, excluded, visible_source, original)
        code = "EXCEPTION_OMISSION" if excluded else "CONDITION_OMISSION"
        if not text or (
            excluded and not _NEGATIVE.search(text) and not any(c.exceptions for c in linked_claims)
        ):
            return defect(code)
        expected = _constraint_operands(src)
        actual = _constraint_operands(text)
        if expected and actual and not _overlap(expected, actual):
            return defect(code)
        if (
            literal
            and literal in original
            and not literal_numbers
            and re.fullmatch(r"\w+", literal)
            and literal not in text
        ):
            if not (
                required
                and kind == "CONDITION"
                and not excluded
                and any(
                    _definition_condition_consequence_preserved(
                        c, original=original, literal=literal
                    )
                    for c in linked_claims
                )
            ):
                return defect(code)
            text = _obligation_clause(original, literal) or text
    if measurement_literal:
        return []
    if literal_code and not _contains_code_literal(literal_code, text):
        return defect("FORMULA_OR_UNIT_DRIFT")
    if not check_symbolic and kind not in {"UNIT", "PERIOD"}:
        return []
    if literal_numbers:
        original_numbers = extract_numeric_facts(original)
        numbers = {
            (value, "%")
            if (value, unit) not in original_numbers and (value, "%") in original_numbers
            else (value, unit)
            for value, unit in literal_numbers
        }
    else:
        numbers = extract_numeric_facts(src)
    comparison_source = original
    if (
        literal_numbers
        or len(numbers) == 1
        or kind == "UNIT"
        or (
            len(related_claims) > len(linked_claims)
            and not extract_numeric_facts(claim_text)
            and re.search(r"\d[ \t]+\d", src)
        )
    ) and not numbers <= extract_numeric_facts(text):
        if (
            literal_numbers
            or kind in {"FORMULA", "UNIT", "PERIOD"}
            or not related_claims
            or extract_numeric_facts(claim_text)
            or not (local := _obligation_clause(original, literal))
            or not any(
                _obligation_clause(_normalize(c.assertion), literal) == local for c in linked_claims
            )
            or not _sibling_preserves_numeric_fact(
                numbers,
                original=original,
                local_clause=local,
                raw=evidence.text,
                visible=visible_source,
                linked_claims=linked_claims,
                related_claims=related_claims,
            )
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
        comparison_source = local
    if formula_ast:
        return []
    if not excluded and check_symbolic:
        comparison_text = original if check_measurements else visible_source
        comparisons = _source_comparisons(
            comparison_text, original, literal, literal_numbers, facts
        )
        if comparisons and not _symbolic_preserved(
            comparisons,
            _symbolic_comparisons(affirmative),
            {op for op, _, _ in facts(statements)[0]},
            orig_dates=extract_calendar_date_list(comparison_text),
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
    single = len(related_claims or linked_claims) <= len(linked_claims)
    combined_text = claim_text
    if related_claims and related_claims is not linked_claims:
        combined_text = _normalize("\n".join(c.text for c in related_claims))
    if not _comparisons_preserved(
        comparison_source,
        literal,
        numbers,
        text,
        single_claim=single,
        combined_text=combined_text,
        facts=facts,
    ):
        return defect("FORMULA_OR_UNIT_DRIFT")
    return []
