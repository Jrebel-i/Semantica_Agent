"""Deterministic checks on independently inventoried semantic dimensions."""

import re
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal

from .contracts import AuditDefect, ObligationItem
from .grounding import (
    _CALENDAR_PARTS,
    _COMPARISON,
    _extract_calls,
    _facts,
    _strip_assignment,
    extract_calendar_date_list,
    extract_calendar_dates,
    extract_numeric_facts,
    parse_formula_ast,
    structured_defects,
)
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

    @classmethod
    def from_rule(cls, rule, physical=None):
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
        )

    @property
    def text(self):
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
_NEGATIVE = re.compile(
    r"不|未|无|非|禁止|除外|排除|剔除|以外|!=|<>|≠|\b(?:no|not|never|exclude\w*|except\w*|unless|without|omit\w*|forbidden|prohibited)\b",
    re.I,
)
_EXCLUSION_MARKER = re.compile(
    r"除外|排除|剔除|以外|禁止|不含|不计入|不统计|不纳入|\b(?:exclude\w*|except\w*|omit\w*|without|forbidden|prohibited)\b",
    re.I,
)
_EXC_COND_PREFIX = re.compile(r"^(?:如果|若是|若|当|凡是|凡|对于|针对)+")
_EXC_COND_SUFFIX = re.compile(r"(?:的情况下|情况下|情形下|条件下|的时候|情况|情形|条件|时候|时)+$")
_PREDICATE_NEGATOR = re.compile(r"不|未|无|非|!=|<>|≠|\b(?:no|not|never|unless)\b", re.I)
_NUMERIC_COMPARAND = r"(?=\s*[+-]?\d)"
_COMPARATORS = (
    (r"不得低于|不得小于|不得少于|不得早于|不低于|不小于|不少于|不早于", ">="),
    (r"不得高于|不得大于|不得超过|不得晚于|不高于|不大于|不超过|不晚于", "<="),
    (r"(?:≥|至少|大于或等于|大于等于|\b(?:at least|no less than))" + _NUMERIC_COMPARAND, ">="),
    (r"(?:≤|至多|小于或等于|小于等于|\b(?:at most|no more than))" + _NUMERIC_COMPARAND, "<="),
    (r"(?:大于|高于|晚于|超过|\b(?:more|greater) than)" + _NUMERIC_COMPARAND, ">"),
    (r"(?:小于|低于|早于|\bless than)" + _NUMERIC_COMPARAND, "<"),
)
_SYMBOLIC_COMPARATORS = (
    (
        r"≥|不得低于|不得小于|不得少于|不得早于|不低于|不小于|不少于|不早于|"
        r"大于或等于|大于等于|至少|\b(?:at least|no less than)\b",
        ">=",
    ),
    (
        r"≤|不得高于|不得大于|不得超过|不得晚于|不高于|不大于|不超过|不晚于|"
        r"小于或等于|小于等于|至多|\b(?:at most|no more than)\b",
        "<=",
    ),
    (r"大于|高于|晚于|超过|\b(?:more|greater) than\b", ">"),
    (r"小于|低于|早于|\bless than\b", "<"),
)
_QUOTED_LIT = re.compile(r"'(?:''|[^'])*'|\"(?:\"\"|[^\"])*\"")
_SYMBOLIC_OP = re.compile(r">=|<=|(?<![<>!])>(?!=)|(?<![<>!])<(?!=)")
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
_FULLWIDTH_CMP = str.maketrans({"＞": ">", "＜": "<", "＝": "="})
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


def _extract_md_links(text):
    if "[" not in text or "]" not in text or "(" not in text or ")" not in text:
        return []
    match_paren = {}
    stack = []
    for idx, ch in enumerate(text):
        if ch in "\r\n":
            stack.clear()
        elif ch == "(":
            stack.append(idx)
        elif ch == ")" and stack:
            match_paren[stack.pop()] = idx
    links = []
    i = 0
    n = len(text)
    while i < n:
        open_b = text.find("[", i)
        if open_b == -1:
            break
        close_b = text.find("]", open_b + 1)
        if close_b == -1:
            break
        label = text[open_b + 1 : close_b]
        if "\n" in label or "\r" in label:
            i = (
                max(text.rfind("\n", open_b + 1, close_b), text.rfind("\r", open_b + 1, close_b))
                + 1
            )
            continue
        if "[" in label:
            i = text.rfind("[", open_b + 1, close_b)
            continue
        if close_b + 1 >= n or text[close_b + 1] != "(":
            i = close_b + 1
            continue
        close_p = match_paren.get(close_b + 1)
        if close_p is not None:
            url = text[close_b + 2 : close_p]
            if label and url:
                links.append((label, url))
            i = close_p + 1
        else:
            i = close_b + 2
    return links


def _normalize(text):
    text = text.translate(_FULLWIDTH_CMP)
    for pattern, op in _COMPARATORS:
        text = re.sub(pattern, op, text, flags=re.I)
    return text


