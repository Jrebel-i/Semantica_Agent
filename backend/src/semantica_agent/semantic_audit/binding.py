"""Deterministic checks on independently inventoried semantic dimensions."""

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from enum import Enum, auto
from functools import cache
from itertools import pairwise

from sqlglot import exp

from .contracts import AuditDefect, ObligationItem
from .grounding import (
    _AT_LEAST,
    _AT_MOST,
    _CALENDAR_PARTS,
    _CJK_NUM_COUNT,
    _COMPARISON,
    _COUNT_UNIT,
    _EXCLUSION_WORDS,
    _GREATER,
    _LESS,
    _NEGATIVE,
    _QUOTED_LIT,
    _annotation_literal,
    _annotation_metadata_preserved,
    _annotation_owner_matches,
    _annotation_role_matches,
    _bounded_label,
    _definition_annotation_preserved,
    _extract_calls,
    _filter_annotation_preserved,
    _filter_annotation_row,
    _filter_note_preserved,
    _malformed_filter_annotation,
    _outside_quotes,
    _predicate_column_name,
    _safe_heading_label,
    _split_predicate_row,
    _sql_annotations,
    _sql_expression,
    _strip_assignment,
    _table_cells,
    _typed_case_note_calls,
    plain_structured_defects,
    split_top_level_assignment,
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
        # Do not replay an already grounded aggregate and its scope as extra
        # calls in the full-span structured check. Keep independent fields.
        if (
            self.statement_type == "formula" and self.formula and self.scope
            and not any(self.interval) and self.assertion != self.scope
            and _scope_with_aggregate(self.assertion, self.scope, self)
        ):
            return self.assertion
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
_SYMBOLIC_OP = re.compile(r"<>|>=|<=|(?<![<>!])>(?!=)|(?<![<>!])<(?!=)")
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
_REF_TOKEN_SEP = re.compile(r"[\s，,；;。|\"'（）()<>`]+")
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


def _markdown_links(text):
    """Yield balanced inline links with their original coordinates."""
    if "](" not in text or "[" not in text or ")" not in text:
        return
    pairs = _paren_pairs(text, single_line=True)
    end = -1
    for match in _MD_LINK_LABEL.finditer(text):
        if match.start() <= end or match.end() - 1 not in pairs:
            continue
        end = pairs[match.end() - 1]
        if match[1] and match.end() < end:
            yield match, end, text[match.end() : end]


def _extract_md_links(text):
    return [(match[1], url) for match, _, url in _markdown_links(text)]


def _condition_links_preserved(source, fields):
    links = set(_extract_md_links(source))
    if len({label for label, _ in links}) != len(links):
        return False
    for field in fields:
        for label, url in _extract_md_links(field):
            if (label, url) not in links:
                return False
    return True


def _visible_condition(text, *, line_start=True):
    """Remove only proven link masks at prose boundaries, retaining authored spaces."""
    visible = project_markdown(text, line_start=line_start)
    if visible == text:
        return visible
    out = list(visible)
    for quoted in _QUOTED_LIT.finditer(text):
        out[quoted.start():quoted.end()] = quoted[0]
    masks = []
    for match, end, _ in _markdown_links(text):
        left, right = match.start(), match.end(1)
        if out[left] == " " and not visible[right:end + 1].strip():
            masks.extend(((left, left + 1), (right, end + 1)))
    masks.extend(m.span() for m in re.finditer(r"[*_~]+", text))
    for start, stop in masks:
        if any(ch != " " for ch in out[start:stop]):
            continue
        # Only remove characters introduced by projection. A space next to
        # a Latin label can separate it from prose on the other side.
        adjacent = text[max(0, start - 1):start] + text[stop:stop + 1]
        if re.search(r"[\u4e00-\u9fff \t]", adjacent) and not re.search(r"[+*/=<>!-]", adjacent):
            out[start:stop] = [""] * (stop - start)
    return "".join(out)


def _normalize(text, comparators=_COMPARATORS):
    if not text:
        return text
    return _outside_quotes(text, lambda part: _normalize_unquoted(part, comparators))


def _normalize_unquoted(text, comparators):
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
    r"[ \t]*(?P<unit>(?:°[CF]|[^\W\d_]+(?:[²³])?|[%‰℃°])(?:/[^\W\d_]+(?:[²³])?)?)[ \t]*[)）]"
)


def _split_top_level_clauses(
    text,
    *,
    sentences=False,
    split_commas=True,
    split_cells=True,
    extra_separators=None,
    split_semicolons=True,
):
    separators = (
        ("；;" if split_semicolons else "")
        + "。\n"
        + ("，," if split_commas else "")
    )
    if sentences:
        separators += "！？?" + ("|" if split_cells else "")
    clauses = []
    start = 0
    depth = 0
    quote = None
    for idx, ch in enumerate(text):
        if idx < start:
            continue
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
            separator = ch
            if extra_separators and (match := extra_separators.match(text, idx)):
                separator = match[0]
            elif sentences and ch == ".":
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
            start = idx + len(separator)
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


_COMPARISON_MARKUP = re.compile(
    r"(?m)^[ \t]*(?P<fence>`{3,}|~{3,})[^\n]*\n[\s\S]*?(?:^[ \t]*(?P=fence)[ \t]*$|\Z)"
    r"|(?P<ticks>`+)[^`]*?(?P=ticks)"
    r"|<!--(?P<body>[\s\S]*?)-->"
    r"|^[ \t]*>(?![=>])[ \t]*(?=\S)"
)


def _comparison_view(text, *, line_start=True):
    if ">" not in text:
        return text

    def mask(match):
        if match["fence"] or match["ticks"]:
            return match[0]
        if match["body"] is not None:
            return re.sub(r"[^\r\n]", " ", match[0])
        if not match.start() and not line_start:
            return match[0]
        # A wrapped expression may put its operator on the following line.
        previous = text[text.rfind("\n", 0, match.start() - 1) + 1:match.start()].strip()
        if not re.match(r"#{1,6}[ \t]", previous) and re.search(r"[\w`'\"）)\]}]$", previous):
            return match[0]
        return " " * len(match[0])

    return _COMPARISON_MARKUP.sub(mask, text)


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


def _explicit_owners(claims):
    return {
        value.strip() for c in claims for value in (c.target, c.object_name) if value.strip()
    }


def _unqualified_reference(claim, *, allowed_owners=()):
    return (
        not (claim.conditions or claim.exceptions or claim.filters or claim.formula)
        and not any(claim.interval)
        and claim.scope.strip() in {"", "全局", "不适用", "全部", *allowed_owners}
        and claim.unit in {"", "不适用"}
    )


def _component_reference(cells, label, claim, related, *, obligation_owner):
    name = re.escape(label)
    frame = re.fullmatch(rf"(\w+)的组件依赖引用独立知识主题\s*{name}。?", claim.assertion.strip())
    if not frame or not _safe_heading_label(frame[1]):
        return False
    if obligation_owner and frame[1] != obligation_owner:
        return False
    targets = {"", obligation_owner} if obligation_owner else {frame[1]}
    if claim.target not in targets or not _unqualified_reference(claim, allowed_owners=(frame[1],)):
        return False
    owner = re.escape(frame[1])
    identifier, role = map(re.escape, cells[1:])
    label_part = r"(?:(?![不非未无])[\u4e00-\u9fffA-Za-z0-9 ]){1,12}"
    role_part = r"(?:(?![不非未无])[\u4e00-\u9fff]){0,6}"
    definition = (
        rf"{owner}依赖组件\s*{name}；其{label_part}为\s*{identifier}"
        rf"[，,]{role_part}角色为\s*{role}。?"
    )
    return any(
        peer.statement_type == "definition" and peer.target in targets
        and _unqualified_reference(peer, allowed_owners=(frame[1],))
        and re.fullmatch(definition, peer.assertion.strip())
        for peer in related
    )


def _reference_preserved(
    original, literal, text, *, line_start, owner="", obligation_owner="", claim=None, related=()
):
    src = literal or original
    def visible_link(link):
        label, url = link
        return project_markdown(label).strip(), url.strip()

    links = [visible_link(link) for link in _extract_md_links(src)]
    visible_src = project_markdown(src, line_start=line_start and original.startswith(src))
    src_nums = extract_numeric_facts(visible_src)
    if src_nums and not src_nums <= extract_numeric_facts(project_markdown(text)):
        return False
    visible_original = project_markdown(original, line_start=line_start)
    visible_links = [
        (mark, end, visible_link((mark[1], url))) for mark, end, url in _markdown_links(original)
        if visible_original[mark.start()] == " "
        and not visible_original[mark.end(1):end + 1].strip()
    ]
    all_links = [link for _, _, link in visible_links]
    if links and any(link not in all_links for link in links):
        return False
    if not links and all_links:
        # Locate the pointer in visible prose, never in a masked destination.
        visible = visible_original
        pointer = visible_src.strip()
        matches = [link for link in all_links if link[0] == pointer]
        if matches:
            links = matches
        elif not pointer or visible.count(pointer) != 1:
            return False
        else:
            start = visible.index(pointer)
            stop = start + len(pointer)
            for mark, _, url in _markdown_links(original):
                if mark.start(1) < stop and start < mark.end(1):
                    if start > mark.start(1) or stop < mark.end(1):
                        return False
                    links.append(visible_link((mark[1], url)))
        if not links and (
            _extract_md_links(text) or re.search(r"https?://|\S+\.md\b", text)
            or _NEGATIVE.search(text) and not _NEGATIVE.search(pointer)
        ):
            return False
    if any(sum(name == label for name, _ in all_links) != 1 for label, _ in links):
        return False
    if not links:
        if _extract_md_links(text):
            return False
        cleaned = _PHRASE_PUNCT.sub(" ", _REF_INTRO.sub(" ", src)).strip()
        if not cleaned:
            return bool(text.strip())
        if cleaned.isascii() and (codes := _CODE_TOKEN.findall(cleaned)):
            return all(_contains_term(code, text) for code in codes)
        return _contains_term(_clean_phrase(cleaned), _clean_phrase(text))

    # Explicit targets take precedence over paths, filenames and prose labels.
    linked = links
    visible_text = project_markdown(text)
    source_row = None
    complete_row = False
    if claim and len(all_links) == 1 and linked == all_links:
        mark, end, (label, _) = visible_links[0]
        rendered = original[: mark.start()] + label + original[end + 1 :]
        assertion = text.strip().removesuffix("。")
        exact = assertion in {s.strip().removesuffix("。") for s in (original, rendered)}
        tail = re.search(r"[，,；;。]\s*([^，,；;。\n]+)。?$", original[end + 1 :])
        target = obligation_owner or claim.target
        compatible = (not claim.target or claim.target == target) and _unqualified_reference(
            claim, allowed_owners=(obligation_owner,)
        )
        if label and exact and tail and _NEGATIVE.search(tail[1]):
            clause = tail[1].strip()
            return compatible and any(
                peer.statement_type in {"exception", "boundary"}
                and (not target or not peer.target or peer.target == target)
                and peer.interval == claim.interval
                and _unqualified_reference(
                    replace(peer, exceptions=()), allowed_owners=(obligation_owner,)
                )
                and peer.assertion.strip().removesuffix("。")
                in {
                    clause,
                    original.strip().removesuffix("。"),
                    rendered.strip().removesuffix("。"),
                }
                and tuple(e.rstrip("。") for e in peer.exceptions) in ((), (clause,))
                for peer in related
            )
        source_row = _table_cells(original)
        complete_row = bool(
            label and source_row and source_row[1] == original[mark.start():end + 1]
        )
        if complete_row:
            owners = _explicit_owners([claim])
            compatible = compatible and len(owners) <= 1 and (
                not obligation_owner or not owners or owners == {obligation_owner}
            )
    if (
        not complete_row and _NEGATIVE.search(visible_text) and not _NEGATIVE.search(visible_src)
    ) or not (
        extract_numeric_facts(visible_text) <= extract_numeric_facts(visible_original)
    ):
        return False
    candidates = {visible_link(link) for link in _extract_md_links(text)}
    if candidates and candidates != set(linked):
        return False
    # Check bare destinations even when the assertion also contains a valid link.
    stripped = _REF_INTRO.sub(" ", visible_text)
    tokens = _REF_TOKEN_SEP.split(stripped)
    if complete_row:
        # Document frames may adjoin a filename without a token boundary.
        tokens.extend(_REF_TOKEN_SEP.split(linked[0][0]))
    targets = {_LEADING_DOT_SLASH.sub("", url) for _, url in linked}
    basenames = {url.rsplit("/", 1)[-1] for url in targets}
    explicit = set()
    for token in tokens:
        if "/" in token and token.strip("/"):
            path = _LEADING_DOT_SLASH.sub("", token)
            if path not in targets:
                return False
            explicit.add(path)
        elif _FILE_TOKEN.fullmatch(token):
            if token not in basenames:
                return False
            explicit.update(path for path in targets if path.rsplit("/", 1)[-1] == token)
    if (candidates or explicit) and (
        (not candidates and explicit != targets)
        or any(label in visible_text and (label, url) not in linked for label, url in all_links)
    ):
        return False
    if explicit:
        for token in tokens:
            if token in basenames or _LEADING_DOT_SLASH.sub("", token) in targets:
                stripped = stripped.replace(token, " ")

    lowered = text.casefold()

    def named(term):
        return (
            term
            and term.casefold() in lowered
            and (not term.isascii() or _contains_term(term, text))
        )

    if not all_links or any(link not in all_links for link in linked):
        return False
    if len(linked) == 1:
        label = linked[0][0]
        mark, end = next((m, e) for m, e, link in visible_links if link == linked[0])
        if claim and label and len(all_links) == 1:
            # Replace only the authenticated link span. Projection pads the URL
            # with spaces, which would change the adjoining prose.
            rendered = original[:mark.start()] + label + original[end + 1:]
            assertion = text.strip().removesuffix("。")
            row = _table_cells(rendered)
            if complete_row and _table_cells(text) in (source_row, row):
                return (
                    compatible and (rendered.count(label) == 1 or text.strip() == original.strip())
                    and assertion.startswith("|") == assertion.endswith("|")
                )
            if row and row[1].removesuffix("。") == label and not _NEGATIVE.search(row[0]):
                frames = (f"使用文档：{label}", f"{label}（使用文档）")
                if row[0] == "使用文档" and assertion in frames:
                    return compatible
                if any(
                    assertion in {row[0] + frame, f"{row[0]}，{frame}", f"{row[0]}：{frame}"}
                    or _table_cells(assertion) == (row[0], frame)
                    for frame in frames
                ):
                    return compatible
            if row and label in row[1] and row[1].removesuffix("。") != label:
                exact = text.strip() == original.strip() or (
                    not text.strip().endswith("。。")
                    and assertion == "，".join(row).removesuffix("。")
                )
                if exact or not re.search(r"[，,；;。]", row[1].removesuffix("。")):
                    owners = (obligation_owner,) if obligation_owner else ()
                    return exact and _unqualified_reference(claim, allowed_owners=owners)
            if rendered.count(label) == 1:
                component = _table_cells(rendered, count=3)
                if component and component[0] == label and "组件依赖" in assertion:
                    return _component_reference(
                        component, label, claim, related, obligation_owner=obligation_owner
                    )
        prefix = visible_original[:mark.start()]
        before = re.split(r"[，,；;。|\n]", prefix)[-1].strip()
        after = re.split(r"[，,；;。|\n]", visible_original[end + 1:], maxsplit=1)[0].strip()
        escaped = re.escape(label)
        quoted = rf'(?:{escaped}|「{escaped}」|『{escaped}』|"{escaped}")'
        frame = re.fullmatch(
            rf"(.+?)\s*(?:使用|参考|详见)\s*(?:文档\s*{escaped}|{quoted}\s*文档)\s*[。.]?",
            visible_text.strip(),
        )
        if frame:
            subject = frame[1].strip()
            if not subject or any(_NEGATIVE.search(v) for v in (subject, before, after)):
                return False
            # The complete source row must establish the subject and contain
            # no qualifiers lost by replacing the link with a document label.
            left = prefix.rsplit("\n", 1)[-1].strip()
            right = visible_original[end + 1:].split("\n", 1)[0].strip()
            if not re.fullmatch(r"(?:文档)?[。.]?\s*\|?", right):
                return False
            if re.fullmatch(
                rf"\|?\s*{re.escape(subject)}\s*(?:[|：:]\s*)?(?:使用|参考|详见)?\s*", left
            ):
                # A full document sentence binds the subject directly to the first cell.
                return not complete_row or compatible or (
                    literal == source_row[1] and subject == source_row[0]
                    and _unqualified_reference(claim, allowed_owners=(obligation_owner,))
                )
            # A row describing the link itself has no separate subject cell.
            # Require the inventory owner and the same label in both cells.
            return bool(
                subject == owner and _bounded_label(subject)
                and re.fullmatch(rf"\|\s*已[^\W\d_]{{1,3}}的{escaped}\s*\|", left)
                and right == "|" and not _NEGATIVE.search(left)
            )
        if complete_row:
            # A caption describing the link itself has no independent applicability.
            return bool(
                compatible and re.fullmatch(rf"已[^\W\d_]{{1,3}}的{escaped}", source_row[0])
                and not _NEGATIVE.search(source_row[0])
                and visible_text.strip() == "参见" + label
            )
        # Match one complete clause at the verified link coordinates. Only
        # spacing adjacent to the link is presentation, including its URL mask.
        assertion = visible_text.strip().removesuffix("。").removesuffix(".").strip()
        if label and assertion.count(label) == 1:
            left, right = assertion.split(label)
            if before == left.rstrip() and after == right.lstrip():
                return True
    if not candidates and not explicit:
        for label, url in linked:
            stem = url.rsplit("/", 1)[-1].strip().rsplit(".", 1)[0].strip()
            if named(label) and label in text:
                continue
            if not named(stem) or stem == label:
                return False
            stripped = stripped.replace(stem, " ")
    # Resolve the complete label first, then check only its framing. A
    # destination can never supply prose or facts for the surrounding claim.
    for label, _ in linked:
        stripped = stripped.replace(label, " ")
    stripped = re.sub(
        r"(?:用户)?需求为|文档|资料|参阅|\b(?:document|documentation)\b", " ", stripped, flags=re.I
    )
    # Additional facts must occur together with their subject, in source order.
    return all(
        not word or word in {"时", "的"} for word in _PHRASE_PUNCT.split(stripped)
    ) or visible_text.strip(" 。.") in visible_original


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