def _claim_affirmative(claim):
    return "\n".join(
        v for v in (claim.assertion, claim.formula, *claim.conditions, *claim.filters) if v
    )


def _claims_affirmative(claims):
    return "\n".join(part for c in claims if (part := _claim_affirmative(c)))


def _strip_outer_parens(expr):
    expr = expr.strip()
    while len(expr) >= 2:
        if expr[0] == "(" and expr[-1] == ")":
            open_ch, close_ch = "(", ")"
        elif expr[0] == "（" and expr[-1] == "）":
            open_ch, close_ch = "（", "）"
        else:
            break
        n = len(expr)
        leading = 0
        while leading < n // 2 and expr[leading] == open_ch and expr[n - 1 - leading] == close_ch:
            leading += 1
        bal = 0
        min_bal = 0
        for ch in expr[leading : n - leading]:
            if ch == open_ch:
                bal += 1
            elif ch == close_ch:
                bal -= 1
                if bal < min_bal:
                    min_bal = bal
        peel = min(leading, leading + min_bal) if bal == 0 else 0
        if peel <= 0:
            break
        expr = expr[peel : n - peel].strip()
    return expr


def _canonical_calendar_date(value: str) -> str | None:
    match = _CALENDAR_PARTS.fullmatch(value)
    if not match:
        return None
    year, _, month, day = match.groups()
    return f"{int(year):04d}-{int(month):02d}-{int(day):02d}"


def _scan_left_operand(text, pos):
    i = pos
    while i > 0 and text[i - 1] in " \t":
        i -= 1
    end = i
    if end == 0:
        return ""
    if text[end - 1] == "）":
        depth = 0
        j = end - 1
        while j >= 0:
            if text[j] in "\r\n":
                return ""
            if text[j] == "）":
                depth += 1
            elif text[j] == "（":
                depth -= 1
                if depth == 0:
                    if j == 0 or text[j - 1] in _OP_STOP_CHARS:
                        return _strip_outer_parens(
                            text[j:end].replace("（", "(").replace("）", ")")
                        )
                    if not text[j - 1].isascii():
                        end = j
                    break
            j -= 1
        else:
            return ""
    depth_a = 0
    depth_fw = 0
    j = end
    while j > 0:
        ch = text[j - 1]
        if ch in "\r\n":
            break
        if ch == ")":
            depth_a += 1
            j -= 1
            continue
        if ch == "(":
            if depth_a == 0:
                break
            depth_a -= 1
            j -= 1
            continue
        if ch == "）":
            depth_fw += 1
            j -= 1
            continue
        if ch == "（":
            if depth_fw == 0:
                break
            depth_fw -= 1
            j -= 1
            continue
        if depth_a == 0 and depth_fw == 0 and ch in _OP_STOP_CHARS:
            break
        j -= 1
    if depth_a != 0 or depth_fw != 0:
        return ""
    raw = _strip_outer_parens(
        re.sub(r"[ \t]+", "", text[j:end]).replace("（", "(").replace("）", ")")
    )
    raw = _strip_outer_parens(_LEADING_PROSE_PREFIX.sub("", raw))
    canonical_date = _canonical_calendar_date(raw) if raw else None
    if canonical_date is not None:
        return canonical_date
    if not raw or (_NUMERIC_TOKEN.match(raw) and not _DATE.fullmatch(raw)):
        return ""
    return raw


def _peek_parens_before_math(text, start):
    n = len(text)
    p = start
    groups = 0
    while p < n and text[p] in "(（":
        open_ch = text[p]
        close_ch = ")" if open_ch == "(" else "）"
        depth = 1
        p += 1
        while p < n and depth > 0:
            if text[p] in "\r\n":
                return False
            if text[p] == open_ch:
                depth += 1
            elif text[p] == close_ch:
                depth -= 1
            p += 1
        if depth != 0:
            return False
        groups += 1
        while p < n and text[p] in " \t":
            p += 1
    return groups > 0 and p < n and text[p] in "+-*/×÷%"


def _scan_right_operand(text, pos):
    n = len(text)
    i = pos
    while i < n and text[i] in " \t":
        i += 1
    if i >= n:
        return ""
    depth_a = 0
    depth_fw = 0
    j = i
    while j < n:
        ch = text[j]
        if ch in "\r\n":
            break
        if ch == "(":
            depth_a += 1
            j += 1
            continue
        if ch == ")":
            if depth_a == 0:
                break
            depth_a -= 1
            j += 1
            continue
        if ch in " \t" and depth_a == 0 and depth_fw == 0:
            k = j
            while k < n and text[k] in " \t":
                k += 1
            if k < n and text[k] in "(（" and _peek_parens_before_math(text, k):
                j = k
                continue
            break
        if ch == "（":
            if (
                depth_a == 0
                and depth_fw == 0
                and j > i
                and not text[i:j].isascii()
                and not _peek_parens_before_math(text, j)
            ):
                break
            depth_fw += 1
            j += 1
            continue
        if ch == "）":
            if depth_fw == 0:
                break
            depth_fw -= 1
            j += 1
            continue
        if depth_a == 0 and depth_fw == 0 and ch in _OP_STOP_CHARS:
            break
        j += 1
    if depth_a != 0 or depth_fw != 0:
        return ""
    raw = re.sub(r"[ \t]+", "", text[i:j]).replace("（", "(").replace("）", ")")
    return _strip_outer_parens(raw)