_PREDICATE_JUNCTION = re.compile(r"\b(?:and|or)\b|且|或", re.I)


def _consequence_corroborated(literal, result_nums, obligation, same_claim, companion):
    # A non-`时` antecedent can redirect numeric evidence only when independent
    # FACT/DEFINITION obligations on the same claim corroborate the result and
    # no inventory treats those numbers as a CONDITION/FILTER.
    all_items = (*same_claim, *companion)
    if not same_claim or any(
        o.kind in {"CONDITION", "FILTER"}
        and extract_numeric_facts(o.value_or_operator or "") & result_nums
        for o in all_items
    ):
        return False

    def covers(items):
        found = set()
        for o in items:
            if (
                o.kind in {"FACT", "DEFINITION"}
                and o.polarity != "EXCLUDED"
                and o.source_span == obligation.source_span
                and (not o.applies_to or literal in o.applies_to)
            ):
                found |= extract_numeric_facts(o.value_or_operator or "")
        return result_nums <= found

    return covers(same_claim) and (not companion or covers(companion))


def _numeric_consequence(source, literal, *, allow_unmarked=False):
    if source.count(literal) != 1:
        return None
    if not literal.endswith("时") and not allow_unmarked:
        return None
    local = _obligation_clause(source, literal)
    if local == literal and literal.endswith("时"):
        tail = source.partition(literal)[2]
        if not tail.startswith((",", "，")):
            return None
        parts = _split_top_level_clauses(tail, sentences=True)
        if not parts or not tail[1:].lstrip().startswith(parts[0]):
            return None
        local += tail[: tail.index(parts[0]) + len(parts[0])]
    if not local or not local.startswith(literal):
        return None
    result = local[len(literal) :]
    if not literal.endswith("时") and not result.startswith((" ", "\t", "`")):
        return None
    if "时" in result or not extract_numeric_facts(result) or not re.search(r"[=<>≤≥≠]", result):
        return None
    return local


def _structured_predicates(claims, visible_source, original):
    has_junction = bool(_PREDICATE_JUNCTION.search(original))
    values = []
    for claim in claims:
        if any(
            (
                claim.statement_type == "definition"
                and not _contains_term(_normalize(condition).strip(), original)
            )
            or (not has_junction and _PREDICATE_JUNCTION.search(_normalize(condition)))
            for condition in claim.conditions
        ):
            continue
        values.extend(claim.conditions)
        values.extend(f for f in claim.filters if f in visible_source)
        if claim.formula:
            values.append(claim.formula)
    return _normalize("\n".join(values))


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


_SAFE_NEGATIVE_SCOPES = frozenset({"", "全部", "不适用", "不限", "起始不限", "截止不限"})
_SELECTION_CELL = re.compile(r"^(?:`?[A-Za-z_]\w*`?)(?:\s*/\s*[^\s=<>!]+)+$")
_COLLECTIVE_OWNER = re.compile(r"^(?:[一二三四五六七八九十两各多\d]+(?:个|项|类|种)?|所有|全部|各)")


def _scope_safe(scope, *, allowed=()):
    scope = scope.strip()
    if scope in _SAFE_NEGATIVE_SCOPES or scope in allowed:
        return True
    return not _NEGATIVE.search(scope)


def _selection_preserved(claim, cells, options):
    conditions = tuple(_normalize(c).strip() for c in claim.conditions)
    assertion = _normalize(claim.assertion).strip()
    rendered = {"，".join(cells), "：".join(cells)}
    return (
        claim.statement_type in {"filter", "boundary", "rule"}
        and not (claim.exceptions or claim.filters or claim.formula)
        and _scope_safe(claim.scope)
        and (_table_cells(assertion) == cells or assertion in rendered)
        and (
            conditions in (cells, (*options, cells[1]))
            or (len(conditions) == 1 and conditions[0] in rendered)
        )
    )


_TRIGGER_MARKER = re.compile(r"(?:^|[，,；;])\s*(?:若|如果|当[^，,；;]+时)")


def _trigger_result(original):
    # Limit role inference to a single marked relationship. Commas inside
    # the result belong to the action sequence, not to the trigger.
    if not any(marker in original for marker in ("时", "若", "如果")):
        return None
    clauses = _split_top_level_clauses(original, sentences=True, split_commas=False)
    if len(clauses) != 1:
        return None
    clause = clauses[0]
    if branch := _time_branch(clause):
        if clause.startswith(("当", "若", "如果")) or branch[0].endswith(("不可用时", "缺失时")):
            return branch
    if clause.startswith(("若", "如果")) and (match := re.fullmatch(r"([^，,]+)[，,](.+)", clause)):
        return match[1], match[2]
    return None


_ACTION_START = re.compile(
    r"(?:先|再|同时|明确|分别|逐一|及时|完整|直接)*"
    r"(?:列出|记录|使用|说明|标明|标记|注明|展示|显示|输出|返回|提供|保留|保存|执行|"
    r"处理|检查|验证|校验|确认|更新|删除|添加|生成|报告|提示|采用|给出|完成|停止|拒绝)"
)


_ACTION_MODALITY = r"必须|不得|禁止|不可"
_COORDINATED_RESULT = re.compile(rf"(?:{_ACTION_MODALITY}).+(?:并且?|且).+")
_COORDINATING_AND = r"(?<![合吞兼归一])并(?![发行入非不未且存购])"
_ACTION_PAIR = re.compile(
    rf"({_ACTION_MODALITY})?([^并且，,；;]{{2,}})(?:{_COORDINATING_AND}|并且|且)([^并且，,；;]{{2,}})"
)


def _coordinated_actions(result, *, allow_bare=False):
    match = _ACTION_PAIR.fullmatch(result)
    if not match or (not match[1] and not allow_bare):
        return ()
    modality, first, second = match.groups("")
    verb = _ACTION_START.match(first)
    if not verb or not _ACTION_START.match(second):
        return ()
    # A bare verb before 并列 is ambiguous even when 列出 could start an action.
    if second.startswith("列") and verb.end() == len(first):
        return ()
    return modality + first, modality + second


_NUMBERED_MARKER = r"\d+[.)、]"
_LIST_PREFIX = re.compile(rf"^[ \t]*(?:{_NUMBERED_MARKER}|[-*+])[ \t]+")


def _preserves_trigger(claim, original, trigger):
    core = trigger.removesuffix("时")
    predicate = _EXC_COND_PREFIX.sub("", core, count=1)
    allowed_scope = {trigger, core, predicate, predicate + "时"}
    negative = _NEGATIVE.search(trigger) or "缺失" in trigger
    boundary = claim.statement_type == "boundary"
    scope = claim.scope.strip()
    branch = _trigger_result(original) if negative or "未" in original else None
    actions = tuple(_split_top_level_clauses(branch[1], sentences=True)) if branch else ()
    disclosure = any(_DISCLOSURE.fullmatch(action) for action in actions)
    scoped = not scope or scope in allowed_scope or _safe_heading_label(scope)
    ordered_boundary = negative and boundary and (bool(claim.exceptions) or len(actions) > 1)
    prohibitions = negative and len(actions) > 1 and all(_NEGATIVE.search(a) for a in actions)
    if (disclosure or ordered_boundary or prohibitions) and not scoped:
        return False
    if (
        negative and branch and branch[0] == trigger and not claim.exceptions
        and claim.statement_type in {"boundary", "definition"}
        and _coordinated_actions(branch[1], allow_bare=bool(_explicit_owners([claim])))
    ):
        return (
            claim.assertion == original and claim.conditions == (trigger,)
            and not (claim.filters or claim.formula)
            and (scoped or scope in {"全局", "全部", "不适用"})
        )
    if negative and (claim.statement_type == "exception" or (boundary and claim.exceptions)):
        if not branch or branch[0] != trigger or claim.filters or claim.formula:
            return False
        source_assertion = claim.assertion.strip()
        if boundary and (
            _normalize(source_assertion) != original
            or tuple(c.strip() for c in claim.conditions) != (trigger,)
        ):
            return False
        if not claim.exceptions:
            # A section label narrows the verbatim rule. Global scope cannot
            # replace the explicit action inventory of a general exception.
            return (
                claim.assertion == original and len(claim.conditions) == 1
                and _normalize(claim.conditions[0]).strip() in allowed_scope
                and _safe_heading_label(scope)
            )
        result = branch[1]
        joined_actions = tuple(
            _split_top_level_clauses(result, sentences=True, extra_separators=re.compile(r"并且"))
        )
        and_actions = tuple(
            _split_top_level_clauses(result, sentences=True, extra_separators=re.compile(r"且"))
        )
        valid_splits = [
            (result,),
            actions,
            (original.strip(" 。."),),
            *(
                split
                for split in (joined_actions, and_actions)
                if all(len(part) >= 2 for part in split)
            ),
        ]
        if scoped and claim.conditions == (trigger,) and source_assertion == original:
            if coordinated := _coordinated_actions(result):
                valid_splits.append(tuple(f"{trigger}，{part}" for part in coordinated))
                valid_splits.append(coordinated)
        exceptions = tuple(_normalize(e).strip(" 。.") for e in claim.exceptions)
        assertion = _normalize(source_assertion).strip(" 。.")
        return (
            len(claim.conditions) == 1
            and _normalize(claim.conditions[0]).strip() in allowed_scope
            and (
                boundary or disclosure or scoped
                or scope in (_SAFE_NEGATIVE_SCOPES | {"全局"})
            )
            and assertion in {original.strip(" 。."), result}
            and exceptions in valid_splits
        )
    return (
        claim.statement_type in {"definition", "filter", "boundary", "rule"}
        and not (claim.exceptions or claim.filters or claim.formula)
        and _normalize(claim.assertion).strip(" 。.") == original.strip(" 。.")
        and len(claim.conditions) == 1
        and _normalize(claim.conditions[0]).strip() in {trigger, predicate, core}
        and (
            ordered_boundary or disclosure or scope in (_SAFE_NEGATIVE_SCOPES | allowed_scope)
            if negative
            else _scope_safe(scope, allowed=allowed_scope)
        )
    )


_ALTERNATIVE_SEPARATOR = re.compile(r"\s*(?:、或|、|或者?|/|，|,)\s*")


def _ordered_items(cell):
    items = _ALTERNATIVE_SEPARATOR.split(cell)
    if len(items) == 1:
        return None
    if len(set(items)) != len(items) or not all(re.fullmatch(r"[\w.]+", v) for v in items):
        return ()
    return tuple(items)


def _ordered_antecedent(cells, claim, header=""):
    cell, conditions = cells[0], claim.conditions
    tokens = []
    for item in _ordered_items(cell) or ():
        value = re.escape(item)
        tokens.append(rf'(?:{value}|“{value}”|‘{value}’|"{value}"|`{value}`)')
    alternatives = _ALTERNATIVE_SEPARATOR.pattern.join(tokens)
    scope = claim.scope.strip()
    if header and scope not in {"", "全局", "不适用", "全部", header} and not (
        alternatives and re.fullmatch(rf"{re.escape(header)}[为是]{alternatives}时", scope)
    ):
        return False
    if len(conditions) > 1 and (
        _table_cells(claim.assertion) != cells or claim.formula or claim.filters or claim.exceptions
        or (scope not in {"", "全局", "不适用", "全部", header} and not _safe_heading_label(scope))
    ):
        return False
    if tuple(c.strip() for c in conditions) == (cell,):
        return True
    # Parse punctuation only between exact alternatives. In particular, 和/且
    # cannot discharge an alternative and a token cannot stand for a prefix.
    if not tokens:
        return False
    if re.fullmatch(alternatives, "、".join(conditions)):
        return True
    if len(conditions) != 1 or _table_cells(claim.assertion) != cells or claim.formula:
        return False
    frame = re.fullmatch(r"([^为是]+)[为是](.+)时", conditions[0].strip())
    return bool(
        frame and _safe_heading_label(frame[1]) and not re.search(r"且|并|限|只", frame[1])
        and (not header or frame[1] == header)
        and re.fullmatch(alternatives, frame[2])
        and (
            scope in {"", "全局", "不适用", "全部", frame[1]}
            or re.fullmatch(rf"{re.escape(frame[1])}[为是]{alternatives}时", scope)
        )
    )


def _trailing_choice(cells, literal):
    content = cells[1].removesuffix("。")
    if not literal or not content.endswith(literal):
        return None
    prefix = content[:-len(literal)].rstrip()
    if not prefix.endswith(("，", ",", "；", ";", "：", ":")):
        return None
    options = prefix[:-1].strip()
    if re.fullmatch(rf"{_IDENT_TOKEN}(?:\s*(?:/|或|、)\s*{_IDENT_TOKEN})+", options):
        return options
    return None


def _filter_choice_preserved(claim, cells, options, literal):
    names = [name.strip("`") for name in re.split(r"\s*(?:/|或|、)\s*", options)]
    triggers = [len(_TRIGGER_MARKER.findall(cell)) for cell in cells]
    if max(triggers) > 1 or triggers[1] != len(_TRIGGER_MARKER.findall(literal)):
        return False
    antecedent = cells[:1] if triggers[0] else ()
    return (
        claim.statement_type == "filter" and _table_cells(claim.assertion) == cells
        and claim.conditions in ((*antecedent, literal), (*antecedent, options, literal))
        and not (claim.exceptions or claim.filters or claim.formula)
        and _scope_safe(claim.scope) and sum(cell.count(literal) for cell in cells) == 1
        and len(set(names)) == len(names)
    )


def _definition_condition_consequence_preserved(claim, *, original, literal) -> bool:
    if not claim.conditions:
        return False
    cells = _table_cells(original) if "|" in original else None
    if claim.statement_type not in {"definition", "boundary", "filter", "rule"}:
        return False
    if (
        cells
        and literal
        and len(literal.strip()) >= 2
        and re.fullmatch(
            rf"{re.escape(literal)}，?(?:{_COORDINATING_AND}|且)[^\s，,；;。并且]{{2,}}", cells[1]
        )
    ):
        return bool(
            claim.assertion.strip() == original.strip()
            and claim.conditions == cells[:1]
            and not (claim.formula or claim.exceptions or claim.filters)
            and _scope_safe(claim.scope)
            and not _NEGATIVE.search(original)
            and not _TRIGGER_MARKER.search(cells[1])
            and original.count(literal) == 1
        )
    # A preceding phrase in the second cell may itself be the antecedent.
    # Only cross the delimiter for a complete consequence cell.
    if cells and cells[1] == literal:
        assertion = _normalize(claim.assertion).strip()
        rendered = (
            claim.statement_type in {"boundary", "definition"}
            and not claim.formula
            and assertion.removesuffix("。") in {"：".join(cells), ":".join(cells)}
        )
        if _TRIGGER_MARKER.search(cells[1]) or (
            not rendered and claim.statement_type != "definition"
            and not _TRIGGER_MARKER.match(cells[0])
        ):
            return False
        return bool(
            (rendered or cells == _table_cells(assertion))
            and tuple(c.strip() for c in claim.conditions) == cells[:1]
            and _scope_safe(claim.scope)
            and not claim.exceptions
            and not claim.filters
            and not _NEGATIVE.search(original)
            and original.count(literal) == 1
        )
    if claim.statement_type != "definition":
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


def _same_context(claim, other):
    return other.statement_type not in {"reference", "skip", "scenario", "process"} and all(
        getattr(claim, field) == getattr(other, field)
        for field in ("target", "object_name", "scope", "interval", "grain", "filters")
    )


def _sentences(text):
    return _split_top_level_clauses(
        text, sentences=True, split_commas=False, split_semicolons=False
    )


def _governing_peer(peer, claim, previous, inherited):
    parts = _split_top_level_clauses(previous, sentences=True)
    return bool(
        parts
        and parts[0] == inherited
        and inherited.endswith("时")
        and _same_context(claim, peer)
        and peer.conditions == (inherited,)
        and _sentences(_normalize(peer.assertion)) == [previous]
        and all(e in parts[1:] and _NEGATIVE.search(e) for e in peer.exceptions)
    )


def _embedded_negative_preserved(original, literal, clause, claim, related):
    sentences = _sentences(original)
    matches = [s for s in sentences if clause in s]
    assertion = _normalize(claim.assertion)
    if len(matches) != 1:
        return False
    sentence = matches[0]
    conditions = [_normalize(c).strip() for c in claim.conditions]
    # A shared antecedent may also link the following, dependent instruction.
    if sentence not in _sentences(assertion):
        index = sentences.index(sentence)
        if not clause.endswith("时"):
            return bool(
                index
                and any(
                    other.conditions
                    and _sentences(_normalize(other.assertion)) == [sentence]
                    and _governing_peer(claim, other, sentences[index - 1], other.conditions[0])
                    and _embedded_negative_preserved(original, literal, clause, other, related)
                    for other in related
                )
            )
        if not (
            conditions[:1] == [clause]
            and index + 1 < len(sentences)
            and _sentences(assertion) == [sentences[index + 1]]
        ):
            return False
        dependent = _split_top_level_clauses(sentences[index + 1], sentences=True)
        if (
            len(dependent) < 2
            or not _embedded_negative(dependent[1])
            or dependent[1].endswith("时")
        ):
            return False
        return _embedded_negative_preserved(original, dependent[1], dependent[1], claim, related)
    if assertion.count(literal) != 1:
        return False
    parts = _split_top_level_clauses(sentence, sentences=True)
    if parts.count(clause) != 1:
        return False
    boundary = parts.index(clause) + int(clause.endswith("时"))
    local = parts[:boundary]
    if conditions != local:
        index = sentences.index(sentence)
        if not index or not local or conditions[1:] != local or not conditions:
            return False
        previous = sentences[index - 1]
        inherited = conditions[0]
        if not local[0].startswith(("如", "若", "当", "另")) or not any(
            _governing_peer(peer, claim, previous, inherited) for peer in related
        ):
            return False
    last = boundary - 1
    for exc in claim.exceptions:
        part = _normalize(exc).strip(" 。.")
        if parts.count(part) != 1 or not _NEGATIVE.search(part) or parts.index(part) <= last:
            return False
        last = parts.index(part)
    return True


def _affirmed_positive_clause(original, literal, linked_claims, pos_clauses, related) -> bool:
    clause = _obligation_clause(original, literal)
    if not clause or not _NEGATIVE.search(original):
        return False
    embedded = bool(_NEGATIVE.search(clause))
    if embedded and not (
        _embedded_negative(clause)
        and _NEGATIVE.search(literal)
        and any(clause in c.assertion for c in linked_claims)
        and all(
            _embedded_negative_preserved(original, literal, clause, c, related)
            for c in linked_claims
        )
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


def _case_note_view(original, claim):
    """Discount one repeated ELSE note only after proving the complete expression."""
    lhs, sql = split_top_level_assignment(original)
    if (
        claim.statement_type != "formula" or claim.assertion != original
        or claim.formula.strip() not in {sql, original.strip()}
        or claim.filters or any(claim.interval)
    ):
        return claim
    if lhs:
        if (
            not claim.unit or "unit" in claim.defaulted_fields
            or not claim.target or lhs != f"{claim.target} {claim.unit}"
            or claim.object_name not in {"", claim.target, lhs}
        ):
            return claim
    elif claim.unit and claim.unit != "不适用" and "unit" not in claim.defaulted_fields:
        return claim
    notes = [
        value for value in (*claim.conditions, *claim.exceptions)
        if re.search(r"[（(]\s*ELSE\b", value, re.I)
    ]
    if len(notes) != 1 or not _typed_case_note_calls(sql, notes[0].strip()):
        return claim
    return replace(
        claim,
        conditions=tuple(v for v in claim.conditions if v != notes[0]),
        exceptions=tuple(v for v in claim.exceptions if v != notes[0]),
    )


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
        branch, sentences=True, split_commas=False, extra_separators=re.compile("时")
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
    if "默认" in original and (parts := _default_override(original)):
        if _preserved_override(parts, claim):
            return _PairProof.PRESERVED
        if claim.exceptions or claim.statement_type == "boundary":
            return _PairProof.INVALID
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
    conditions = {_normalize(c).strip(" 。.") for c in claim.conditions}
    # Independent comma-delimited rules can state both triggers without an exception.
    if (
        not claim.exceptions and not second[0].startswith("仅") and conditions == triggers
        and all(
            branch[len(trigger):].lstrip().startswith(("，", ","))
            for branch, (trigger, _) in zip(branches, (first, second), strict=True)
        )
        and _normalize(claim.assertion).strip() == original.strip()
    ):
        return _PairProof.UNRELATED
    scope = claim.scope.strip()
    if (
        len(triggers) == 2 and first[1] != second[1]
        and (
            scope in {"", *triggers} or _safe_heading_label(scope)
            # The legacy global form carries the complete alternative in both fields.
            or (scope == "全局" and branches[1] in conditions)
        )
        and not claim.scope.strip().startswith(("仅", "只", "限于"))
        and conditions.intersection({first[0], branches[0]})
        and (
            conditions.intersection({second[0], branches[1]})
            or (
                branches[0] in conditions and conditions <= triggers | {branches[0]}
                and not (claim.filters or claim.formula)
            )
        )
        and conditions <= triggers.union(branches)
        and branches == _split_top_level_clauses(
            _normalize(claim.assertion), sentences=True, split_commas=False
        )
        and [_normalize(e).strip(" 。.") for e in claim.exceptions] == branches[1:]
    ):
        return _PairProof.PRESERVED
    return _PairProof.INVALID


def _default_override(original):
    if original.count("默认") != 1:
        return None
    branches = _split_top_level_clauses(original, sentences=True, split_commas=False)
    if len(branches) != 2 or _NEGATIVE.search(original):
        return None
    default, override = branches
    branch = _time_branch(override)
    if (
        re.fullmatch(r".+默认(?:指|为|是|表示|采用).+", default)
        and branch
        and re.fullmatch(r"(?:当|仅当)?明确(?:说|提到|指定|要求|提出|说明).+时", branch[0])
        and re.fullmatch(r"才(?:能|可)?.+", branch[1])
    ):
        return default, override, branch[0]
    return None


def _override_view(claim):
    return replace(
        claim,
        conditions=tuple(v.strip() for v in claim.conditions),
        exceptions=tuple(v.strip() for v in claim.exceptions),
    )


def _preserved_override(parts, claim, *, require_exception=True):
    claim = _override_view(claim)
    default, override, trigger = parts
    # Only the typographic quotation marks around a single subject are optional.
    bare = re.sub(r"^“([\w]+)”(?=默认)", r"\1", default)
    asserted = _split_top_level_clauses(claim.assertion, sentences=True, split_commas=False)
    first = _time_branch(default)
    allowed = {trigger, default, bare}
    if first:
        allowed.add(first[0])
    conditions = claim.conditions
    # Compare a redundant full clause as its trigger only after both copies
    # and the ordered assertion independently agree with the source.
    if (
        asserted == [default, override]
        and conditions in ((override,), (default, override))
        and claim.exceptions == (override,)
    ):
        conditions = (*conditions[:-1], trigger)
    return (
        bool(asserted)
        and asserted[0] in {default, bare}
        and asserted[1:] in ([], [override])
        and (not require_exception or bool(claim.exceptions))
        and [e.strip(" 。.") for e in claim.exceptions] in ([], [override])
        and all(c in allowed for c in conditions)
        and (
            len(conditions) <= 1
            or (len(conditions) == 2 and conditions[0] != trigger and conditions[1] == trigger)
        )
        and (claim.scope.strip() in {"", default, bare} or _safe_heading_label(claim.scope))
        and not (claim.filters or claim.formula)
    )


def _polarity_view(original, claim):
    if not claim.exceptions or claim.statement_type == "exception":
        return claim
    if parts := _default_override(original):
        return replace(claim, exceptions=()) if _preserved_override(parts, claim) else None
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


_DISCLOSURE = re.compile(r"^(?:并且?|且)?(?:必须|须|应当|应|需要|需)?(?:标明|说明)\s*未.+")


def _disclosure_clause(original, literal):
    cleaned = (literal or "").strip(" 。.")
    if not cleaned:
        return False
    clause = _obligation_clause(original, cleaned) or _obligation_clause(original, literal) or ""
    return bool(_DISCLOSURE.fullmatch(clause.strip(" 。.")))


def _positive_clause_inverted(
    original, literal, statements, linked_claims, related=(), *, branch=None
):
    if (
        branch and (_NEGATIVE.search(branch[0]) or "缺失" in branch[0])
        and literal and literal in original
    ):
        actions = _split_top_level_clauses(branch[1], sentences=True)
        pair = _coordinated_actions(branch[1], allow_bare=True)
        if pair or _COORDINATED_RESULT.match(branch[1]) or all(
            not _NEGATIVE.search(a) or _DISCLOSURE.fullmatch(a) for a in actions
        ):
            return not all(_preserves_trigger(c, original, branch[0]) for c in linked_claims)
    if _disclosure_clause(original, literal):
        return not all(
            c.statement_type != "exception" and not (c.exceptions or c.formula or c.filters)
            and _normalize(c.assertion).strip() == original.strip()
            and (
                _preserves_trigger(c, original, branch[0]) if branch
                else not c.conditions and (not c.scope.strip() or _safe_heading_label(c.scope))
            )
            for c in linked_claims
        )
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
        or not _affirmed_positive_clause(original, literal, linked_claims, pos_clauses, related)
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


def _describes_target(owner, target, *, implicit=False):
    if not owner or owner == target:
        return True
    if not target:
        return False
    # A qualified facet can name its target once. Coordinated actions can
    # also describe a property without repeating the single linked target.
    possessive = re.fullmatch(r"(.+?)的(.+)", owner)
    if possessive and possessive[1].removeprefix("针对") != target:
        return False
    if owner.startswith(target):
        facet = owner[len(target) :].removeprefix("的")
    elif owner.endswith(target):
        facet = owner[: -len(target)].removesuffix("的")
    elif owner.count(target) == 1:
        facet = owner.replace(target, "")
    elif implicit:
        facet = owner
    else:
        return False
    return bool(
        re.fullmatch(r"[\u4e00-\u9fff]{1,32}", facet)
        and not re.search(r"[和与或及]|指标|主题|对象|排除|仅限", facet)
        and (
            owner.startswith(target + "的")
            or re.search(r"条件|上界|下界|范围|限制|筛选|过滤|名称|披露|说明|要求|规则|结果", facet)
        )
    )


_BOUND_DIRECTIONS = {
    **dict.fromkeys(("上界", "上限", "截止", "不晚于"), (exp.LT, exp.LTE)),
    **dict.fromkeys(("下界", "下限", "起始", "不早于"), (exp.GT, exp.GTE)),
}
_BOUND = re.compile("|".join(map(re.escape, _BOUND_DIRECTIONS)))


_BOUND_FIELD_FORBIDDEN = re.compile(
    r"指标|主题|对象|的|"
    r"强制|必选|必填|必须|务必|应当|一律|禁止|严禁|不得|不可|不能|不要|不许|请勿|切勿|勿|要求|排除|非默认|"
    r"(?:应|须|需)(?:按|使用|采用|以|用|满足|遵守|过滤|筛选)"
)


def _bound_prose_field_matches(field, note):
    note_head = re.split(r"[（(]", note, maxsplit=1)[0]
    if not (
        re.fullmatch(r"[\u4e00-\u9fff]{0,8}(?:时间|日期)", field)
        and field[-2:] in note_head
        and _safe_heading_label(field)
        and not _BOUND_FIELD_FORBIDDEN.search(field)
    ):
        return False
    specific = re.search(r"[\u4e00-\u9fff]+(?:时间|日期)", note_head)
    return not specific or field in {specific[0], specific[0][-2:]}


def _without_variant(label):
    return re.sub(r"^(?:口径变体|指标变体)的?", "", label.strip()).strip()


def _bound_field_matches(prefix, column, note):
    cleaned = _without_variant(prefix).removesuffix("的").strip()
    if not cleaned:
        return True
    if not column.isascii():
        return cleaned == column
    if re.search(r"[A-Za-z0-9_]", cleaned):
        match = re.fullmatch(rf"{re.escape(column)}(?!\w)(?:\s*(.+))?", cleaned)
        if not match:
            return False
        cleaned = (match[1] or "").strip().removesuffix("的").strip()
    stem = re.sub(r"(?:筛选|过滤)$", "", cleaned).strip()
    return not stem or _bound_prose_field_matches(stem, note)


def _is_non_mandatory_annotation(obligation) -> bool:
    return obligation.kind in {"CONDITION", "SCOPE"} and obligation.polarity in {
        "NEUTRAL", "OPTIONAL"
    }


def _bound_role_matches(role, note):
    if not _annotation_role_matches(note, role):
        return False
    if role in {"", "说明", "取值", "的取值", "值", "的值"}:
        return True
    prefix = re.match(r"(?:筛选|过滤)(所?(?:展示|使用|给出|列出|引用))?的", role)
    if prefix:
        role = role[prefix.end():]
        if role in {"取值", "值", "说明"}:
            return True
        if not prefix[1] and role.startswith(("筛选", "过滤")):
            return False
    else:
        role = role.removeprefix("的")
    match = re.fullmatch(
        r"(?:(时间|日期)(?:(参数|筛选|过滤|示例))?|(取值|筛选|过滤|参数|示例))(说明|值)",
        role,
    )
    if not match:
        return False
    category, _, qualifier, head = match.groups()
    if qualifier == "取值" and head == "值":
        return False
    note_head = re.split(r"[（(]", note, maxsplit=1)[0]
    return not category or category in note_head


def _neutral_annotation_rest(rest, note, *, require_note_category=True, allow_extended=True):
    if not rest:
        return True
    note_head = re.split(r"[（(]", note, maxsplit=1)[0].strip()
    if not _annotation_role_matches(note, rest):
        return False
    value_suffix = r"(?:取值|筛选|过滤|参数|示例)说明|(?:参数|筛选|过滤|示例)值"
    base_suffix = rf"的?(?:条件|说明|取值|{value_suffix})"
    headed_suffix = (
        rf"的?(?:条件|约束|说明|取值|值|{value_suffix})" if allow_extended else base_suffix
    )
    has_cat = any(word in note_head for word in ("时间", "日期"))
    cat_ok = (
        all(word not in rest or word in note_head for word in ("时间", "日期"))
        if (require_note_category or has_cat)
        else True
    )
    return bool(
        rest == note_head
        or (
            note_head and rest.startswith(note_head)
            and re.fullmatch(headed_suffix, rest[len(note_head):])
        )
        or (
            re.fullmatch(rf"(?:时间|日期)?(?:筛选|过滤)(?:{headed_suffix})?", rest)
            and cat_ok
        )
        or re.fullmatch(base_suffix, rest)
    )


def _column_annotation_facet(facet, predicate, note):
    column = _predicate_column_name(predicate)
    if not column:
        return False
    boundary = r"(?!\w)" if column.isascii() else ""
    match = re.fullmatch(
        rf"{re.escape(column)}{boundary}(?:\s*(.+))?", _without_variant(facet)
    )
    if not match:
        return False
    rest = (match[1] or "").strip().removeprefix("的").strip()
    return _neutral_annotation_rest(rest, note, require_note_category=True)


def _balanced_outer_pipes(text: str) -> bool:
    raw = text.strip()
    return (
        raw.startswith("|") == raw.endswith("|")
        and not raw.startswith("||")
        and not raw.endswith("||")
    )


def _annotation_peers_valid(claim, target, cells, content, related):
    predicate, note = cells
    for peer in related:
        if (
            peer.target != target or (not target and (peer.object_name or peer.scope))
            or not _annotation_owner_matches(peer, target, predicate)
            or not _annotation_role_matches(note, peer.scope)
            or peer.interval != claim.interval or (peer.scope and peer.scope != claim.scope)
        ):
            return False
        if peer is claim:
            continue
        if peer.exceptions or peer.filters or not _balanced_outer_pipes(peer.assertion):
            return False
        same_row = _table_cells(peer.assertion) == cells
        if peer.statement_type == "filter":
            if peer.formula:
                if not _filter_formula_preserved(" | ".join(cells), peer, ""):
                    return False
            elif not same_row or peer.conditions not in (cells, (predicate,), (predicate, content)):
                return False
        else:
            note_only = peer.statement_type == "definition" and peer.assertion.strip() == note
            if peer.formula or not (same_row or note_only):
                return False
            if peer.conditions not in (
                (), (predicate,), (note,), (content,), cells, (predicate, content)
            ):
                return False
    return True


def _annotation_owner(obligation, claim, row, related):
    cells, content = row
    owner = obligation.applies_to or ""
    target = claim.target
    predicate, note = cells
    if not _annotation_role_matches(note, owner):
        return False
    label = owner.removeprefix("针对")
    facet = None
    if target and owner.count(target) == 1:
        if label.startswith(target):
            facet = label[len(target) :].removeprefix("的")
        elif label.endswith(target):
            facet = label[: -len(target)].removesuffix("的")
    bounds = _BOUND.findall(owner if facet is None else facet)
    non_mandatory = _is_non_mandatory_annotation(obligation)
    allow_extended = non_mandatory or obligation.kind in {"FACT", "CLASSIFICATION"}
    if not bounds:
        # Only an unqualified owner can be inherited from a complete annotation.
        if not target:
            if claim.scope or claim.object_name or len(claim.conditions) != 2:
                return False
            if owner and not (
                re.fullmatch(r"[\u4e00-\u9fff]{1,16}", owner) and _safe_heading_label(owner)
                and not re.search(r"的|强制|必填|必选|筛选|过滤|要求|应|须", owner)
                and len(re.findall(r"指标|主题|对象", owner)) <= 1
            ):
                return False
        elif owner not in {"", target, f"针对{target}"}:
            if facet is None:
                return False
            if not (
                (obligation.kind in {"FACT", "CLASSIFICATION"} or non_mandatory)
                and _column_annotation_facet(facet, predicate, note)
            ) and not (
                _describes_target(owner, target)
                and _neutral_annotation_rest(
                    _without_variant(facet),
                    note,
                    require_note_category=False,
                    allow_extended=allow_extended,
                )
            ):
                return False
    else:
        if not target or facet is None or len(bounds) != 1:
            return False
        prefix, bound, role = facet.partition(bounds[0])
        column = _predicate_column_name(predicate)
        if not column:
            return False
        comparison = _sql_expression(predicate).unnest()
        if not bound or not isinstance(comparison, _BOUND_DIRECTIONS[bound]):
            return False
        rhs = comparison.expression.unnest()
        bound_allowed = (
            obligation.kind == "FACT"
            or (
                obligation.kind == "CLASSIFICATION"
                and obligation.polarity in {"NEUTRAL", "OPTIONAL"}
            )
            or non_mandatory
        )
        if not (
            bound_allowed
            and (
                isinstance(rhs, (exp.Literal, exp.Func, exp.Placeholder, exp.Parameter))
                or (isinstance(rhs, exp.Neg) and isinstance(rhs.this, exp.Literal))
            )
            and _bound_field_matches(prefix, column, note)
            and _bound_role_matches(role, note)
        ):
            return False
    return obligation.polarity != "EXCLUDED" and _annotation_peers_valid(
        claim, target, cells, content, related
    )


def _filter_annotation_fact(row, claims, obligation, source, related) -> bool:
    if len(claims) != 1:
        return False
    claim = claims[0]
    if not _balanced_outer_pipes(claim.assertion):
        return False
    if claim.statement_type == "definition":
        preserved = (
            obligation.kind == "FACT" and obligation.polarity not in {"EXCLUDED", "OPTIONAL"}
            and _definition_annotation_preserved(row, claim, related, source=source)
        )
    elif claim.statement_type == "filter" and claim.formula:
        (predicate, note), _ = row
        preserved = (
            _is_non_mandatory_annotation(obligation)
            and not claim.filters
            and any(name.isascii() for _, name, _ in _extract_calls(predicate))
            and _filter_formula_preserved(source, claim, "")
            and not any(claim.interval)
            and _annotation_owner_matches(claim, claim.target, predicate)
            and _annotation_role_matches(note, claim.scope)
            and _annotation_metadata_preserved(claim)
        )
    else:
        preserved = _filter_annotation_preserved(
            row, claims, source=source
        ) and _annotation_metadata_preserved(claim)
    return preserved and _annotation_owner(obligation, claim, row, related)


def _filter_formula_preserved(original, claim, literal):
    """Bind a populated filter formula to a call node in its structured predicate."""
    row = _table_cells(original) if "|" in original else None
    predicate, note = row or (original.strip(), "")
    expected = _sql_expression(predicate)
    formula = claim.formula.strip()
    actual = _sql_expression(formula)
    if isinstance(expected, exp.Paren):
        expected = expected.unnest()
    if not isinstance(expected, (exp.Predicate, exp.Connector, exp.Not)):
        return False
    if literal and literal != formula:
        required = _sql_expression(literal)
        if (
            actual is None or required is None
            or not any(node == required for node in actual.walk())
            or not re.search(rf"(?<![\w.]){re.escape(literal)}(?!\w)", formula)
        ):
            return False
    if formula != predicate and (
        not isinstance(actual, exp.Func) or not any(node == actual for node in expected.walk())
    ):
        return False
    # SQL parsers can canonicalize function aliases and literal formats.
    if not re.search(rf"(?<![\w.]){re.escape(formula)}(?!\w)", predicate):
        return False
    if claim.exceptions or any(field != predicate for field in claim.filters):
        return False
    if predicate not in (*claim.conditions, *claim.filters):
        return False
    if note:
        return _filter_note_preserved(note, predicate, claim)
    return (
        all(field == predicate for field in claim.conditions)
        and claim.assertion.strip(" 。.") in {"", predicate}
    )


def _formula_preserved(
    original, literal, linked, related, tree, facts, *, visible_source, applies_to=""
):
    if "|" in original:
        pair = list(linked)
        pair.extend(c for c in related if c not in linked)
        if len(pair) == 2 and literal and any(c.formula == literal for c in linked):
            split = _split_predicate_row(visible_source, "\n".join(c.text for c in pair), pair)
            if split is not None:
                if split and applies_to:
                    targets = {c.target for c in pair if c.target}
                    if any(not _describes_target(applies_to, t) for t in targets):
                        return False
                return split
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
_UNIT_VALUE = rf"(?:{_GRAIN_VALUE}|[%％‰])"
_QUOTED_UNIT = "|".join(
    f"{left}{_UNIT_VALUE}{right}" for left, right in ("``", "''", '""', "“”", "‘’")
)
_GRAIN_RELATION = (
    r"(?:不|未|非|等于|相同|相等|同于|异于|大于|小于|高于|低于|比|与|和|"
    r"not\b|differs?\b|equals?\b)"
)
_BY_GRAIN_RELATION = r"按\s*(?:相同|不同|相等|一致)\s*粒度"
_GRAIN_PROSE = re.compile(
    rf"{_BY_GRAIN_RELATION}[\u4e00-\u9fff]*|粒度(?!{_GRAIN_RELATION})[\u4e00-\u9fff]+"
)
_MEASUREMENT = re.compile(
    rf"(?:\bprecision\b|精度){_FIELD_SEPARATOR}(?P<precision>\d+(?:\.\d+)?(?:\s*{_DECIMALS})?)"
    rf"|(?P<decimals>(?:(?<![\w.])|(?<=保留))\d+\s*{_DECIMALS})"
    rf"|单位\s*(?:为|是|[:：=])\s*(?P<unit>{_UNIT_VALUE}|{_QUOTED_UNIT})"
    rf"|(?!{_BY_GRAIN_RELATION})按\s*(?P<by_grain>\w+?|{_QUOTED_GRAIN})\s*粒度"
    rf"|(?:\bgrain\b|粒度(?=\s|[为:：=A-Za-z_0-9]|{_QUOTED_GRAIN}))"
    rf"(?!\s*(?:is\s+)?{_GRAIN_RELATION}){_FIELD_SEPARATOR}(?!{_GRAIN_RELATION})"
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


_IDENTIFIER = r"[A-Za-z_][A-Za-z_0-9]*(?:\.[A-Za-z_][A-Za-z_0-9]*)*"
_IDENT_TOKEN = rf"(?:`{_IDENTIFIER}`|{_IDENTIFIER})"
_LIST_SEPARATOR = r"\s*[/、,，与和及]\s*"
_WILDCARD = re.compile(r"(?<![\w*])`([A-Za-z_0-9.]*\*[A-Za-z_0-9.*]+)`(?![\w*])")


def _identifiers(text):
    tokens = re.split(_LIST_SEPARATOR, text.strip())
    if len(tokens) < 2 or not all(re.fullmatch(_IDENT_TOKEN, t) for t in tokens):
        return ()
    names = tuple(t.strip("`") for t in tokens)
    return names if len(set(names)) == len(names) else ()


def _parallel_unit(original, claim, subject, literal):
    label, _, body = re.split(r"([：:])", original, maxsplit=1)
    owners = _identifiers(label)
    subject = re.sub(r"\s*的[^\W\d_A-Za-z]+$", "", subject)
    if not owners or owners != _identifiers(claim.object_name) or owners != _identifiers(subject):
        return False
    asserted = re.split(r"[：:]", _normalize(claim.assertion), maxsplit=1)
    if len(asserted) != 2 or _identifiers(asserted[0]) != owners or asserted[1] != body:
        return False
    annotations = list(_UNIT_ANNOTATION.finditer(body))
    if len(annotations) != len(owners) or claim.exceptions or claim.conditions:
        return False
    descriptions = set()
    end = 0
    for index, match in enumerate(annotations):
        gap = body[end : match.start()].strip()
        name = match["subject"]
        if index and not gap and name.startswith(("与", "和", "及")):
            gap, name = name[0], name[1:]
        if (
            not name
            or name in descriptions
            or _NEGATIVE.search(name)
            or match["unit"].strip() != literal
            or (gap not in {"与", "和", "及", "、"} if index else bool(gap))
        ):
            return False
        descriptions.add(name)
        end = match.end()
    tail = body[end:].strip(" 。.")
    return not tail or (tail.startswith(("，", ",")) and not re.search(r"[;；为=：:]", tail))


_UNIT_LABEL = re.compile(
    r"(?:计量|数值|金额|货币|组合)?(?:单位|币种)|货币|量纲|unit|currency", re.I
)


def _table_measurement_qualification(claim, *, original, literal) -> bool:
    if (
        claim.statement_type != "definition"
        or "unit" in claim.defaulted_fields
        or claim.exceptions
        or claim.filters
    ):
        return False
    cells = _table_cells(original)
    if not cells or cells != _table_cells(_normalize(claim.assertion)):
        return False
    if claim.object_name.strip() != cells[0]:
        return False
    field = re.split(r"与|和|、", cells[0], maxsplit=1)[0].strip()
    if not _UNIT_LABEL.fullmatch(field):
        return False
    unit, *qualifiers = (v.strip() for v in re.split(r"[;；]", cells[1]))
    return bool(
        unit
        and claim.unit == unit
        and re.fullmatch(r"\w+", unit)
        and not (re.fullmatch(_IDENTIFIER, unit) and ("_" in unit or "." in unit))
        and qualifiers
        and all(qualifiers)
        and not _competing_unit(qualifiers)
        and literal in qualifiers
        and tuple(qualifiers) == claim.conditions
    )


def _competing_unit(parts):
    return any(
        re.search(r"为|[:：=]|\bis\b", part, re.I) or _UNIT_ANNOTATION.search(part)
        for part in parts
    )


def _unit_caption_valid(original, literal, claims):
    cells = _table_cells(original)
    if not cells:
        return True
    value, *qualifiers = re.split(r"[;；]", cells[1])
    if value.strip() != literal:
        return True
    field = re.split(r"与|和|、", cells[0], maxsplit=1)[0].strip()
    return not _competing_unit(qualifiers) and any(
        _UNIT_LABEL.fullmatch(field.removeprefix(c.target).removeprefix("的").strip())
        or field == c.target
        for c in claims
    )


def _wildcard_unit(original, claim, subject, literal, peers):
    def plain(value):
        return _WILDCARD.sub(r"\1", value.strip())

    obj = plain(claim.object_name)
    if not re.fullmatch(
        r"(?:所有|全部|每个)\s*[A-Za-z_0-9.]*\*[A-Za-z_0-9.*]+\s*字段", obj
    ) or plain(subject) not in {obj, claim.target + obj, claim.target + "的" + obj}:
        return False
    sentences = _sentences(original)
    matches = [s for s in sentences if "*" in s]
    if len(matches) != 1:
        return False
    sentence = matches[0]
    # Only a separately proved leading sibling may precede the wildcard rule.
    siblings = set(sentences)
    while not plain(sentence).startswith(obj):
        prefix, *tail = re.split(r"[;；]", sentence, maxsplit=1)
        if not tail or not any(p.assertion.strip(" 。.") == prefix.strip() for p in peers):
            return False
        siblings.add(prefix.strip())
        sentence = tail[0].strip()
    if plain(sentence) != plain(claim.assertion.strip(" 。.")):
        return False
    parts = _split_top_level_clauses(plain(sentence), sentences=True)
    if not parts or not parts[0].startswith(obj + "为") or _NEGATIVE.search(parts[0]):
        return False
    value = parts[0][len(obj) + 1 :].strip()
    converted = rf"(?:折算|换算|转换)(?:成|为)\s*{re.escape(literal)}\s*的\w+"
    if value != literal and not re.fullmatch(converted, value):
        return False
    return (
        not claim.conditions
        and not claim.filters
        and not _competing_unit(parts[1:])
        and tuple(p for p in parts[1:] if _NEGATIVE.search(p)) == claim.exceptions
        and all(
            p.assertion.strip(" 。.") in siblings
            and "*" not in p.assertion
            and "*" not in p.object_name
            and p.target == claim.target
            for p in peers
        )
    )


def _normalization_match(clause):
    if not any(marker in clause for marker in ("统一", "换算", "转换")):
        return None
    action = (
        r"(?:统一(?:到|为|至)?|(?:换算|转换)(?:到|为|至))(?:统一|同一|相同)?"
        rf"(?P<label>{_UNIT_LABEL.pattern})"
    )
    aggregate = r"(?:聚合|汇总|求和|相加|加总)"
    modal = r"(?:必须|需要|须|需|应)?(?:先)?"
    name = r"(?P<owner>[\w.]+?)"
    return re.fullmatch(
        rf"{name}{modal}(?P<action>{action})(?:之?后(?:才(?:能|可)?|方可)?|再)[，,]?{aggregate}",
        clause,
    ) or re.fullmatch(
        rf"{aggregate}前[，,]?{modal}(?:将|把)?{name}(?P<action>{action})", clause
    ) or re.fullmatch(rf"{name}{aggregate}前{modal}(?P<action>{action})", clause)


def _suffixed_owner(original, literal, subject, claim, related):
    """Resolve an explicit output label locally, before broader target matching."""
    if not subject or not re.fullmatch(r"[\w%]+", literal):
        return None
    name = (claim.object_name or claim.target).strip()
    suffix = re.fullmatch(rf"(.+?)\s+{re.escape(literal)}", name)
    if not suffix:
        # An incompatible suffix must not fall through to target-only matching.
        if name.startswith(subject + " ") and re.search(
            rf"(?:^|[；;，,\n])\s*{re.escape(subject)}[ \t]+{re.escape(literal)}(?=\s|[=：:]|$)",
            original,
        ):
            return False
        return None
    lines = original.strip().splitlines()
    if (
        len(lines) == 2 and lines[0].strip() == name and lines[1].lstrip().startswith("=")
        and re.search(r"\bCASE\b", lines[1], re.I)
        and _sql_expression(lines[1].lstrip()[1:]) is not None
    ):
        lines = [" ".join(lines)]
    if not lines or any(
        not re.fullmatch(r"\s*\+?\s*按[\w.、]+分组(?:\s+\w+)?\s*", line)
        for line in lines[1:]
    ):
        return False
    labels = re.findall(r"(?:^|[；;，,])\s*([^=：:；;，,]+?)\s*(?=[=：:；;，,]|$)", lines[0])
    lhs, operator, rhs = lines[0].partition("=")
    formulas = {original.strip()}
    if operator and lhs.strip() == name and rhs.strip():
        formulas.add(rhs.strip())
    if (
        suffix[1] != subject or claim.unit != literal or "unit" in claim.defaulted_fields
        or labels.count(name) != 1 or claim.assertion.strip() != original.strip()
        or (claim.formula and claim.formula.strip() not in formulas)
        or any(c.strip() not in original for c in (*claim.conditions, *claim.exceptions))
        or (
            claim.scope
            and "applicable_scope" not in claim.defaulted_fields
            and (
                (
                    (unit_in_scope := re.search(r"单位[为是:=：]\s*([^\s，,。；;]+)", claim.scope))
                    and unit_in_scope[1] != literal
                )
                or _NEGATIVE.search(claim.scope)
            )
        )
        or any(
            label != name and (label.startswith(subject + " ") or label.endswith(" " + literal))
            for label in labels
        )
        or any(
            (p.object_name or p.target) not in {subject, name}
            or (p.unit and "unit" not in p.defaulted_fields and p.unit != literal)
            for p in related if p != claim
        )
    ):
        return False
    return replace(claim, object_name=subject)


def _operation_prerequisite(original, literal, claims, subject, related, kind):
    """Prove ordered operations without converting their operands into measurements."""
    if not literal or not re.search(r"对齐|统一|一致|使用|采用|选择", original):
        return None
    prohibition = re.search(r"[，,；;。]\s*((?:不得|禁止|不能|不可|不允许|严禁).+?)。?$", original)
    if not prohibition:
        return None
    sequence = original[:prohibition.start()].strip()
    guard = prohibition[1]
    selected = re.search(rf"(?:使用|采用|选择)\s*({_IDENT_TOKEN})(?:字段)?$", sequence)
    if selected and kind == "UNIT" and _UNIT_LABEL.search(guard):
        field = selected[1].strip("`")
        if (
            literal not in {field, selected[1], selected[0], sequence}
            or not re.search(r"混|相加|加总|累加|求和|合计", guard)
            or not re.search(r"混|其他|其它|不同|异种|跨", guard)
        ):
            return False
    elif (
        re.search(r"(?:分别|各自|单独|独立)(?:先)?(?:汇总|聚合|求和)", sequence)
        and re.search(r"对齐|统一|一致", sequence) and re.search(r"明细|\bdetail\b", guard, re.I)
        and re.search(r"关联|连接|拼接|\bjoin\b", guard, re.I)
    ):
        if not (
            literal in sequence and _UNIT_LABEL.search(sequence) and "粒度" in sequence
            and re.search(r"周期|期间|时间|时段|时期", sequence)
            and (kind != "UNIT" or _UNIT_LABEL.search(literal))
            and re.search(
                r"(?:先|分别|各自|独立|单独).*(?:汇总|聚合|求和).*(?:再|后|然后)"
                r".*(?:合并|相加|加总|汇总|求和)", sequence
            )
        ):
            return False
    else:
        return None
    if len(claims) != 1 or _NEGATIVE.search(sequence):
        return False
    claim = claims[0]
    owner = claim.object_name or claim.target
    forms = {sequence, sequence.removeprefix(owner).strip(), original.strip(" 。.")}
    if selected:
        forms.add(selected[0])
    conditions = tuple(c.strip(" 。.") for c in claim.conditions)
    exceptions = tuple(e.strip(" 。.") for e in claim.exceptions)
    if not exceptions and conditions[-1:] == (guard,):
        conditions, exceptions = conditions[:-1], (guard,)
    return bool(
        owner and subject and subject in {owner, owner + literal, owner + "的" + literal}
        and (not claim.target or claim.target == owner)
        and claim.statement_type in {"filter", "rule", "boundary", "definition"}
        and _contains_term(owner, sequence)
        and claim.assertion.strip(" 。.") == original.strip(" 。.")
        and (len(conditions) == 1 and conditions[0] in forms or "，".join(conditions) == sequence)
        and exceptions == (guard,)
        and claim.scope.strip() in {"", owner, sequence}
        and not (claim.filters or claim.formula)
        and all(
            not getattr(c, attr) or (attr in c.defaulted_fields and getattr(c, attr) == "不适用")
            for c in (*claims, *related) for attr in ("unit", "grain")
        )
    )


def _composition_prerequisite(original, literal, claims, subject):
    match = re.fullmatch(
        r"(?P<target>[\w.]+)的(?P<group>各(?:组件|组成项|子项))在(?P<op>\w+)前", subject or ""
    )
    if not match:
        return None
    if len(claims) != 1 or not literal or original.count(literal) != 1:
        return False
    claim = claims[0]
    target = match["target"]
    if claim.target.strip() != target or _NEGATIVE.search(match["op"]):
        return False
    timing = "在" + match["op"] + "前"
    step = "必须先完成" + literal
    result = "再参与组合计算"
    sentence = subject + step + "，" + result
    qualifications = tuple(c.strip().removesuffix("。") for c in claim.conditions)
    return (
        original.removesuffix("。") == sentence and claim.assertion.strip() == original
        and claim.object_name in {"", target, subject}
        and claim.unit == literal and "unit" not in claim.defaulted_fields
        and not (claim.filters or claim.exceptions or any(claim.interval))
        and claim.formula.strip().removesuffix("。") in {"", sentence}
        and claim.scope in {
            "", "全局", "不适用", "全部", target, subject,
            timing, timing[1:], match["group"] + timing,
        }
        and any(
            qualifications in {
                (owner + step, result), (owner, step, result), (owner + step + "，" + result,),
            }
            for owner in (subject, match["group"] + timing, timing, timing[1:])
        )
    )


def _normalization_prerequisite(original, literal, claims, subject, related):
    """Resolve the prerequisite before interpreting any 为 as an assignment."""
    cleaned_original = re.sub(r"^(?:[-*+]\s+|\d+[.)、]\s*)", "", original.strip())
    clauses = _split_top_level_clauses(cleaned_original, sentences=True, split_commas=False)
    if not clauses:
        return None
    match = _normalization_match(clauses[0])
    if not match:
        # A later prerequisite cannot be silently absorbed by scalar fallback.
        return False if any(_normalization_match(c) for c in clauses[1:]) else None
    clause = clauses[0]
    if any(c.formula for c in claims):
        if len(claims) != 1:
            return False
        claim = claims[0]
        if claim.statement_type != "formula" or not _COLLECTIVE_OWNER.match(match["owner"]):
            return False
        # Consume one complete expression, never a substring of a larger sum.
        formula = _normalize(claim.formula).strip().removesuffix("。").rstrip()
        if len(clauses) == 3:
            for index in (1, 2):
                expression = clauses[index]
                lhs, rhs = split_top_level_assignment(expression)
                if (
                    (not lhs or lhs == claim.target.strip()) and formula in {expression, rhs}
                    and parse_formula_ast(rhs) and re.search(r"[+*/(-]", rhs)
                ):
                    clauses.pop(index)
                    break
            else:
                return False
        elif formula != clause:
            return False
    if not literal or len(clauses) > 2 or _NEGATIVE.search(clause):
        return False
    owner, operation = match["owner"], match["action"]
    forms = {operation, clause, clause.removeprefix(owner), owner + operation}
    prerequisite = literal in forms | {match["label"]} and literal in clause
    subjects = {
        owner, owner + operation, owner + "的" + operation,
        owner + match["label"], owner + "的" + match["label"],
    }
    collective_scalar = (
        len(clauses) == 2
        and not prerequisite
        and bool(subject)
        and bool(_COLLECTIVE_OWNER.match(owner))
        and all(
            claim.target.strip()
            and claim.object_name.strip() in {"", claim.target.strip()}
            and subject.startswith(claim.target.strip())
            for claim in claims
        )
    )
    if (not collective_scalar and subject not in subjects) or any(
        (not collective_scalar and (
            claim.target.strip() != owner or claim.object_name.strip() not in {"", owner}
        ))
        or _normalize(claim.assertion).strip(" 。.") != cleaned_original.strip(" 。.")
        or len(claim.conditions) != 1
        or claim.conditions[0].strip(" 。.") not in forms
        or not _scope_safe(claim.scope)
        or claim.exceptions or claim.filters or (claim.formula and not collective_scalar)
        for claim in claims
    ):
        return False
    if len(clauses) == 1:
        return prerequisite and all(
            not c.unit or c.unit == operation
            or ("unit" in c.defaulted_fields and c.unit == "不适用")
            for c in (*claims, *related)
        )
    # The full assertion and condition were proved above. Only the remaining
    # clause can declare a scalar, even when the operation contains 转换为.
    assignment = clauses[1]
    value = assignment.partition("为")[2].strip()
    if not value or not (prerequisite or literal in {assignment, value}):
        return False
    if any(c.formula and c.unit != value for c in claims):
        return False
    scalar_subject = subject if collective_scalar else owner
    return all(
        "unit" not in claim.defaulted_fields
        and _structural_unit(
            assignment,
            replace(claim, assertion=assignment, conditions=()),
            scalar_subject,
            value,
            related,
            explicit_unit=bool(claim.formula and claim.unit == value),
        ) == value
        for claim in claims
    )


def _structural_unit(original, claim, subject, literal, related, *, explicit_unit=False):
    """Return a scalar for proved relationships, empty on conflict, None for ordinary units."""
    peers = [p for p in related if p != claim]
    target = claim.target.strip()
    obj = claim.object_name.strip()
    if any("*" in s for s in (subject, obj, original, claim.assertion)):
        valid = _wildcard_unit(original, claim, subject, literal, peers)
    elif re.search(r"[：:]", original) and _identifiers(
        re.split(r"[：:]", original, maxsplit=1)[0]
    ):
        valid = not peers and _parallel_unit(original, claim, subject, literal)
    elif "|" in original and obj and obj != target:
        cells = _table_cells(original)
        if not cells or cells != _table_cells(_normalize(claim.assertion)) or obj != cells[0]:
            return ""
        field = re.split(r"与|和|、", obj, maxsplit=1)[0]
        unit, *qualifiers = (v.strip() for v in re.split(r"[;；]", cells[1]))
        valid = (
            target
            and subject in {target, obj, target + field, target + "的" + field}
            and unit == literal
            and re.fullmatch(r"\w+", unit)
            and all(qualifiers)
            and tuple(qualifiers) == claim.conditions
            and not claim.exceptions
            and not claim.filters
            and not peers
        )
    elif (
        "|" not in original
        and "为" in original
        and (
            "默认" in original
            or "为" in literal
            or re.search(rf"为\s*{re.escape(literal)}\s*(?:[;；,，。]|$)", original)
        )
    ):
        clauses = _split_top_level_clauses(original, sentences=True)
        assignments = [part for part in clauses if "为" in part]
        if len(assignments) != 1 or not target or obj not in {"", target}:
            return ""
        assignment = assignments[0]
        if any(c not in clauses for c in claim.conditions):
            return ""
        label, _, value = assignment.partition("为")
        value = value.strip()
        role = label.removeprefix(target).strip().removeprefix("的").strip()
        attr = role.removeprefix("默认")
        description = assignment.removeprefix(target).strip().removeprefix("的").strip()
        if (
            not _UNIT_LABEL.fullmatch(attr.strip())
            or not re.fullmatch(r"\w+", value)
            or (not explicit_unit and re.fullmatch(_IDENTIFIER, value) and "_" in value)
            or literal not in {assignment, value}
            or claim.unit not in {assignment, value, description}
            or claim.exceptions
            or _normalize(claim.assertion).strip() != original.strip()
            or claim.filters
            or any(
                p.unit and "unit" not in p.defaulted_fields and p.unit not in {assignment, value}
                for p in peers
            )
            or subject not in {target, target + "的" + role, target + "的" + attr, target + attr}
            or not _unit_evidence(clauses, target.casefold(), value, target + "的" + role, original)
        ):
            return ""
        return value
    else:
        return None
    return literal if valid and claim.unit == literal else ""


_COUNT_INTRO = re.compile(r"^(?:引用|内部|外部|共|共计|总计|合计|含|包含|有|为|[：:\s])*$")


def _unit_evidence(clauses, name, literal, subject, original, *, count_cell=None):
    if count_cell is not None:
        body, unit = count_cell
        count = _TABLE_COUNT.search(body)
        if not count:
            return False
        count_clause = next(
            (c for c in _split_top_level_clauses(body, sentences=True) if count.group(0) in c),
            "",
        )
        # Reject any competing subject noun (e.g., "乙类有/乙类包含 14 项") before the count.
        before_in_clause = count_clause[: count_clause.find(count.group(0))].strip()
        prefix_tail = before_in_clause.removeprefix(name).strip() if name else before_in_clause
        if not _COUNT_INTRO.fullmatch(before_in_clause) and not (
            name and before_in_clause.startswith(name) and _COUNT_INTRO.fullmatch(prefix_tail)
        ):
            return False
        return _count_unit_matches(count, literal) and _count_unit_matches(count, unit)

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


def _described_owner(original, subject, linked, related, literal, *, count_row=None):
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
    if count_row:
        claim = candidates[0]
        body = count_row[1]
        assertion = _normalize(claim.assertion).strip()
        if (
            (assertion != body and _table_cells(assertion) != count_row)
            or "unit" in claim.defaulted_fields
            or not claim.unit
            or not _unit_evidence(
                clauses, name, literal, subject, original, count_cell=(body, claim.unit)
            )
        ):
            return None
        return name
    named = _contains_term(name, original)
    # A frozen target can be implicit in a field row. Require the owning
    # assertion itself to preserve that evidence, including its qualifiers.
    if not named and any(
        c.target.strip().casefold() != name or _normalize(c.assertion).strip() != original.strip()
        for c in candidates
    ):
        return None
    grains = [
        m for m in _MEASUREMENT.finditer(original) if m["grain"] or m["quoted"] or m["by_grain"]
    ]
    if grains and _contains_term(_grain_value(grains[0]), literal):
        if len(grains) != 1:
            return None
        grain = grains[0]
        if any(
            not _grain_matches(c.grain, grain) or "grain" in c.defaulted_fields for c in candidates
        ):
            return None
    elif (
        not literal
        or any(c.unit != literal or "unit" in c.defaulted_fields for c in candidates)
        or not _unit_evidence(clauses, name, literal, subject, original)
    ):
        return None
    return name


def _measurement_operand(value):
    return value[1:-1] if re.fullmatch(_QUOTED_UNIT, value, re.I) else value


def _grain_value(match):
    return _measurement_operand(match["grain"] or match["by_grain"] or match["quoted"])


def _grain_matches(value, match):
    operand = value.strip()
    if re.fullmatch(_QUOTED_GRAIN, operand, re.I):
        operand = operand[1:-1]
    return operand == _grain_value(match)


def _measurement_owners(original, subject, claims, unit, *, count_row=None):
    if count_row:
        owner, body = count_row
        # Only the entire first cell can introduce a description. A list is
        # one collective owner, never a set of independently selectable names.
        label = (subject or "").strip()
        suffix = label.removeprefix(owner).strip()
        body_clauses = {
            c.strip() for c in _split_top_level_clauses(body, sentences=True) if c.strip()
        }
        if (
            not label.startswith(owner)
            or re.search(r"[和与及或、]", suffix)
            or (suffix and suffix.removeprefix("的") not in body_clauses)
        ):
            return []
        return [
            c
            for c in claims
            if {v.strip() for v in (c.object_name, c.target) if v} == {owner}
        ]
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


_MEASUREMENT_CONTINUATION = re.compile(
    r"^(?:且|并|并且|同时|另外|此外|其中|默认|若|如果|当|仅|须|应|必须|不得|不可|保留|取|按|以|"
    r"其|该|此|本|统一|均|都|皆|仍|也|亦|and\b|or\b|with\b|where\b|when\b|if\b|while\b|default\b)",
    re.I,
)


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
        elif (
            (m := _MEASUREMENT.search(clause))
            and (owner := clause[: m.start()].strip().rstrip("的").strip())
            and re.fullmatch(r"[\w.-]+(?:[ \t]+[\w.-]+)*", owner)
            and not _MEASUREMENT_CONTINUATION.match(owner)
            and not owner.endswith("时")
        ):
            peer = True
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
    subclauses = {part: _split_top_level_clauses(part, sentences=True) for part in sentences}
    for claim in owners:
        asserted = _split_top_level_clauses(
            _normalize(claim.assertion), sentences=True, split_commas=False
        )
        if continuations and not any(
            _split_top_level_clauses(s, sentences=True)[-len(continuations) :]
            == [p.strip() for p in continuations]
            and _contains_term(_grain_value(match), s)
            for s in asserted
        ):
            return False
        if not constraints.issubset(asserted):
            return False
        if [s for s in sentences if s in constraints] != [s for s in asserted if s in constraints]:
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
    if len(owners) > 1:
        for field in ("unit", "grain", "precision"):
            values = {}
            for claim in owners:
                explicit = getattr(claim, field).strip()
                if explicit in {"", "不适用"}:
                    continue
                owner = subject or claim.object_name or claim.target
                value = _measurement_operand(explicit).casefold()
                if values.setdefault(owner, value) != value:
                    return None
    matches = list(_MEASUREMENT.finditer(source))
    declarations = {m[0] for m in matches}
    if any(
        m[0] not in declarations
        for c in owners
        for text in (c.assertion, *c.conditions, *c.exceptions, c.scope, *c.filters)
        for m in _MEASUREMENT.finditer(text)
    ):
        return None
    for match in matches:
        field = {"quoted": "grain", "by_grain": "grain", "decimals": "precision"}.get(
            match.lastgroup, match.lastgroup
        )
        value = _measurement_operand(match[match.lastgroup])
        if field == "grain":
            if not _grain_context_preserved(source, match, owners, subject):
                return None
            value = _grain_value(match)
        preserved = False
        for claim in owners:
            explicit = (getattr(claim, field) or "").strip()
            if explicit in {"", "不适用"}:
                preserved |= _contains_term(match[0], claim.assertion)
            elif (
                _grain_matches(explicit, match) if field == "grain"
                else value.casefold() == _measurement_operand(explicit).casefold()
            ):
                preserved = True
            else:
                return None
        if not preserved:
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


_OPTIONAL_SCOPES = {"可选筛选条件", "可选过滤条件", "可选筛选", "可选条件"}
_OPTIONAL_BULLET = re.compile(rf"^[ \t]*(?:{_NUMBERED_MARKER}|[-*])[ \t]+(.+)$")
_OPTIONAL_SUFFIX = re.compile(r"(?:（可选）|\(可选\))$")


def _bullet_matches_literal(literal, text):
    left = (
        r"(?<![a-z0-9_])"
        if literal[:1].isascii() and (literal[0].isalnum() or literal[0] == "_")
        else ""
    )
    right = (
        r"(?![a-z0-9_])"
        if literal[-1:].isascii() and (literal[-1].isalnum() or literal[-1] == "_")
        else ""
    )
    return bool(re.search(rf"{left}{re.escape(literal)}{right}", text, re.I))


def _optional_inventory(claim, polarity):
    lines = claim.assertion.splitlines()
    if len(lines) < 2:
        return False
    if polarity == "OPTIONAL" and sum(bool(_LIST_PREFIX.match(line)) for line in lines) >= 2:
        return True
    # Explicitly optional inventories cannot discharge other polarities.
    return bool(
        _OPTIONAL_BULLET.fullmatch(lines[0])
        and (
            claim.scope.strip() in _OPTIONAL_SCOPES
            or any(_OPTIONAL_SUFFIX.search(v.rstrip("。.")) for v in claim.conditions)
        )
    )


def _bullet_content(value):
    return _OPTIONAL_SUFFIX.sub("", value.rstrip(" 。.")).rstrip(" 。.")


def _bullet_operands(key):
    # Functions and operators may repeat across independent predicates.
    if re.search(r"[<>=]|\b(?:in|is|like|between)\b", key, re.I):
        expression = _sql_expression(key)
        if isinstance(expression, (exp.Predicate, exp.Connector, exp.Paren)):
            return {column.name.casefold() for column in expression.find_all(exp.Column)}
    names = set(re.findall(_IDENTIFIER, _QUOTED_LIT.sub(" ", key)))
    for subjects in _comparison_subjects(key).values():
        names.update(subjects)
    return {name.rsplit(".", 1)[-1] for name in names}


def _optional_bullet_view(claim, source, literal):
    """Verify raw list order before Markdown projection hides list markers."""
    if (
        claim.scope.strip() not in _OPTIONAL_SCOPES
        or claim.statement_type not in {"filter", "definition", "boundary"}
        or claim.formula or claim.filters or claim.exceptions or any(claim.interval)
        or claim.unit not in {"", "不适用"}
    ):
        return None
    lines = claim.assertion.splitlines()
    if not literal.strip() or len(lines) < 2 or len(lines) != len(claim.conditions):
        return None
    heading, _, body = source.partition("\n")
    single_line = source in lines
    if not single_line and source != claim.assertion and not (
        heading.lstrip("# ").strip() == claim.scope.strip() and body == claim.assertion
    ):
        return None
    seen = set()
    operands = set()
    local = None
    for line, condition in zip(lines, claim.conditions, strict=True):
        bullet = _OPTIONAL_BULLET.fullmatch(line)
        marked = _OPTIONAL_BULLET.fullmatch(condition)
        value = _bullet_content(marked[1] if marked else condition)
        if not bullet or not value or _bullet_content(bullet[1]) != value:
            return None
        key = _normalize(value).casefold()
        if key in seen or _NEGATIVE.search(value) or "必须" in value:
            return None
        seen.add(key)
        # Check every sibling before dropping any predicates from comparison.
        names = _bullet_operands(key)
        if operands & names:
            return None
        operands.update(names)
        if literal == line or _bullet_matches_literal(literal, bullet[1]):
            if local is not None or (single_line and source != line):
                return None
            local = replace(claim, assertion=bullet[1], conditions=(value,))
    return local


def _masked_condition_view(claim, anchor, literal, evidence_lines):
    """Keep only evidence owned by this line in the local comparison view."""
    assertion = _normalize(claim.assertion).strip()
    lines = [line.strip() for line in assertion.splitlines()]
    multiline = (
        len(lines) > 1 and lines.count(anchor) == 1
        and all(line in evidence_lines for line in lines)
    )
    if len(lines) > 1 and not multiline:
        return None
    exact = assertion == anchor or multiline
    scope = claim.scope.strip()
    heading = _safe_heading_label(scope)
    local = []
    for condition in claim.conditions:
        value = _normalize(condition).strip()
        if value == scope and heading:
            if not exact or not literal or literal not in anchor:
                return None
            if len(claim.conditions) == 1 and not claim.filters:
                local.append(literal)
            continue
        if value in anchor:
            local.append(condition)
            continue
        if multiline and any(
            value == line.removesuffix("。") or value == line
            or re.fullmatch(r"[^：:]+[：:]\s*" + re.escape(value) + r"。?", line)
            for line in lines if line != anchor
        ):
            # A second comparison on a local operand is not independent evidence.
            if any(
                _contains_term(subject, literal)
                for subject in re.findall(r"(?<![\w.])([\w.]+)\s*(?=[<>=!])", value)
            ):
                return None
            continue
        # Labels may frame an evidenced predicate, but cannot supply one.
        if not literal or literal not in anchor or not exact:
            return None
        framed = re.fullmatch(r"([^：:]+)[：:]\s*(.+)", value)
        if (
            framed and framed[2] == literal and (
                framed[1].strip() in {"条件", "筛选条件", "过滤条件"}
                or (framed[1].strip() == scope and heading)
            )
        ) or (literal.endswith("时") and value == "当" + literal):
            local.append(literal)
            continue
        return None
    if not any(literal in _normalize(value) for value in local):
        return None
    return replace(
        claim, assertion=anchor if multiline else claim.assertion, conditions=tuple(local)
    )


def _visible_claim(claim: SemanticClaimView, source: str, visible: str) -> SemanticClaimView:
    def project(value: str) -> str:
        # A verbatim claim shares the evidence fragment's line-start context.
        return visible if value == source else project_markdown(_comparison_view(value))

    # Keep formula syntax verbatim, including unary signs resembling list markers.
    return replace(
        claim,
        assertion=project(claim.assertion),
        conditions=tuple(_visible_condition(v) for v in claim.conditions),
        exceptions=tuple(map(project, claim.exceptions)),
        filters=tuple(map(project, claim.filters)),
        scope=project(claim.scope),
    )


_TABLE_COUNT = re.compile(
    rf"(?<![A-Za-z0-9_.<>=+\-/])(?P<number>\d+)[ \t]*(?P<unit>{_COUNT_UNIT})"
    r"(?![A-Za-z0-9_/%\u4e00-\u9fff])"
)


def _count_unit_matches(count, value):
    # A qualifier can only consume complete adjacent words to the left of this
    # exact quantity. Ellipses stand for the quantity alone.
    match = re.fullmatch(
        rf"(?P<prefix>[\u4e00-\u9fff]{{0,4}})\s*(?P<number>\d+|\.\.\.|…)?\s*{count['unit']}",
        value.strip(),
    )
    if not match:
        return False
    before = re.sub(r"[为：:]\s*$", "", count.string[: count.start()].rstrip())
    prefix = match["prefix"]
    if prefix:
        if not before.endswith(prefix):
            return False
        head = before[: len(before) - len(prefix)]
        if head and not re.search(r"(?:[\s，,；;：:、。|]|引用|包含|共计|合计)$", head):
            return False
    return match["number"] in {None, count["number"]} or (
        bool(prefix) and match["number"] in {"...", "…"}
    )


def _descriptive_count(original, literal, claims, subject, related):
    # Failed row proofs must not fall through to scalar unit matching, which
    # cannot establish ownership of the quantity or preserve the other clauses.
    if (
        "|" in original
        and "/" not in literal
        and re.search(rf"{_COUNT_UNIT}$", literal)
        and re.search(rf"\d[\s\W_]*{_COUNT_UNIT}", original)
    ):
        row = _table_cells(original)
        if not row:
            return None
        owner, body = row
        count_match = _TABLE_COUNT.search(body)
        other_clauses = [
            c
            for c in _split_top_level_clauses(body, sentences=True)
            if not (count_match and count_match.group(0) in c)
        ]
        if (
            not count_match
            or len(claims) != 1
            or len(re.findall(r"\d+", original)) != 1
            or _CJK_NUM_COUNT.search(original)
            or _MEASUREMENT.search(original)
            or (other_clauses and _competing_unit((owner, "，".join(other_clauses))))
            or any(
                peer != claims[0] and (peer.unit or _TABLE_COUNT.search(peer.assertion))
                for peer in related
            )
            or not _measurement_owners(original, subject, claims, literal, count_row=row)
            or not _described_owner(original, subject, claims, related, literal, count_row=row)
        ):
            return None
        return True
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


def _scoped_alternative(original, literal, claim, related):
    if claim.statement_type != "exception" or not original.startswith("未指定"):
        return _PairProof.UNRELATED
    branches = _split_top_level_clauses(original, sentences=True, split_commas=False)
    if len(branches) < 2 or literal not in branches[1]:
        return _PairProof.UNRELATED
    default, alternative = map(_time_branch, branches[:2])
    if (
        len(branches) != 2
        or not default
        or not alternative
        or "明确" not in alternative[0]
        or _NEGATIVE.search(branches[1])
        or alternative[1] == default[1]
        or claim.conditions != (alternative[0],)
        or claim.filters
        or _normalize(claim.assertion).strip(" 。.") != branches[1]
        or tuple(e.strip(" 。.") for e in claim.exceptions) not in ((), (branches[1],))
    ):
        return _PairProof.INVALID
    for peer in related:
        if (
            _same_context(claim, peer)
            and peer.statement_type != "exception"
            and peer.conditions == (default[0],)
            and not peer.filters
            and _normalize(peer.assertion).strip(" 。.") == branches[0]
            and all(
                e in _split_top_level_clauses(default[1]) and _NEGATIVE.search(e)
                for e in peer.exceptions
            )
        ):
            return _PairProof.PRESERVED
    return _PairProof.INVALID


def _exclusive_member(original, claim, obligation, items, companion):
    value = obligation.value_or_operator or ""
    unproved = (
        _PairProof.INVALID if obligation.polarity == "EXCLUDED"
        or obligation.kind in {"NEGATION", "EXCEPTION"}
        or "仅代表" in value or any("仅代表" in e for e in claim.exceptions)
        else _PairProof.UNRELATED
    )
    category = ""
    if "|" in original:
        cells = _table_cells(original, 3)
        if not cells:
            return unproved
        category, names, meaning = cells
    else:
        parts = re.split(r"[:：]|属于", original, maxsplit=1)
        if len(parts) != 2:
            return unproved
        names, meaning = parts
    match = re.fullmatch(
        rf"(\w+)\s*[；;]\s*(({_IDENT_TOKEN})\s*仅代表\s*(\w+))", meaning.strip(" 。.")
    )
    if not match or _NEGATIVE.search(meaning):
        return unproved
    general, exception, name, alternative = match.groups()
    member = name.strip("`")
    member_token = rf"(?:`{re.escape(member)}`|{re.escape(member)})"
    explicit = re.compile(rf"{member_token}\s*仅代表\s*{re.escape(alternative)}")
    if len(claim.exceptions) != 1 or not explicit.fullmatch(claim.exceptions[0].strip(" 。.")):
        return _PairProof.INVALID
    members = _identifiers(names)
    if (
        claim.statement_type != "definition" or claim.conditions or claim.filters
        or _normalize(claim.assertion).strip() != original.strip()
        or member not in members or general == alternative
    ):
        return _PairProof.INVALID
    subject = re.compile(
        rf"(?:{re.escape(claim.target)}\s*(?:的|[.：:])?\s*)?"
        rf"(?:字段\s*)?{member_token}(?:\s*字段|\s*的\s*含义)?"
    )

    def owned(item):
        return item.source_span == obligation.source_span and subject.fullmatch(
            (item.applies_to or "").strip()
        )

    # A general row item has no authority over the member's definition.
    # Its sibling exception must still match the source exactly.
    owner = (obligation.applies_to or "").strip()
    general_owners = set(members) - {member}
    if (
        len(general_owners) == 1 and owner in general_owners
        and obligation.kind in {"DEFINITION", "FACT"} and value == general
        and obligation.polarity != "EXCLUDED"
    ):
        return _PairProof.PRESERVED
    collective = set(_identifiers(owner))
    if category and collective and obligation.polarity != "EXCLUDED":
        if obligation.kind == "CLASSIFICATION" and value == category and collective == set(members):
            return _PairProof.PRESERVED
        if (
            obligation.kind in {"DEFINITION", "FACT"} and value == general
            and collective == general_owners
        ):
            return _PairProof.PRESERVED
        return _PairProof.INVALID
    if category and category not in members and member not in category and _bounded_label(category):
        general_owners.add(category)
    if (
        obligation.kind in {"CLASSIFICATION", "DEFINITION"}
        and obligation.polarity != "EXCLUDED"
        and owner in general_owners
        and value and value in {category, general}
    ):
        return _PairProof.PRESERVED

    def excludes(item, category):
        if item.kind not in {"NEGATION", "EXCEPTION"} or item.polarity != "EXCLUDED":
            return False
        return re.fullmatch(
            rf"(?:{member_token}\s*)?"
            rf"(?:(?:不属于|不代表|不是|排除|非)\s*)?{re.escape(category)}",
            item.value_or_operator or "",
        )

    if any(
        owned(o) and (
            excludes(o, alternative)
            or (
                o.kind in {"FACT", "DEFINITION"}
                and o.polarity in {"REQUIRED", "NEUTRAL"}
                and o.value_or_operator == general
            )
        )
        for o in companion
    ):
        return _PairProof.INVALID
    local = [o for o in items if owned(o)]
    definitions = [
        o
        for o in local
        if o.kind in {"FACT", "DEFINITION"} and o.polarity in {"REQUIRED", "NEUTRAL"}
    ]
    exclusions = [
        o for o in local if o.kind in {"NEGATION", "EXCEPTION"} and o.polarity == "EXCLUDED"
    ]
    if (
        obligation in definitions + exclusions
        and definitions
        and exclusions
        and all(
            o.value_or_operator in {alternative, "仅代表" + alternative, exception}
            for o in definitions
        )
        and all(excludes(o, general) for o in exclusions)
    ):
        return _PairProof.PRESERVED
    return _PairProof.INVALID


_QUOTED_PHRASE = re.compile(r"“([^”]+)”|\"([^\"]+)\"|`([^`]+)`")


def _resolved_subject(subject, claim, *, original="", trigger="", result=""):
    text = (subject or "").strip()
    if not text or _NEGATIVE.search(text) or re.search(r"[<>=!;；]", text):
        return False
    trigger_parts = [trigger, *trigger.split("或")] if trigger else []
    for owner in (claim.target.strip(), claim.object_name.strip()):
        if not owner:
            continue
        if text == owner:
            return True
        if not text.startswith(owner):
            continue
        rest = text[len(owner) :]
        if owner[-1].isascii() and (owner[-1].isalnum() or owner[-1] == "_"):
            # Strict identifier boundary: never match metric_x against metric_x2.
            if not re.match(r"^(?:的|\.|\s+|[,，])", rest):
                continue
        elif re.match(r"^[A-Za-z0-9_一二三四五六七八九十甲乙丙丁]", rest):
            continue
        clauses = [part.strip() for part in re.split(r"[,，]", rest) if part.strip()]
        if not clauses:
            continue
        quoted = [
            next(g for g in m.groups() if g is not None) for m in _QUOTED_PHRASE.finditer(rest)
        ]
        if any(q not in original for q in quoted):
            continue
        if len(clauses) > 1:
            tail = "，".join(clauses[1:])
            if not trigger_parts or not any(part and part in tail for part in trigger_parts):
                continue
            if result and not any(
                anchor and anchor in tail for anchor in (result, claim.object_name.strip())
            ):
                continue
        return True
    return False


def _affirmative_trigger(original, literal, claim, obligation, companion, same_claim):
    original = original.strip()
    if (
        not literal
        or not companion
        or claim.exceptions
        or claim.filters
        or any(
            o.kind in {"NEGATION", "EXCEPTION"}
            or (o.kind != "CONDITION" and o.polarity == "EXCLUDED")
            for o in same_claim
        )
        or claim.statement_type not in {"boundary", "definition"}
        or _NEGATIVE.search(original)
    ):
        return False
    cells = _table_cells(original)
    if cells:
        trigger, result = cells
        if (
            literal != trigger
            or _table_cells(_normalize(claim.assertion)) != cells
            or trigger in result
            or re.search(r"[;；。]", original)
        ):
            return False
    else:
        match = re.fullmatch(
            r"([^，,；;。|\n]+或[^，,；;。|\n]+?)[，,]?会([^，,；;。|\n]+)。?", original
        )
        if not match or _normalize(claim.assertion).strip(" 。.") != original.strip(" 。."):
            return False
        trigger, result = match[1], match[2]
        if literal not in {trigger, *trigger.split("或")} or not all(trigger.split("或")):
            return False
    if (
        claim.conditions != (trigger,)
        or not _resolved_subject(
            obligation.applies_to, claim, original=original, trigger=trigger, result=result
        )
        or re.search(r"[<>=!]|(?i:not\s+in\b)|禁止|排除|除外|勿|严禁", original)
    ):
        return False
    support = False
    for other in companion:
        if other.source_span != obligation.source_span:
            continue
        if other.kind in {"NEGATION", "EXCEPTION"} or other.polarity == "EXCLUDED":
            return False
        if (
            other.kind == "CONDITION"
            and other.polarity in {"REQUIRED", "NEUTRAL"}
            and other.value_or_operator in {literal, trigger, original.strip(" 。.")}
            and _resolved_subject(
                other.applies_to, claim, original=original, trigger=trigger, result=result
            )
        ):
            support = True
    return support


def _scope_with_aggregate(original, literal, claim):
    """Prove the intact scope and a separate, exact aggregate in the same span."""
    clauses = _split_top_level_clauses(original, sentences=True)
    if len(clauses) != 2 or clauses.count(literal) != 1:
        return False
    clauses.remove(literal)
    expression = clauses[0]
    if expression.startswith("`") and expression.endswith("`"):
        expression = expression[1:-1]
    if not re.fullmatch(r"(?:SUM|AVG|MIN|MAX|COUNT)\s*\(.+\)", expression, re.I):
        return False
    assertion = claim.assertion.strip()
    return (
        isinstance(_sql_expression(expression), exp.AggFunc)
        and (assertion == original.strip() or (assertion == literal and claim.formula))
        and claim.formula.strip() in {"", expression, clauses[0]}
        and claim.scope in {"", literal}
        and not (claim.conditions or claim.exceptions or claim.filters)
        and (not claim.unit or (claim.unit == "不适用" and "unit" in claim.defaulted_fields))
    )


def _placeholder_table(source, literal, subject, claim):
    assertion = claim.assertion.strip()
    lines = assertion.splitlines()
    if lines and re.fullmatch(r"#{1,6}[ \t]+[^|\n]+", lines[0]):
        heading = lines.pop(0).lstrip("#").strip()
        if not _bounded_label(heading):
            return False
    if len(lines) == 1 and assertion == source.strip() and literal == "—":
        row = _table_cells(assertion, count=assertion.count("|") - 1)
        return bool(
            assertion.startswith("|")
            and assertion.endswith("|")
            and row
            and len(row) >= 3
            and row.count(literal) == 1
            and row[-1] == literal
            and not _NEGATIVE.search(assertion)
            and not re.search(
                r"[❌✗✘×❎]|禁用|停用|否|\b(?:disabled|false|unsupported)\b", assertion, re.I
            )
            and all(not v or v == row[0] for v in (subject, claim.object_name))
            and all(
                not v or v == row[0] or (_bounded_label(v) and v not in row)
                for v in (claim.target, "" if claim.scope == "全局" else claim.scope)
            )
        )
    if len(lines) < 3 or r"\|" in assertion:
        return False
    rows = [[cell.strip() for cell in line.strip().strip("|").split("|")] for line in lines]
    if assertion != source.strip() and not (
        len(lines) == 3 and all(_bounded_label(header) for header in rows[0])
        and (source.strip() == lines[-1] or source.strip() == "\n".join(lines))
    ):
        return False
    headers, separators, *data = rows
    if not (
        len(headers) >= 2 and all(headers) and len(set(headers)) == len(headers)
        and all(len(row) == len(headers) for row in rows)
        and all(re.fullmatch(r":?-+:?", cell) for cell in separators)
        and sum(row.count(literal) for row in data) == 1
    ):
        return False
    row = next(row for row in data if literal in row)
    column = row.index(literal)
    if not column or not row[0] or sum(r[0] == row[0] for r in data) != 1:
        return False
    owners = {row[0]}
    if len(data) == 1:
        owners.update((headers[0], headers[column]))
    elif (subject or "").strip() != row[0]:
        return False
    if any(value and value.strip() not in owners for value in (subject, claim.object_name)):
        return False
    competing = {other[0] for other in data if other is not row}
    siblings = {cell for other in data for cell in other} | set(headers)
    for field, value in (("target", claim.target.strip()), ("scope", claim.scope.strip())):
        if not value:
            continue
        if field == "scope" and value in {"全局", "默认口径", "通用"}:
            continue
        if not _bounded_label(value):
            return False
        if value in owners:
            continue
        if value in siblings or any(v and v in value for v in competing):
            return False
        if len(data) > 1 and field == "target" and not value.startswith("文档"):
            return False
    return True


def _concept_difference(source, literal, subject):
    if not literal or not subject or subject == literal:
        return False
    if any(
        not re.fullmatch(r"[\w.-]+", term)
        or _NEGATIVE.search(term)
        or re.search(r"且|并|或|应|须|允许|适用|可以|与|和|及", term)
        for term in (subject, literal)
    ):
        return False
    left, right = (rf"[“‘`]?{re.escape(term)}[”’`]?" for term in (subject, literal))
    return bool(re.fullmatch(
        rf"{left}(?:与|和|及){right}(?:不同|不相同|是不同的?概念|为不同的?概念)|"
        rf"{left}(?:不同于|区别于){right}|{left} and {right} are distinct concepts",
        source.strip(" 。."), re.I,
    ))


def validate_semantic_binding(
    obligation: ObligationItem,
    linked_claims: Sequence[SemanticClaimView],
    evidence: ResolvedEvidence,
    *,
    related_claims: Sequence[SemanticClaimView] = (),
    same_claim: Sequence[ObligationItem] = (),
    companion: Sequence[ObligationItem] = (),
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
    numeric_fact = kind == "FACT" and extract_numeric_facts(
        obligation.value_or_operator or evidence.text
    )
    if (required or numeric_fact) and all(
        c.statement_type == "skip" or (c.statement_type == "reference" and kind != "REFERENCE")
        for c in linked_claims
    ):
        return defect("MISSING_OBLIGATION")
    line_start = evidence.start_offset in (None, 0)
    raw_literal = obligation.value_or_operator or ""
    non_mandatory_annotation = _is_non_mandatory_annotation(obligation)
    annotation = None
    if kind in {"FACT", "CLASSIFICATION", "CONDITION", "SCOPE"} and "|" in evidence.text:
        row = _filter_annotation_row(evidence.text, raw_literal)
        row_any = row
        if row_any is None and (cells := _table_cells(evidence.text)):
            note_head = re.split(r"[（(]", cells[1], maxsplit=1)[0].strip()
            if raw_literal in {"", evidence.text, cells[1], note_head}:
                row_any = _filter_annotation_row(evidence.text, cells[1])
        if kind in {"CONDITION", "SCOPE"} and (required or excluded) and row_any:
            if excluded or not (
                kind == "CONDITION"
                and row is not None
                and not re.search(r"可选|默认|不固定", row[0][1])
                and any(c.statement_type == "filter" and c.formula for c in linked_claims)
                and all(
                    c.statement_type == "filter"
                    and c.formula
                    and _filter_formula_preserved(evidence.text, c, "")
                    and _annotation_owner(obligation, c, row, related_claims)
                    for c in linked_claims
                )
            ):
                return defect("FORMULA_OR_UNIT_DRIFT")
        if kind in {"FACT", "CLASSIFICATION"} or non_mandatory_annotation:
            annotation = row_any
            if annotation is not None and not _balanced_outer_pipes(evidence.text):
                return defect("FORMULA_OR_UNIT_DRIFT")
            if annotation is None and (
                _malformed_filter_annotation(evidence.text, raw_literal)
                or (
                    "||" in evidence.text
                    and _table_cells(evidence.text) is None
                    and re.search(r"[^|\n]+[（(][^|()（）\n]+[）)]", evidence.text)
                )
                or (
                    _malformed_filter_annotation(evidence.text, evidence.text)
                    and (
                        not raw_literal
                        or not (
                            (cells := _table_cells(evidence.text))
                            and raw_literal == cells[0]
                        )
                    )
                )
            ):
                return defect("FORMULA_OR_UNIT_DRIFT")
    if annotation is not None:
        cells, content = annotation
        if any(
            o.source_span == obligation.source_span and o.applies_to == obligation.applies_to
            and _annotation_literal(cells[1], content, o.value_or_operator)
            and {o.polarity, obligation.polarity} == {"REQUIRED", "EXCLUDED"}
            for o in (*same_claim, *companion)
        ):
            return defect("EXCEPTION_OMISSION")
        if not _filter_annotation_fact(
            annotation, linked_claims, obligation, evidence.text, related_claims
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
    if required and kind == "REFERENCE":
        for claim in linked_claims:
            if claim.statement_type == "reference" and (
                not _reference_preserved(
                    evidence.text, raw_literal, claim.assertion, line_start=line_start,
                    owner=obligation.applies_to if claim.target == obligation.applies_to else "",
                    obligation_owner=obligation.applies_to,
                    claim=claim, related=related_claims or linked_claims,
                )
                or (
                    claim.scope
                    and (
                        _extract_md_links(claim.scope)
                        or re.search(r"https?://|\S+\.md\b", claim.scope)
                    )
                    and not _reference_preserved(
                        evidence.text, raw_literal, claim.scope, line_start=line_start
                    )
                )
            ):
                return defect("MISSING_OBLIGATION")
    if kind in {"CONDITION", "FILTER"} and not _condition_links_preserved(
        evidence.text, [raw_literal, *(c.text for c in linked_claims)]
    ):
        return defect("CONDITION_OMISSION")
    placeholder = (
        kind == "NEGATION" and obligation.polarity in {"EXCLUDED", "NEUTRAL"}
        and raw_literal in {"—", "-"}
    )
    difference = (
        excluded and kind == "CLASSIFICATION"
        and _concept_difference(evidence.text, raw_literal, obligation.applies_to)
    )
    if placeholder or difference:
        # These prove structural identity only. Never manufacture an exception.
        if len(linked_claims) != 1:
            return defect("EXCEPTION_OMISSION")
        claim = linked_claims[0]
        def _has_real_field(name):
            val = getattr(claim, name, "")
            return bool(val and val != "不适用" and name not in claim.defaulted_fields)

        if (
            claim.statement_type in {"definition", "boundary", "enum"}
            and (
                _placeholder_table(evidence.text, raw_literal, obligation.applies_to, claim)
                if placeholder else claim.assertion.strip() == evidence.text.strip()
            )
            and not (claim.conditions or claim.exceptions or claim.formula or claim.filters)
            and not (
                _has_real_field("unit")
                or _has_real_field("precision")
                or _has_real_field("grain")
                or any(claim.interval)
            )
            and (placeholder or (
                (
                    not claim.scope
                    or (
                        not _NEGATIVE.search(claim.scope)
                        and not re.search(
                            r"不限|无限制|全部适用|适用|禁止|不得|排除|除外", claim.scope
                        )
                    )
                )
                and all(
                    not owner or owner == obligation.applies_to
                    for owner in (claim.target, claim.object_name)
                )
            ))
        ):
            return []
        return defect("EXCEPTION_OMISSION")
    # Compare the raw expression before projection can drop a unary sign.
    aggregate_scope = (
        kind == "SCOPE" and not excluded and len(linked_claims) == 1
        and _scope_with_aggregate(evidence.text, raw_literal.strip(), linked_claims[0])
    )
    # Project once. Reinterpreting a stripped heading or a fragment as a new line
    # would discard a leading number or arithmetic operator.
    if kind in {"CONDITION", "FILTER"} and any(
        _optional_inventory(c, obligation.polarity) for c in linked_claims
    ):
        # Some numbered markers survive Markdown projection. Validate the
        # entire inventory even when the ordinary masked comparison won't run.
        if not line_start or obligation.polarity != "OPTIONAL" or len(linked_claims) != 1:
            return defect("CONDITION_OMISSION")
        local = _optional_bullet_view(linked_claims[0], evidence.text, raw_literal)
        if local is None:
            return defect("CONDITION_OMISSION")
        linked_claims = [local]
        comparison_source = _comparison_view(local.assertion, line_start=False)
        if marked := _OPTIONAL_BULLET.fullmatch(raw_literal):
            raw_literal = marked[1]
    else:
        comparison_source = _comparison_view(evidence.text, line_start=line_start)
    # Inspect the raw prefix once, before Markdown can erase the line context.
    if (excluded or kind == "CONDITION") and (prefix := _LIST_PREFIX.match(comparison_source)):
        body = comparison_source[prefix.end():]
        if _COORDINATED_RESULT.search(body):
            if not line_start or _LIST_PREFIX.match(body):
                return defect("EXCEPTION_OMISSION" if excluded else "CONDITION_OMISSION")
            if (
                (pair := _trigger_result(body))
                and (_NEGATIVE.search(pair[0]) or "缺失" in pair[0])
                and _COORDINATED_RESULT.match(pair[1])
            ):
                comparison_source = body
    visible_source = (
        _visible_condition(comparison_source, line_start=line_start)
        if kind in {"CONDITION", "FILTER"}
        else project_markdown(comparison_source, line_start=line_start)
    )
    original = _normalize(visible_source)
    literal = _normalize(
        _visible_condition(
            comparison_source if raw_literal == evidence.text else raw_literal,
            line_start=line_start and evidence.text.startswith(raw_literal),
        ).strip()
    )
    if any(
        c.statement_type == "exception" and not c.exceptions and c.assertion != evidence.text
        for c in linked_claims
    ) and (branch := _trigger_result(original)) and (
        _NEGATIVE.search(branch[0]) or "缺失" in branch[0]
    ):
        return defect("EXCEPTION_OMISSION" if excluded else "NEGATION_INVERSION")
    raw_linked = linked_claims
    cells = _table_cells(original) if "|" in original else None
    header = ""
    if required and kind in {"CONDITION", "CLASSIFICATION"} and "|" in original and not cells:
        lines = original.splitlines()
        if len(lines) > 3 and any(
            (row := _table_cells(line)) and _ordered_items(row[0]) and literal in line
            for line in lines[2:]
        ):
            return defect("CONDITION_OMISSION")
        if len(lines) == 3:
            headers, separators, row = map(_table_cells, lines)
            if row and (items := _ordered_items(row[0])) is not None:
                if (
                    not items or not headers or not separators or len(set(headers)) != 2
                    or _TRIGGER_MARKER.match(row[0])
                    or not all(re.fullmatch(r":?-{3,}:?", part) for part in separators)
                    or literal not in (*row, *items)
                    or (literal in items and literal in row[1])
                    or not all(c.statement_type == "definition" for c in linked_claims)
                ):
                    return defect("CONDITION_OMISSION")
                header, cells = headers[0], row
                original = visible_source = lines[2]
    raw_row = evidence.text.splitlines()[-1] if header else evidence.text
    inventory = None
    if kind in {"CONDITION", "CLASSIFICATION"} and required and cells:
        inventory = _ordered_items(cells[0])
        # Strip a presentation label only after proving the exact row and cell.
        row = cells
        local = []
        for claim in linked_claims:
            labels = [re.fullmatch(r"([^：:]+)[：:]\s*(.+)", c) for c in claim.conditions]
            label = labels[0] if labels else None
            if label and claim.conditions[0] not in row and (
                (len(labels) == 1 and label[2] == row[0])
                or (claim.statement_type == "definition" and inventory)
            ):
                values = tuple(m[2] for m in labels if m and m[1] == label[1])
                if (
                    len(values) != len(labels)
                    or claim.assertion.strip() != raw_row.strip()
                    or not _ordered_antecedent(row, replace(claim, conditions=values), header)
                    or (header and label[1] != header)
                    or not (
                        claim.scope.strip() in {"", "全局", "全部", "不适用"}
                        or _safe_heading_label(claim.scope)
                    )
                    or not _safe_heading_label(label[1])
                    or re.search(r"且|并|限|只", label[1])
                    or claim.formula
                    or claim.filters
                    or claim.exceptions
                ):
                    return defect("CONDITION_OMISSION")
                claim = replace(claim, conditions=row[:1])
            local.append(claim)
        linked_claims = local
    linked_claims = [_visible_claim(c, evidence.text, visible_source) for c in linked_claims]
    related_claims = [_visible_claim(c, evidence.text, visible_source) for c in related_claims]
    if kind in {"CONDITION", "FILTER"}:
        # A verbatim assertion cannot vouch for whitespace lost in another field.
        masked = visible_source != raw_row
        compact = "".join(original.split())
        evidence_lines = [line.strip() for line in original.splitlines()] if masked else []
        anchors = [line for line in evidence_lines if literal and literal in line]
        for index, claim in enumerate(linked_claims):
            raw = raw_linked[index].assertion
            if masked and claim.conditions and (
                len(evidence_lines) > 1 or "\n" in raw
                or any(_normalize(c).strip() not in original for c in claim.conditions)
            ):
                if len(anchors) != 1:
                    return defect("CONDITION_OMISSION")
                if "\n" in raw:
                    claim = replace(claim, assertion=_visible_condition(_comparison_view(raw)))
                claim = _masked_condition_view(claim, anchors[0], literal, evidence_lines)
                if claim is None:
                    return defect("CONDITION_OMISSION")
                linked_claims[index] = claim
            for field in (*claim.conditions, *claim.filters):
                value = _normalize(field).strip()
                if value not in original and (masked or "".join(value.split()) in compact):
                    return defect("CONDITION_OMISSION")
            assertion = _normalize(claim.assertion).strip()
            if assertion not in original and "".join(assertion.split()) == compact:
                return defect("CONDITION_OMISSION")
    alternative = _PairProof.UNRELATED
    if kind == "CONDITION" and excluded:
        if len(linked_claims) == 1 and _affirmative_trigger(
            original, literal, linked_claims[0], obligation, companion, same_claim
        ):
            excluded, required = False, True
        elif (
            literal
            and not _NEGATIVE.search(literal)
            and any(
                any(
                    _contains_term(literal, term) and not _NEGATIVE.search(term)
                    for term in c.conditions
                )
                or (
                    any(e.strip() == literal for e in c.exceptions)
                    and not any(
                        _NEGATIVE.search(part)
                        and _contains_term(literal, part)
                        and part in c.assertion
                        for part in _split_top_level_clauses(original, sentences=True)
                    )
                )
                for c in linked_claims
            )
        ):
            return defect("EXCEPTION_OMISSION")
    if required and (parts := _default_override(original)) and (
        literal in parts[0] or kind in {"DEFINITION", "BOUNDARY", "CONDITION"}
        or any(parts[1] in _override_view(c).conditions for c in linked_claims)
    ):
        linked_claims = [_override_view(c) for c in linked_claims]
        # A separate boundary may spell out just the override. Pair it only
        # with an exact default under the same target, scope and interval.
        default, override, trigger = parts
        defaults = [
            c
            for c in linked_claims
            if c.statement_type == "definition"
            and c.assertion.strip(" 。.") == default
            and not c.exceptions
        ]
        normalized_claims = []
        for c in linked_claims:
            if (
                c.statement_type == "boundary"
                and _safe_heading_label(c.scope)
                and c.assertion.strip(" 。.") == override
                and c.conditions == (trigger,)
                and c.exceptions == (override,)
                and any(_same_context(d, c) for d in defaults)
            ):
                normalized_claims.append(replace(c, assertion=original))
            else:
                normalized_claims.append(c)
        linked_claims = normalized_claims
        exceptions = [c for c in linked_claims if c.exceptions]
        if not exceptions:
            return defect("EXCEPTION_OMISSION")
        if any(not any(_same_context(c, exc) for exc in exceptions) for c in linked_claims):
            return defect("NEGATION_INVERSION")
        if any(
            override in c.conditions and not _same_context(c, peer)
            for c in exceptions for peer in linked_claims
        ):
            return defect("NEGATION_INVERSION")
        if not all(_preserved_override(parts, c, require_exception=False) for c in linked_claims):
            return defect("NEGATION_INVERSION")
    if len(linked_claims) == 1:
        claim = linked_claims[0]
        if "仅代表" in original:
            member = _exclusive_member(original, claim, obligation, same_claim, companion)
            if member is _PairProof.PRESERVED:
                linked_claims = [replace(claim, exceptions=(literal,) if excluded else ())]
            elif member is _PairProof.INVALID:
                return defect("EXCEPTION_OMISSION")
        if kind in {"EXCEPTION", "SCOPE", "CONDITION", "BOUNDARY"}:
            if (
                (claim.exceptions or claim.statement_type == "boundary")
                and _paired_alternative(original, claim) is _PairProof.INVALID
            ):
                return defect("EXCEPTION_OMISSION" if excluded else "NEGATION_INVERSION")
        if kind in {"EXCEPTION", "SCOPE", "CONDITION"}:
            alternative = _scoped_alternative(original, literal, claim, related_claims)
            if alternative is _PairProof.INVALID:
                return defect("EXCEPTION_OMISSION" if excluded else "NEGATION_INVERSION")
            if alternative is _PairProof.PRESERVED:
                if (excluded and kind != "EXCEPTION") or any(
                    o.source_span == obligation.source_span
                    and o.value_or_operator == raw_literal
                    and {o.polarity, obligation.polarity} == {"REQUIRED", "EXCLUDED"}
                    for o in (*same_claim, *companion)
                ):
                    return defect("EXCEPTION_OMISSION")
                if not excluded:
                    linked_claims = [replace(claim, exceptions=())]
    if (
        cells and inventory and literal in (*cells, *inventory)
        and not _TRIGGER_MARKER.match(cells[0])
        and any(c.statement_type == "definition" for c in linked_claims)
    ):
        if not all(
            c.statement_type == "definition" and not c.formula
            and (not header or c.assertion.strip() == raw_row.strip())
            and _ordered_antecedent(cells, c, header)
            and _definition_condition_consequence_preserved(
                replace(c, conditions=cells[:1]), original=original, literal=cells[1]
            ) for c in linked_claims
        ):
            return defect("CONDITION_OMISSION")
        linked_claims = [replace(c, conditions=cells[:1]) for c in linked_claims]
    if kind in {"UNIT", "FORMULA"} and not excluded and re.search(r"\bCASE\b", original, re.I):
        linked_claims = [_case_note_view(original, c) for c in linked_claims]
    raw_claims = "\n".join(c.text for c in linked_claims)
    text = claim_text = _normalize(raw_claims)
    if not excluded and re.search(rf"粒度\s*{_GRAIN_RELATION}", original):
        for part in _split_top_level_clauses(original, sentences=True):
            if re.search(rf"粒度\s*{_GRAIN_RELATION}", part) and _contains_term(literal, part):
                if not any(
                    part in _split_top_level_clauses(_normalize(c.assertion), sentences=True)
                    and not any(part in e for e in c.exceptions)
                    for c in linked_claims
                ):
                    return defect("NEGATION_INVERSION")
    measurement_literal = False
    wildcard = kind == "UNIT" and any(
        "*" in s
        for c in linked_claims
        for s in (obligation.applies_to or "", original, c.object_name, c.assertion)
    )
    classifier = (
        kind == "UNIT"
        and not wildcard
        and _descriptive_count(
            original, literal, linked_claims, obligation.applies_to, related_claims
        )
    )
    if classifier is None:
        return defect("FORMULA_OR_UNIT_DRIFT")
    descriptive = kind in {"FACT", "DEFINITION", "SCOPE"}
    measurement = _MEASUREMENT.search(original) if descriptive else None
    if descriptive and not excluded and not measurement and "粒度" in original:
        # Commas can carry the same subject into a sibling clause. A separate
        # sentence about another subject cannot qualify this obligation.
        subject = obligation.applies_to
        for sentence in _sentences(original):
            if literal and not _contains_term(literal, sentence):
                continue
            for compound in _GRAIN_PROSE.finditer(sentence):
                if any(
                    compound[0] not in c.assertion or c.formula
                    or any(
                        getattr(c, f) not in {"", "不适用"} for f in ("unit", "grain", "precision")
                    )
                    or (
                        subject and subject in sentence[:compound.start()]
                        and literal in compound[0]
                        and _explicit_owners([c]) - {subject}
                    )
                    for c in linked_claims
                ):
                    return defect("FORMULA_OR_UNIT_DRIFT")
    if (
        measurement
        and (local := _obligation_clause(original, literal))
        and all(
            not c.formula
            and all(getattr(c, field) in {"", "不适用"} for field in ("unit", "grain", "precision"))
            and (
                (
                    kind == "FACT"
                    and not extract_numeric_facts(original)
                    and not _MEASUREMENT.search(local)
                    and _obligation_clause(_normalize(c.assertion), literal) == local
                    and not _MEASUREMENT.search(c.assertion)
                )
                or (
                    _normalize(c.assertion) == original
                    and (
                        not _MEASUREMENT.search(local)
                        or (
                            literal.casefold() not in {"grain", "precision"}
                            and all(
                                m["grain"] and m[0] == "粒度" + m["grain"]
                                and not _contains_term(literal, m[0])
                                and not _contains_term(m[0], literal)
                                for m in _MEASUREMENT.finditer(local)
                            )
                        )
                    )
                )
            )
            for c in linked_claims
        )
    ):
        # A distinct, fully preserved fact has no measurement owner to resolve.
        measurement = None
    prerequisite = None
    if not excluded and not wildcard and kind in {"UNIT", "SCOPE", "CONDITION"}:
        prerequisite = _operation_prerequisite(
            original, literal, linked_claims, obligation.applies_to, related_claims, kind
        )
        if prerequisite is False:
            return defect("CONDITION_OMISSION" if kind == "CONDITION" else "FORMULA_OR_UNIT_DRIFT")
    if kind == "UNIT" and not excluded and not wildcard and prerequisite is None:
        prerequisite = _composition_prerequisite(
            original, literal, linked_claims, obligation.applies_to
        )
        if prerequisite is None:
            prerequisite = _normalization_prerequisite(
                original, literal, linked_claims, obligation.applies_to, related_claims
            )
        if prerequisite is False:
            return defect("FORMULA_OR_UNIT_DRIFT")
    check_measurements = (
        not classifier
        and not prerequisite
        and not excluded
        and kind in {"UNIT", "FACT", "DEFINITION", "SCOPE"}
        and (
            kind == "UNIT"
            or (literal and any(c.unit == literal for c in linked_claims))
            or measurement is not None
        )
    )
    if check_measurements:
        subject = obligation.applies_to
        scalar = None
        if kind == "UNIT":
            if wildcard and (not subject or not literal or len(linked_claims) != 1):
                return defect("FORMULA_OR_UNIT_DRIFT")
            if (
                re.fullmatch(_IDENT_TOKEN, literal) and any(ch in literal for ch in "`_.")
            ) or re.search(rf"(?:使用|选择|采用)\s*`?{_IDENTIFIER}`?", original):
                return defect("FORMULA_OR_UNIT_DRIFT")
            if not subject and re.search(r"默认[^；;，,。|]*为", original):
                return defect("FORMULA_OR_UNIT_DRIFT")
            if "|" in original and not _unit_caption_valid(original, literal, linked_claims):
                return defect("FORMULA_OR_UNIT_DRIFT")
            if (
                len(linked_claims) == 1
                and subject
                and (wildcard or (literal and not _NUMBER.fullmatch(literal)))
            ):
                suffixed = _suffixed_owner(
                    original, literal, subject, linked_claims[0], related_claims
                )
                if suffixed is False:
                    return defect("FORMULA_OR_UNIT_DRIFT")
                if suffixed:
                    linked_claims = [suffixed]
                scalar = _structural_unit(
                    original, linked_claims[0], subject, literal, related_claims
                )
        if scalar is not None:
            if not scalar or "unit" in linked_claims[0].defaulted_fields:
                return defect("FORMULA_OR_UNIT_DRIFT")
            # Canonicalize both sides only in this local verification view.
            literal = scalar
            owners = [replace(linked_claims[0], unit=scalar)]
        else:
            owners = _measurement_owners(
                original, subject, linked_claims, literal if kind == "UNIT" else None
            )
        if not owners and subject:
            subject = _described_owner(original, subject, linked_claims, related_claims, literal)
            if subject:
                owners = linked_claims
        local = original if scalar else _measurement_source(original, subject, owners)
        if not owners or (_contains_term(literal, original) and not _contains_term(literal, local)):
            return defect("FORMULA_OR_UNIT_DRIFT")
        measurement = _measurement_remainder(local, literal, owners, subject)
        if measurement is None:
            return defect("FORMULA_OR_UNIT_DRIFT")
        original, measurement_literal = measurement
        # A standalone owner(unit) is fully represented by the two fields.
        # Keep every qualifier and any unproved call in the structured check.
        annotation = _UNIT_ANNOTATION.fullmatch(original.strip())
        if (
            kind == "UNIT" and annotation and annotation["unit"].strip() == literal
            and all(
                c.unit == literal and "unit" not in c.defaulted_fields
                and c.assertion.strip() == annotation["subject"]
                and annotation["subject"] in {c.target, c.object_name}
                for c in owners
            )
        ):
            original = annotation["subject"] + " " + literal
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
    cells = _table_cells(original) if "|" in original else None
    branch = _trigger_result(cells[1] if cells else original)
    negative_branch = (
        branch and not cells and (_NEGATIVE.search(branch[0]) or "缺失" in branch[0])
    )
    # Unowned, non-modal rules use the original polarity check, which also
    # accepts a bare predicate in place of the complete trigger.
    action_pair = negative_branch and _coordinated_actions(
        branch[1], allow_bare=bool(_explicit_owners(linked_claims))
    )
    coordinated = action_pair or (negative_branch and _COORDINATED_RESULT.match(branch[1]))
    if coordinated and (excluded or kind == "CONDITION" or (required and action_pair)):
        owners = _explicit_owners(linked_claims)
        competing = any(
            not _describes_target(obligation.applies_to, target, implicit=True) for target in owners
        )
        if (
            len(owners) > 1
            or competing
            or any(
                c.statement_type in {"exception", "boundary", "definition"}
                and (
                    (
                        not c.exceptions
                        and (excluded or not action_pair or c.statement_type == "exception")
                    )
                    or not _preserves_trigger(c, original, branch[0])
                )
                for c in linked_claims
            )
        ):
            return defect("EXCEPTION_OMISSION" if excluded else "CONDITION_OMISSION")
    elif (
        excluded and branch and not cells and (_NEGATIVE.search(branch[0]) or "缺失" in branch[0])
        and (
            not _NEGATIVE.search(branch[1])
            or len(_split_top_level_clauses(branch[1], sentences=True)) > 1
        )
        and any(
            c.statement_type in {"exception", "boundary"}
            and not _preserves_trigger(c, original, branch[0])
            for c in linked_claims
        )
    ):
        return defect("EXCEPTION_OMISSION")
    if not excluded and (required or check_symbolic):
        affirmative = _claims_affirmative(linked_claims)
        statements = text if affirmative == raw_claims else _normalize(affirmative)
        if (
            required and kind in {"CONDITION", "FORMULA"} and len(linked_claims) == 1
            and linked_claims[0].statement_type == "definition"
            and not (linked_claims[0].conditions or linked_claims[0].filters)
            and not linked_claims[0].formula
            and (marker := _EXCLUSION_MARKER.search(statements))
            and marker.start() and not _NEGATIVE.search(original)
        ):
            # A trailing exclusion of a different operand cannot invert an
            # affirmed condition or an entirely absent formula.
            if (
                kind == "CONDITION" and statements[:marker.start()].strip() == original.strip()
                and not _contains_term(original, statements[marker.end():])
            ):
                return defect("CONDITION_OMISSION")
            if kind == "FORMULA" and _extract_calls(original) and not _extract_calls(statements):
                return defect("FORMULA_OR_UNIT_DRIFT")
        disclosure_fact = (
            kind == "FACT" and not required and "未" in original
            and _disclosure_clause(original, literal)
        )
        if (required or disclosure_fact) and _positive_clause_inverted(
            original, literal, statements, linked_claims, related_claims,
            branch=None if cells else branch,
        ):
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
    if (
        kind == "UNIT" and not classifier and not prerequisite
        and literal and not _NUMBER.fullmatch(literal)
    ):
        unit_literal = any(c.unit == literal for c in linked_claims)
        if not unit_literal and not (not any(ch.isalnum() for ch in literal) and literal in text):
            return defect("FORMULA_OR_UNIT_DRIFT")
    formula_ast = kind == "FORMULA" and parse_formula_ast(original, allow_assignment=True)
    # Keep source text and derived facts local to this obligation.
    facts = cache(_facts)
    # Keep full-source checks for conflicting comparisons, calls and intervals.
    # Only the missing-number and missing-comparison fallbacks can use a sibling.
    structured_source = _strip_assignment(src) if formula_ast else src
    structured_claims = linked_claims
    structured_text = text
    if annotation and not excluded:
        # The complete raw row was verified before claim projection.
        structured_source = literal
        structured_text = _normalize(literal)
        structured_claims = [SemanticClaimView("filter", structured_text)]
    if (
        aggregate_scope and src == literal
        and any(not name.isascii() for _, name, _ in facts(literal)[1])
    ):
        # Keep the local note comparison intact after proving the only other expression.
        structured_claims = [replace(linked_claims[0], assertion=literal, formula="")]
        structured_text = structured_claims[0].text
    errors = plain_structured_defects(
        structured_source,
        structured_text,
        intervals=claim_intervals(linked_claims) if "-" in src else None,
        allow_subset=not literal,
        source_facts=facts(structured_source),
        candidate_facts=facts(structured_text),
        claims=structured_claims,
        raw_source=(
            original
            if not aggregate_scope
            and src == literal
            and src.strip() != original.strip()
            and "|" not in original
            and facts(src)[1]
            else None
        ),
        heading_lines=(
            evidence.text if line_start and structured_source == visible_source else "",
            "",
        ),
    )
    if errors:
        return [d.model_copy(update={"quote": obligation.source_span}) for d in errors]
    populated_filter = (
        kind in {"FORMULA", "FILTER", "CONDITION"}
        and any(c.statement_type == "filter" and c.formula for c in linked_claims)
        and any(name.isascii() for _, name, _ in _extract_calls(original))
    )
    if populated_filter and not all(
        c.statement_type == "filter"
        and _filter_formula_preserved(original, c, literal if kind == "FORMULA" else "")
        for c in linked_claims
    ):
        return defect("FORMULA_OR_UNIT_DRIFT")
    if kind == "FORMULA":
        if not populated_filter and not _formula_preserved(
            original,
            literal,
            linked_claims,
            related_claims or linked_claims,
            formula_ast,
            facts,
            visible_source=visible_source,
            applies_to=obligation.applies_to,
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
        formulas = "\n".join(c.formula for c in linked_claims if c.formula)
        if formulas:
            text = _normalize(formulas)
    # A proven predicate and its explicitly structured note already establish
    # both cells. The definition-row fallback expects a different relationship.
    filter_note = bool(
        populated_filter and cells and literal and literal in cells[1]
        and all(literal in c.conditions for c in linked_claims)
    )
    selection = trigger_proved = False
    if kind in {"CONDITION", "FILTER"} and not excluded:
        if cells and _SELECTION_CELL.fullmatch(cells[0]):
            options = _identifiers(cells[0])
            if not options or not literal or literal not in original or not all(
                _selection_preserved(c, cells, options) for c in linked_claims
            ):
                return defect("CONDITION_OMISSION")
            selection = True
        elif cells and (options := _trailing_choice(cells, literal)) and any(
            c.statement_type == "filter" for c in linked_claims
        ):
            if not all(_filter_choice_preserved(c, cells, options, literal) for c in linked_claims):
                return defect("CONDITION_OMISSION")
            selection = True
        elif kind == "CONDITION" and literal:
            relationship = cells[1] if cells else original
            rel_clauses = _split_top_level_clauses(
                relationship, sentences=True, split_commas=False
            )
            if any(len(_TRIGGER_MARKER.findall(c)) > 1 for c in rel_clauses):
                return defect("CONDITION_OMISSION")
            if cells and _TRIGGER_MARKER.match(cells[0]):
                if len(_TRIGGER_MARKER.findall(cells[0])) != 1 or _TRIGGER_MARKER.search(cells[1]):
                    return defect("CONDITION_OMISSION")
                if literal in cells[0] and not all(
                    _preserves_trigger(c, original, cells[0]) for c in linked_claims
                ):
                    return defect("CONDITION_OMISSION")
            if branch and any(literal in part for part in branch):
                if not all(
                    _preserves_trigger(c, original, branch[0]) for c in linked_claims
                ):
                    return defect("CONDITION_OMISSION")
                trigger_proved = True
    if (
        kind == "CONDITION"
        and not (selection or trigger_proved or filter_note or annotation)
        and not excluded
        and literal
        and "|" in original
        and any(
            len(cells := row.strip().strip("|").split("|")) >= 2
            and (
                cells[1].strip() == literal
                or (
                    re.match(rf"{re.escape(literal)}，?[并且]", cells[1].strip())
                    and any(c.statement_type == "definition" for c in linked_claims)
                )
                or (
                    _contains_term(literal, cells[1])
                    and any(literal in c.conditions for c in linked_claims)
                )
            )
            for row in original.splitlines()
        )
    ):
        if not _table_cells(original) or not all(
            _definition_condition_consequence_preserved(c, original=original, literal=literal)
            or _table_measurement_qualification(c, original=original, literal=literal)
            for c in linked_claims
        ):
            return defect("CONDITION_OMISSION")
    numeric_predicate = kind == "CONDITION" and literal_numbers and not excluded and not annotation
    if numeric_predicate:
        text = _structured_predicates(linked_claims, visible_source, original)
        if not text:
            return defect("FORMULA_OR_UNIT_DRIFT")
    if excluded or (required and kind in {"CONDITION", "FILTER"}):
        if not numeric_predicate:
            text = original if trigger_proved else _constraint_text(
                linked_claims, excluded, visible_source, original
            )
        code = "EXCEPTION_OMISSION" if excluded else "CONDITION_OMISSION"
        if not text or (
            excluded
            and alternative is not _PairProof.PRESERVED
            and not _NEGATIVE.search(text)
            and not any(c.exceptions for c in linked_claims)
            and not (
                branch and "缺失" in branch[0] and not cells
                and all(c.statement_type == "exception" and _preserves_trigger(
                    c, original, branch[0]
                ) for c in linked_claims)
            )
        ):
            return defect(code)
        if (
            kind == "CONDITION"
            and not excluded
            and "|" in original
            and literal
            and not literal_numbers
            and literal not in text
            and any(c.statement_type == "definition" for c in linked_claims)
        ):
            if not all(
                _definition_condition_consequence_preserved(c, original=original, literal=literal)
                for c in linked_claims
            ):
                return defect(code)
            text = _normalize(linked_claims[0].assertion)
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
    if kind == "CONDITION" and not excluded and numbers and not literal_numbers:
        local = _obligation_clause(original, literal)
        unmarked_ok = (
            required
            and not literal.endswith("时")
            and bool(
                (unmarked := _numeric_consequence(original, literal, allow_unmarked=True))
                and _consequence_corroborated(
                    literal,
                    extract_numeric_facts(unmarked[len(literal) :]),
                    obligation,
                    same_claim,
                    companion,
                )
            )
        )
        if required and (
            result := _numeric_consequence(original, literal, allow_unmarked=unmarked_ok)
        ):
            if not all(
                literal in c.conditions
                and _numeric_consequence(
                    _normalize(c.assertion), literal, allow_unmarked=unmarked_ok
                )
                == result
                for c in linked_claims
            ):
                return defect("FORMULA_OR_UNIT_DRIFT")
            text = _normalize(linked_claims[0].assertion)
        elif (
            local
            and local.startswith(literal)
            and re.search(r"[=<>≤≥≠].*时", local[len(literal) :])
        ):
            text = _structured_predicates(linked_claims, visible_source, original)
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