def _split_top_level_clauses(text):
    clauses = []
    start = 0
    depth = 0
    quote = None
    for idx, ch in enumerate(text):
        if quote:
            if ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
        elif ch in "(（":
            depth += 1
        elif ch in ")）" and depth > 0:
            depth -= 1
        elif depth == 0 and ch in "，,；;。\n":
            part = text[start:idx].strip()
            if part:
                clauses.append(part)
            start = idx + 1
    tail = text[start:].strip()
    if tail:
        clauses.append(tail)
    return clauses


def _symbolic_comparisons(text):
    cleaned = _QUOTED_LIT.sub(" ", text).replace("`", "").translate(_FULLWIDTH_CMP)
    for pattern, op in _SYMBOLIC_COMPARATORS:
        cleaned = re.sub(pattern, op, cleaned, flags=re.I)
    if not _SYMBOLIC_OP.search(cleaned):
        return []
    cleaned = _CALL_SPACE.sub("", _MATH_SPACE.sub(r"\1", cleaned))
    items = []
    has_raw = False
    for match in _SYMBOLIC_OP.finditer(cleaned):
        op = match.group(0)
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


def _symbolic_preserved(orig_items, cand_items, cand_numeric_ops=(), orig_dates=()):
    if not orig_items:
        return True
    orig_unique = list(dict.fromkeys(orig_items))
    cand_unique = list(dict.fromkeys(cand_items))
    expanded = [(s, o, r, False) for s, o, r, _ in cand_unique]
    for c_subj, c_op, c_rhs, _ in cand_unique:
        if c_subj and c_rhs and c_op in _FLIP_OP:
            expanded.append((c_rhs, _FLIP_OP[c_op], c_subj, True))
    exact_expanded = {(s, o, r) for s, o, r, _ in expanded}
    unflipped_ops = {op for _, op, _, _ in cand_unique} | set(cand_numeric_ops)
    cand_ops = {op for _, op, _, _ in expanded} | set(cand_numeric_ops)
    if not cand_ops:
        return False
    orig_ops = {op for _, op, _, _ in orig_unique}
    orig_date_set = set(orig_dates)
    by_op = {}
    by_op_subj = {}
    by_op_rhs = {}
    by_op_subj_ascii = {}
    by_op_rhs_ascii = {}
    by_op_subj_bg = {}
    by_op_subj_tg = {}
    subj_entries_by_sig = {}
    by_op_rhs_bg = {}
    by_op_rhs_tg = {}
    rhs_entries_by_sig = {}
    unflipped_non_ascii_ops = set()
    unflipped_date_ops = set()
    for c_subj, c_op, c_rhs, flipped in expanded:
        entry = (c_subj, c_rhs, flipped)
        by_op.setdefault(c_op, []).append(entry)
        if c_subj:
            by_op_subj.setdefault((c_op, c_subj), []).append(entry)
            lead_s = _ASCII_OPERAND.match(c_subj)
            if lead_s:
                by_op_subj_ascii.setdefault((c_op, lead_s.group(0)), []).append(entry)
            sig = (c_op, tuple(_DIGITS.findall(c_subj)))
            subj_entries_by_sig.setdefault(sig, {}).setdefault(c_subj, []).append(entry)
            for idx in range(len(c_subj) - 1):
                by_op_subj_bg.setdefault((sig, c_subj[idx : idx + 2]), []).append(entry)
            for idx in range(len(c_subj) - 2):
                by_op_subj_tg.setdefault((sig, c_subj[idx : idx + 3]), []).append(entry)
        if c_rhs:
            by_op_rhs.setdefault((c_op, c_rhs), []).append(entry)
            lead_r = _ASCII_OPERAND.match(c_rhs)
            if lead_r:
                by_op_rhs_ascii.setdefault((c_op, lead_r.group(0)), []).append(entry)
            sig = (c_op, tuple(_DIGITS.findall(c_rhs)))
            rhs_entries_by_sig.setdefault(sig, {}).setdefault(c_rhs, []).append(entry)
            for idx in range(len(c_rhs) - 1):
                by_op_rhs_bg.setdefault((sig, c_rhs[idx : idx + 2]), []).append(entry)
            for idx in range(len(c_rhs) - 2):
                by_op_rhs_tg.setdefault((sig, c_rhs[idx : idx + 3]), []).append(entry)
        if not flipped and c_subj and c_rhs and not _ASCII_OPERAND.match(c_subj):
            if not _ASCII_OPERAND.match(c_rhs):
                unflipped_non_ascii_ops.add(c_op)
            elif _DATE.fullmatch(c_rhs) and c_rhs in orig_date_set:
                unflipped_date_ops.add(c_op)
    subj_ac_cache = {}
    rhs_ac_cache = {}
    for subj, op, rhs, rhs_is_call in orig_unique:
        if not subj and not rhs:
            if op not in unflipped_ops:
                return False
            continue
        if op not in cand_ops:
            return False
        if (subj, op, rhs) in exact_expanded:
            continue
        subj_non_ascii = bool(subj and any(ord(ch) > 127 for ch in subj))
        rhs_non_ascii = bool(rhs and any(ord(ch) > 127 for ch in rhs))
        subj_ascii = bool(subj and subj.isascii() and _ASCII_OPERAND.fullmatch(subj))
        rhs_ascii = bool(rhs and rhs.isascii() and _ASCII_OPERAND.fullmatch(rhs))
        if not (subj_non_ascii or rhs_non_ascii or subj_ascii or rhs_ascii):
            continue
        if subj_ascii and rhs_ascii:
            opp = _FLIP_OP.get(op)
            has_unexplained_opposite = bool(
                opp
                and opp not in orig_ops
                and (opp in unflipped_non_ascii_ops or opp in unflipped_date_ops)
            )
            has_unknown_cand_date = bool(
                orig_date_set
                and any(
                    _DATE.fullmatch(c_r or "") and c_r not in orig_date_set
                    for _, _, c_r, _ in cand_unique
                )
            )
            if (
                not has_unexplained_opposite
                and not has_unknown_cand_date
                and (op in unflipped_non_ascii_ops or (rhs_is_call and op in unflipped_date_ops))
            ):
                continue
        candidate_plans = []
        if subj_ascii:
            candidate_plans.append([by_op_subj_ascii.get((op, subj), ())])
        elif subj_non_ascii and _NON_ASCII_MATH.search(subj):
            candidate_plans.append([by_op_subj.get((op, subj), ())])
        elif subj_non_ascii and len(subj) >= 2:
            sig = (op, tuple(_DIGITS.findall(subj)))
            if len(subj) >= 3:
                tgs = [subj[idx : idx + 3] for idx in range(len(subj) - 2)]
                rarest_bucket = min((by_op_subj_tg.get((sig, g), ()) for g in tgs), key=len)
            else:
                bgs = [subj[idx : idx + 2] for idx in range(len(subj) - 1)]
                rarest_bucket = min((by_op_subj_bg.get((sig, g), ()) for g in bgs), key=len)
            plan = [rarest_bucket]
            if sig in subj_entries_by_sig:
                ac = subj_ac_cache.get(sig)
                if ac is None:
                    ac = _build_ac(subj_entries_by_sig[sig])
                    subj_ac_cache[sig] = ac
                plan.extend(_ac_substring_buckets(ac, subj))
            candidate_plans.append(plan)
        if rhs_ascii:
            candidate_plans.append([by_op_rhs_ascii.get((op, rhs), ())])
        elif rhs_non_ascii and _NON_ASCII_MATH.search(rhs):
            candidate_plans.append([by_op_rhs.get((op, rhs), ())])
        elif rhs_non_ascii and len(rhs) >= 2:
            sig = (op, tuple(_DIGITS.findall(rhs)))
            if len(rhs) >= 3:
                tgs = [rhs[idx : idx + 3] for idx in range(len(rhs) - 2)]
                rarest_bucket = min((by_op_rhs_tg.get((sig, g), ()) for g in tgs), key=len)
            else:
                bgs = [rhs[idx : idx + 2] for idx in range(len(rhs) - 1)]
                rarest_bucket = min((by_op_rhs_bg.get((sig, g), ()) for g in bgs), key=len)
            plan = [rarest_bucket]
            if sig in rhs_entries_by_sig:
                ac = rhs_ac_cache.get(sig)
                if ac is None:
                    ac = _build_ac(rhs_entries_by_sig[sig])
                    rhs_ac_cache[sig] = ac
                plan.extend(_ac_substring_buckets(ac, rhs))
            candidate_plans.append(plan)
        if candidate_plans:
            buckets = min(candidate_plans, key=lambda p: sum(len(b) for b in p))
        else:
            buckets = [
                by_op_subj.get((op, subj), ()),
                by_op_rhs.get((op, rhs), ()),
                by_op.get(op, ()),
            ]
        matched = False
        for bucket in buckets:
            for c_subj, c_rhs, _ in bucket:
                if subj_non_ascii:
                    subj_ok = _non_ascii_operand_matches(subj, c_subj)
                elif subj_ascii:
                    subj_ok = _ascii_operand_matches(subj, c_subj)
                else:
                    subj_ok = True
                if rhs_non_ascii:
                    rhs_ok = _non_ascii_operand_matches(rhs, c_rhs)
                elif rhs_ascii:
                    rhs_ok = _ascii_operand_matches(rhs, c_rhs)
                else:
                    rhs_ok = True
                if subj_ok and rhs_ok:
                    matched = True
                    break
            if matched:
                break
        if not matched:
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


def _reference_preserved(original, literal, text):
    src = literal or original
    src_nums = _numbers(src)
    if src_nums and not src_nums <= _numbers(text):
        return False
    links = _extract_md_links(src) or _extract_md_links(original)
    if links:
        cand_links = _extract_md_links(text)
        cand_urls = {url.strip() for _, url in cand_links}
        cand_urls_by_label = {}
        for c_lbl, c_url in cand_links:
            cand_urls_by_label.setdefault(c_lbl.strip(), set()).add(c_url.strip())
        stripped_text = _REF_INTRO.sub(" ", text)
        ref_tokens = [tok for tok in _REF_TOKEN_SEP.split(stripped_text) if tok]
        cand_paths = {
            _LEADING_DOT_SLASH.sub("", tok) for tok in ref_tokens if "/" in tok and tok.strip("/")
        }
        cand_files = {tok.rsplit("/", 1)[-1] for tok in ref_tokens if _FILE_TOKEN.fullmatch(tok)}
        orig_clean = _clean_phrase(original)
        orig_parts = {tok.casefold() for tok in _PHRASE_PUNCT.split(original) if tok}
        text_low = text.casefold()
        cand_parts = {tok.casefold() for tok in _PHRASE_PUNCT.split(stripped_text) if tok}
        cand_unknown_checked = None
        for label, url in links:
            lbl = label.strip()
            raw_url = url.strip()
            rel_url = _LEADING_DOT_SLASH.sub("", raw_url)
            filename = raw_url.rsplit("/", 1)[-1].strip()
            stem = filename.rsplit(".", 1)[0].strip()
            if cand_links:
                if raw_url not in cand_urls:
                    return False
                if lbl in cand_urls_by_label and raw_url not in cand_urls_by_label[lbl]:
                    return False
                continue
            if cand_paths:
                if rel_url not in cand_paths:
                    return False
                continue
            if cand_files:
                if filename not in cand_files:
                    return False
                continue
            stem_low = stem.casefold()
            if stem_low and (
                (stem_low in text_low and _contains_term(stem, text))
                if stem.isascii()
                else (stem_low in cand_parts or stem_low in text_low)
            ):
                continue
            lbl_low = lbl.casefold()
            if lbl_low and (
                (lbl_low in text_low and _contains_term(lbl, text))
                if lbl.isascii()
                else (lbl_low in cand_parts or lbl_low in text_low)
            ):
                if cand_unknown_checked is None:
                    cand_unknown_checked = any(
                        tok not in orig_parts and tok not in orig_clean
                        for tok in cand_parts
                        if len(tok) >= 2
                    )
                if not cand_unknown_checked:
                    continue
            return False
        return True
    cleaned = _REF_INTRO.sub(" ", src)
    cleaned = _PHRASE_PUNCT.sub(" ", cleaned).strip()
    if not cleaned:
        return bool(text.strip())
    codes = _CODE_TOKEN.findall(cleaned)
    if codes and not any(ord(ch) > 127 for ch in cleaned):
        return all(_contains_term(code, text) for code in codes)
    compact = _clean_phrase(cleaned)
    return bool(compact) and _contains_term(compact, _clean_phrase(text))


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


def _numbers(text):
    return extract_numeric_facts(text)


_QUALIFIED_OPERAND = re.compile(
    r"(?:仅限|排除|剔除|不含|非|\b(?:only|exclude|except)\s+)([^\W\d_]+)"
    r"|(?<![^\W\d_])([^\W\d_]+?)(?:除外|以外)",
    re.I,
)


def _constraint_operands(text):
    return {(before or after).casefold() for before, after in _QUALIFIED_OPERAND.findall(text)}


def _constraint_text(claims, excluded, evidence):
    values = []
    for claim in claims:
        values.extend(claim.exceptions if excluded else claim.conditions)
        if claim.statement_type in {"exception", "boundary", "filter", "enum"}:
            values.append(claim.assertion)
        values.extend(f for f in claim.filters if f in evidence.text)
    return _normalize("\n".join(values))


_START = re.compile(
    r"(?:自|从)\s*\d{4}[/-]\d{1,2}[/-]\d{1,2}|起|开始|生效|\b(?:since|from|starting)\b", re.I
)
_END = re.compile(r"截至|截止|至.*止|\b(?:until|through|before|effective\s+to)\b", re.I)
_HISTORICAL = re.compile(r"历史|曾经|已下线|\b(?:historical|formerly|previously)\b", re.I)
_CURRENT = re.compile(r"当前|现行|目前|\b(?:current(?:ly)?|now)\b", re.I)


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
    if (
        _HISTORICAL.search(original)
        and not _CURRENT.search(original)
        and _CURRENT.search(text)
        and not _HISTORICAL.search(text)
    ) or (
        _CURRENT.search(original)
        and not _HISTORICAL.search(original)
        and _HISTORICAL.search(text)
        and not _CURRENT.search(text)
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


def _subjects(text, comparison):
    subjects = set()
    for m in _COMPARISON.finditer(text):
        if (m[1], Decimal(m[2]), m[3] or "") == comparison:
            subject = re.search(r"[\w.]+$", text[: m.start()].rsplit("\n", 1)[-1].rstrip())
            if subject:
                subjects.add(subject[0].casefold())
    return subjects


def _comparisons_preserved(
    original, literal, numbers, text, *, single_claim=True, combined_text=""
):
    expected = _facts(literal)[0]
    orig_facts = _facts(original)[0]
    cand_facts = _facts(text)[0]
    if not expected and not _alphanumeric_code_literal(literal):
        candidates = {fact for fact in orig_facts if not numbers or fact[1:] in numbers}
        if len(candidates) == 1 or (single_claim and not literal and candidates):
            expected = candidates
    if orig_facts and cand_facts and not cand_facts <= orig_facts:
        return False
    if not expected <= cand_facts:
        return False
    if not literal and orig_facts and combined_text and not orig_facts <= _facts(combined_text)[0]:
        return False
    check_facts = expected or (orig_facts & cand_facts)
    for fact in check_facts:
        before = _subjects(literal, fact) or _subjects(original, fact)
        after = _subjects(text, fact)
        if not before or not after:
            continue
        if not literal and single_claim and len(before) > 1:
            if not all(any(a in b or b in a for a in after) for b in before):
                return False
        elif not any(a in b or b in a for a in before for b in after):
            return False
        if not literal and not single_claim and combined_text and len(before) > 1:
            after_all = _subjects(combined_text, fact)
            if after_all and not all(any(a in b or b in a for a in after_all) for b in before):
                return False
    return True


_CLAUSE_SEP = re.compile(r"[，,；;。.\n]+")


def _positive_clause_inverted(original, literal, statements, linked_claims):
    positive_only = not _NEGATIVE.search(original)
    if positive_only:
        if _NEGATIVE.search(statements):
            return True
        if any(c.statement_type != "exception" and not c.exceptions for c in linked_claims):
            return False
        pos_clauses = [c.strip() for c in _CLAUSE_SEP.split(original) if c.strip()] or [original]
        neg_clauses = []
    else:
        src_clauses = [c.strip() for c in _CLAUSE_SEP.split(original) if c.strip()]
        pos_clauses = [c for c in src_clauses if not _NEGATIVE.search(c)]
        neg_clauses = [c for c in src_clauses if _NEGATIVE.search(c)]
    if not pos_clauses:
        return False
    if all(c.statement_type == "exception" for c in linked_claims):
        return True
    positive_facts = [
        (fact, _subjects(clause, fact)) for clause in pos_clauses for fact in _facts(clause)[0]
    ]
    neg_ops = set().union(*(_constraint_operands(c) for c in neg_clauses)) if neg_clauses else set()
    pos_ops = set().union(*(_constraint_operands(c) for c in pos_clauses)) - neg_ops

    def hits_positive(clause_text):
        clause_facts = _facts(clause_text)[0]
        for fact, before in positive_facts:
            if fact in clause_facts:
                after = _subjects(clause_text, fact)
                if not before or not after or any(a in b or b in a for a in before for b in after):
                    return True
        if pos_ops:
            clause_ops = _constraint_operands(clause_text) - neg_ops
            if clause_ops and any(a in b or b in a for a in pos_ops for b in clause_ops):
                return True
            if positive_only and any(_contains_term(op, clause_text) for op in pos_ops):
                return True
        return False

    pos_phrases = (
        {p for p in (*pos_clauses, literal or "") if len(_clean_phrase(p)) >= 2}
        if positive_only
        else set()
    )

    orig_clean = _clean_phrase(original) if positive_only else ""
    orig_sym_pos = _symbolic_comparisons(original) if positive_only else []
    orig_dates_pos = extract_calendar_date_list(original) if positive_only else ()

    def exception_steals_phrase(claim):
        if not positive_only:
            return False
        affirmative = _claim_affirmative(claim)
        affirmative_clean = _clean_phrase(affirmative)
        for phrase in pos_phrases:
            norm_phrase = _clean_phrase(phrase)
            in_affirmative = _contains_term(norm_phrase, affirmative_clean) or _contains_term(
                phrase.strip(), affirmative
            )
            for exc in claim.exceptions:
                if _contains_term(norm_phrase, _clean_phrase(exc)) or _contains_term(
                    phrase.strip(), exc
                ):
                    exc_body = _EXCLUSION_MARKER.sub(" ", exc).strip()
                    if not in_affirmative or not _PREDICATE_NEGATOR.search(exc_body):
                        return True
        for exc in claim.exceptions:
            if orig_sym_pos and _symbolic_preserved(
                orig_sym_pos, _symbolic_comparisons(exc), orig_dates=orig_dates_pos
            ):
                return True
            norm_exc = _normalize(exc)
            excl_stripped = _EXCLUSION_MARKER.sub(" ", exc).strip()
            excl_punct_stripped = _PHRASE_PUNCT.sub(" ", excl_stripped).strip()
            cond_stripped = _EXC_COND_PREFIX.sub(
                "", _EXC_COND_SUFFIX.sub("", excl_punct_stripped).strip()
            ).strip()
            for variant in (exc.strip(), norm_exc.strip(), excl_stripped, cond_stripped):
                exc_clean = _clean_phrase(variant)
                if not exc_clean or (len(exc_clean) == 1 and exc_clean in _SINGLE_CHAR_PARTICLES):
                    continue
                if len(exc_clean) == 1 and variant.isascii() and not exc_clean.isalnum():
                    continue
                in_orig = (
                    _contains_term(variant, original)
                    if variant.isascii()
                    else exc_clean in orig_clean
                )
                if in_orig:
                    return True
            neg_stripped = _NEGATIVE.sub(" ", exc).strip()
            neg_clean = _clean_phrase(neg_stripped)
            min_len = 1 if neg_stripped.isascii() and re.fullmatch(r"[a-z0-9]+", neg_clean) else 2
            if len(neg_clean) >= min_len:
                in_orig = (
                    _contains_term(neg_stripped, original)
                    if neg_stripped.isascii()
                    else neg_clean in orig_clean
                )
                in_aff = (
                    _contains_term(neg_stripped, affirmative)
                    if neg_stripped.isascii()
                    else neg_clean in affirmative_clean
                )
                if in_orig and not in_aff:
                    return True
        return False

    if not positive_only:
        for clause in (c.strip() for c in _CLAUSE_SEP.split(statements) if c.strip()):
            if _NEGATIVE.search(clause) and hits_positive(clause):
                return True
    return all(
        (positive_only and c.statement_type == "exception")
        or (
            c.exceptions
            and (
                exception_steals_phrase(c)
                or (
                    not any(_matches_positive_condition(pc, c.conditions) for pc in pos_clauses)
                    and any(hits_positive(_normalize(exc)) for exc in c.exceptions)
                )
            )
        )
        for c in linked_claims
    )


def _matches_positive_condition(original, conditions):
    for condition in conditions:
        candidate = _normalize(condition)
        if candidate and candidate in original:
            return True
        if _constraint_operands(original) & _constraint_operands(candidate):
            return True
        values = _numbers(original)
        if (
            values
            and values <= _numbers(candidate)
            and _comparisons_preserved(original, "", values, candidate)
        ):
            return True
    return False


def _formula_preserved(original, literal, linked, related):
    tree = parse_formula_ast(original, allow_assignment=True)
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
        if _facts(original)[1] and not _facts(original)[1] <= _facts(combined)[1]:
            return False
    formulas = "\n".join(c.formula for c in linked if c.formula)
    if not literal and (not tree or tree[0] == "value") and len(related) > len(linked):
        return bool(formulas)
    expected = literal if _extract_calls(literal) else original
    return _facts(expected)[1] <= _facts(formulas)[1]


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
    text = _normalize("\n".join(c.text for c in linked_claims))
    original = _normalize(evidence.text)
    literal = _normalize(obligation.value_or_operator or "")
    if (
        required
        and kind == "REFERENCE"
        and all(c.statement_type in {"reference", "skip"} for c in linked_claims)
    ):
        ref_assertions = "\n".join(
            c.assertion for c in linked_claims if c.statement_type == "reference"
        )
        if not ref_assertions or not _reference_preserved(
            evidence.text, obligation.value_or_operator or "", ref_assertions
        ):
            return defect("MISSING_OBLIGATION")
    literal_numbers = _numbers(literal)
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
    if required and not excluded:
        statements = _normalize(_claims_affirmative(linked_claims))
        if _positive_clause_inverted(original, literal, statements, linked_claims):
            return defect("NEGATION_INVERSION")
    if (
        kind == "PERIOD"
        or (literal_dates and len(extract_calendar_dates(original)) == 2)
        or (_DATE.search(literal) and len(_DATE.findall(original)) == 2)
    ) and not _period_preserved(original, linked_claims, text):
        return defect("TEMPORAL_DRIFT")
    src_calendar_dates = extract_calendar_dates(src)
    original_calendar_dates = extract_calendar_dates(original)
    cand_calendar_dates = extract_calendar_dates(text)
    if (
        (literal_dates or kind == "PERIOD")
        and src_calendar_dates
        and not src_calendar_dates <= cand_calendar_dates
    ) or (
        original_calendar_dates
        and cand_calendar_dates
        and not cand_calendar_dates <= original_calendar_dates
    ):
        return defect("TEMPORAL_DRIFT" if kind == "PERIOD" else "FORMULA_OR_UNIT_DRIFT")
    if kind == "UNIT" and literal and not _NUMBER.fullmatch(literal):
        if literal not in {c.unit for c in linked_claims} and not (
            not any(ch.isalnum() for ch in literal) and literal in text
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
    formula_ast = kind == "FORMULA" and parse_formula_ast(original, allow_assignment=True)
    errors = structured_defects(
        _strip_assignment(src) if formula_ast else src,
        text,
        intervals=claim_intervals(linked_claims),
        allow_subset=not literal,
    )
    if errors:
        return errors
    if kind == "FORMULA":
        if not _formula_preserved(
            original, literal, linked_claims, related_claims or linked_claims
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
        formulas = "\n".join(c.formula for c in linked_claims if c.formula)
        if formulas:
            text = _normalize(formulas)
    if excluded or (required and kind in {"CONDITION", "FILTER"}):
        text = _constraint_text(linked_claims, excluded, evidence)
        code = "EXCEPTION_OMISSION" if excluded else "CONDITION_OMISSION"
        if not text or (
            excluded and not _NEGATIVE.search(text) and not any(c.exceptions for c in linked_claims)
        ):
            return defect(code)
        expected = _constraint_operands(src)
        actual = _constraint_operands(text)
        if expected and actual and not any(a in b or b in a for a in expected for b in actual):
            return defect(code)
        if (
            literal
            and literal in original
            and not literal_numbers
            and re.fullmatch(r"\w+", literal)
            and literal not in text
        ):
            return defect(code)
    numbers = _numbers(src)
    if literal_numbers:
        original_numbers = _numbers(original)
        numbers = {
            (value, "%")
            if (value, unit) not in original_numbers and (value, "%") in original_numbers
            else (value, unit)
            for value, unit in literal_numbers
        }
    if literal_code and not _contains_code_literal(literal_code, text):
        return defect("FORMULA_OR_UNIT_DRIFT")
    if literal_numbers or (
        len(numbers) == 1
        and kind in {"FORMULA", "CONDITION", "FILTER", "PERIOD", "UNIT", "BOUNDARY", "FACT"}
    ):
        if not numbers <= _numbers(text):
            return defect("FORMULA_OR_UNIT_DRIFT")
    if (
        not formula_ast
        and not excluded
        and (literal_numbers or kind in {"FORMULA", "CONDITION", "FILTER", "BOUNDARY", "FACT"})
    ):
        orig_sym = _symbolic_comparisons(literal)
        if orig_sym and all(not s and not r for s, _, r, _ in orig_sym):
            ops = {o for _, o, _, _ in orig_sym}
            matched = [item for item in _symbolic_comparisons(evidence.text) if item[1] in ops]
            if matched:
                orig_sym = matched
        literal_numeric_bound = bool(
            literal_numbers
            and _PURE_NUM_LITERAL.fullmatch(literal.strip())
            and literal_numbers <= {(v, u) for _, v, u in _facts(original)[0]}
        )
        if not orig_sym and not _facts(literal)[0] and not literal_numeric_bound:
            all_sym = _symbolic_comparisons(evidence.text)
            if literal:
                lit_low = literal.strip().casefold()
                exact = [item for item in all_sym if lit_low in (item[0], item[2])]
                orig_sym = exact or [
                    item
                    for item in all_sym
                    if (item[0] and (lit_low in item[0] or item[0] in lit_low))
                    or (item[2] and (lit_low in item[2] or item[2] in lit_low))
                ]
                if not orig_sym and all_sym:
                    lit_clauses = [
                        clause
                        for clause in _split_top_level_clauses(evidence.text)
                        if lit_low in clause.casefold()
                    ]
                    orig_sym = [
                        item for clause in lit_clauses for item in _symbolic_comparisons(clause)
                    ]
            else:
                orig_sym = all_sym
        if orig_sym:
            affirmative_text = _claims_affirmative(linked_claims)
            cand_num_ops = {op for op, _, _ in _facts(_normalize(affirmative_text))[0]}
            if not _symbolic_preserved(
                orig_sym,
                _symbolic_comparisons(affirmative_text),
                cand_num_ops,
                orig_dates=extract_calendar_date_list(evidence.text),
            ):
                return defect("FORMULA_OR_UNIT_DRIFT")
    if (
        not formula_ast
        and (
            literal_numbers
            or kind in {"FORMULA", "CONDITION", "FILTER", "PERIOD", "UNIT", "BOUNDARY", "FACT"}
        )
        and _facts(original)[0]
    ):
        single = len(related_claims or linked_claims) <= len(linked_claims)
        combined_text = _normalize("\n".join(c.text for c in (related_claims or linked_claims)))
        if not _comparisons_preserved(
            original,
            literal,
            numbers,
            text,
            single_claim=single,
            combined_text=combined_text,
        ):
            return defect("FORMULA_OR_UNIT_DRIFT")
    return []
