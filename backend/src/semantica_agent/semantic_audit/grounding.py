import re
import unicodedata
from decimal import Decimal

import sqlglot
from sqlglot import exp

from .contracts import AuditDefect
from .markdown_projection import project_markdown
from .public_text import (
    _CALENDAR_DATE,
    _HYPHEN_CODE,
    has_sensitive_content,
    has_unsafe_source_scalar,
)

_COMPARISON = re.compile(
    r"(>=|<=|!=|<>|>|<|=)\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))"
    r"(?![/-]\d{1,2}[/-]\d{1,2})"
    r"(?:(?:\s*(%))|(?![A-Za-z0-9_]|\.\d|\.[A-Za-z_]))"
)
_INTERVAL = re.compile(
    r"(\d{4}-\d\d-\d\d)\s*(?:至|到|through|to|and|\.{2,}|[-—–~,/])\s*(\d{4}-\d\d-\d\d)", re.I
)
_CALL_TOKEN = re.compile(
    r"(?<![\w.])(?:(not)\s+)?((?:[^\W\d_]|_)[\w.]*)\s*\(|[(),]",
    re.I,
)


_FORMULA_TOKEN = re.compile(r"\d{4}-\d\d-\d\d|\d+(?:\.\d+)?%?|\w+(?:\.\w+)*|\S")
_SCI_NOTATION = re.compile(
    r"(?<![A-Za-z0-9_.])[+-]?(?:\d+(?:\.\d+)?|\.\d+)[eE][+-]?\d+(?![A-Za-z0-9_])"
)
_NUMERIC_FACT = re.compile(
    r"(?<![A-Za-z0-9_.])([+-]?(?:\d+(?:\.\d+)?|\.\d+))(?:(?:\s*(%))|(?![A-Za-z0-9_]|\.\d|\.[A-Za-z_]))"
)
_CALENDAR_PARTS = re.compile(r"(?<!\d)(\d{4})([/-])(0?[1-9]|1[0-2])\2(0?[1-9]|[12]\d|3[01])(?!\d)")


def extract_calendar_date_list(text: str) -> list[str]:
    if "-" not in text and "/" not in text:
        return []
    return extract_plain_calendar_date_list(project_markdown(text))


def extract_plain_calendar_date_list(text: str) -> list[str]:
    return [
        f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
        for year, _, month, day in _CALENDAR_PARTS.findall(text)
    ]


def extract_calendar_dates(text: str) -> set[tuple[int, int, int]]:
    if "-" not in text and "/" not in text:
        return set()
    return _plain_calendar_dates(project_markdown(text))


def _plain_calendar_dates(text: str) -> set[tuple[int, int, int]]:
    return {
        (int(year), int(month), int(day)) for year, _, month, day in _CALENDAR_PARTS.findall(text)
    }


def extract_numeric_facts(text: str) -> set[tuple[Decimal, str]]:
    return extract_plain_numeric_facts(project_markdown(text))


def extract_plain_numeric_facts(text: str) -> set[tuple[Decimal, str]]:
    """Scan plain or already projected text without reinterpreting line starts."""
    if "-" in text or "/" in text:
        text = _HYPHEN_CODE.sub(" ", _CALENDAR_DATE.sub(" ", text))
    if "e" in text or "E" in text:
        text = _SCI_NOTATION.sub(" ", text)
    return {(Decimal(value), unit or "") for value, unit in _NUMERIC_FACT.findall(text)}


def split_top_level_assignment(formula: str) -> tuple[str | None, str]:
    """Return the optional business target and the original, trimmed expression."""
    if "=" not in formula:
        return None, formula.strip()
    stack = []
    quote = None
    assignment = None
    for i, char in enumerate(formula):
        if quote:
            if char == quote:
                quote = None
        elif char in "'\"`":
            quote = char
        elif char in "(（":
            stack.append(")" if char == "(" else "）")
        elif char in ")）":
            if not stack or stack.pop() != char:
                return None, formula.strip()
        elif char == "=" and not stack:
            if (
                assignment is not None
                or not i
                or formula[i - 1] in "!<>="
                or formula[i + 1 : i + 2] == "="
            ):
                return None, formula.strip()
            assignment = i
    if quote or stack or assignment is None:
        return None, formula.strip()
    return formula[:assignment].strip(), formula[assignment + 1 :].strip()


def _strip_assignment(text: str) -> str:
    text = text.strip()
    end = len(text)
    while end and text[end - 1] in "。；;.":
        if text[end - 1] == "." and end > 1 and text[end - 2].isdecimal():
            break
        end -= 1
    stripped = text[:end].rstrip()
    lhs, rhs = split_top_level_assignment(stripped)
    return rhs if lhs and rhs else stripped


def parse_formula_ast(text, *, allow_assignment=False):
    """Parse a complete expression, keeping dates atomic and rejecting ambiguous prose."""
    if allow_assignment:
        text = project_markdown(text)
    return parse_plain_formula_ast(text, allow_assignment=allow_assignment)


def parse_plain_formula_ast(text, *, allow_assignment=False):
    cleaned = _strip_assignment(text) if allow_assignment else text
    tokens = iter(_FORMULA_TOKEN.findall(cleaned.casefold().replace("×", "*").replace("÷", "/")))
    token = next(tokens, None)

    def take():
        nonlocal token
        current = token
        token = next(tokens, None)
        return current

    def atom():
        value = take()
        if value == "(":
            node = expression()
            if take() != ")":
                raise ValueError
            return node
        if not value or not re.fullmatch(r"\w+(?:\.\w+)*|\d+(?:\.\d+)?%|\d{4}-\d\d-\d\d", value):
            raise ValueError
        if token != "(":
            return ("value", value)
        take()
        args = []
        if token != ")":
            args.append(expression())
            while token == ",":
                take()
                args.append(expression())
        if take() != ")":
            raise ValueError
        return ("call", value, tuple(args))

    def expression(minimum=1):
        left = atom()
        precedence = {"+": 1, "-": 1, "*": 2, "/": 2}
        while precedence.get(token, 0) >= minimum:
            op = take()
            right = expression(precedence[op] + 1)
            if op in ("+", "*"):
                left = (op, tuple(sorted((left, right))))
            else:
                left = (op, left, right)
        return left

    try:
        tree = expression()
        if token is not None:
            return None
        if allow_assignment and cleaned != text and tree[0] == "value":
            return None
        return tree
    except (ValueError, RecursionError):
        return None


def _canonical_arg(value):
    return re.sub(r"\s*([(),+\-*/÷×=<>!]+)\s*", r"\1", " ".join(value.split())).casefold()


_CALL_START = re.compile(r"[\w.]\s*\(")


def _separate_parallel_annotations(text):
    # Only an adjacent pair of independent prose labels establishes a conjunction.
    if not re.search(r"\)\s*[与和及]", text):
        return text
    previous = None
    boundaries = []
    cursor = depth = 0
    quote = None
    for match in _PROSE_REGION.finditer(text):
        # Scan even skipped regions so an inner annotation cannot escape its call.
        while cursor < match.start():
            char = text[cursor]
            cursor += 1
            if quote:
                if char == "\\" or (char == quote and text.startswith(quote, cursor)):
                    cursor += 1
                elif char == quote:
                    quote = None
            elif char in "'\"`":
                quote = char
            elif char in "(（":
                depth += 1
            elif char in ")）":
                if not depth:
                    return text
                depth -= 1
        if quote or depth:
            previous = None
            continue
        name, argument = match.groups()
        if (
            not re.fullmatch(r"[\u4e00-\u9fff]+", name)
            or _CLAUSE_NEGATION.search(name)
            or not re.fullmatch(r"[^\W\d_]+", argument.strip())
            or _expression_operand(text, match)
        ):
            previous = None
            continue
        if (
            previous
            and not text[previous.end() : match.start()].strip()
            and name[0] in "与和及"
            and len(name) > 1
        ):
            boundaries.append(match.start())
        previous = match
    if not boundaries:
        return text
    chars = list(text)
    for offset in boundaries:
        chars[offset] = "、"
    return "".join(chars)


def _extract_calls(text, *, include_annotations=False):
    text = unicodedata.normalize("NFKC", text)
    if "(" not in text or not _CALL_START.search(text):
        return set()
    text = _separate_parallel_annotations(text)
    calls = set()
    stack = []
    for token in _CALL_TOKEN.finditer(text):
        if token[0].endswith("("):
            stack.append((token, [], token.end()))
        elif stack:
            start, args, offset = stack.pop()
            # A bare group still delimits nested commas but never emits a call.
            argument = _canonical_arg(text[offset : token.start()]) if start[2] else ""
            if token[0] == ",":
                args.append(argument)
                stack.append((start, args, token.end()))
            elif start[2]:
                if argument or args:
                    args.append(argument)
                calls.add((bool(start[1]), start[2].casefold(), tuple(args)))
    if not include_annotations and len(calls) > 1 and any(name.isascii() for _, name, _ in calls):
        calls.difference_update(_sql_annotations(text))
    return calls


def _sql_annotations(text):
    # Require a prose qualification, not just a non-ASCII identifier. Exclude
    # expression operands and nested or qualified calls via _prose_regions.
    for name, parts in _prose_regions(text):
        if len(parts) == 1 and re.fullmatch(
            r"[\u4e00-\u9fff]+(?:仅|只是)[\u4e00-\u9fff]+", parts[0]
        ):
            yield False, name, parts


def validate_quote(source, quote):
    if not quote.strip() or quote not in source["text"]:
        raise ValueError("引文不属于冻结来源")


def _normalize_comparisons(text: str) -> str:
    return unicodedata.normalize("NFKC", text).replace("≥", ">=").replace("≤", "<=")


_PROSE_PARENTHETICAL = re.compile(r"(?<![\w.])((?:[^\W\d_]|_)[\w.]*)\s*\(([^(),+*/÷×]+)\)")
_PROSE_REGION = re.compile(r"(?<![\w.])((?:[^\W\d_]|_)[\w.]*)\s*[（(]([^()（）]*)[）)]")
_PROSE_CLAUSE_SEP = re.compile(r"[;；。\n]")
_PROSE_OPERATORS = frozenset("+-*/÷×=<>!")
_BOUNDARY_OPERATORS = _PROSE_OPERATORS | frozenset(".%&|^~≠≤≥．％＋－＊／＝＜＞")
_SQL_BEFORE = re.compile(
    r"\b(?:AND|OR|XOR|NOT|WHERE|HAVING|ON|WHEN|QUALIFY|LIKE|ILIKE|RLIKE|REGEXP"
    r"|IN|IS|BETWEEN|DIV|MOD|CASE|THEN|ELSE)\s*$",
    re.I,
)
_SQL_AFTER = re.compile(
    r"^\s*(?:AND|OR|XOR|NOT|IS|IN|LIKE|ILIKE|RLIKE|REGEXP|BETWEEN|DIV|MOD|THEN|ELSE|END)\b",
    re.I,
)


def _expression_operand(text, match, *, operators=_PROSE_OPERATORS):
    before = text[: match.start()].rstrip()
    after = text[match.end() :].lstrip()
    return (
        before[-1:] in operators
        or after[:1] in operators
        or before.endswith(("&&", "||"))
        or after.startswith(("&&", "||"))
        or _SQL_BEFORE.search(before.rstrip("( "))
        or _SQL_AFTER.match(after)
    )


_CLAUSE_NEGATION = re.compile(
    r"(?:并非|不是|禁止|排除|剔除|除外|以外|[不非未无]|!=|<>|≠|"
    r"(?<![a-z0-9_])(?:no|not|never|exclude\w*|except\w*|unless|without|omit\w*|forbidden|prohibited)(?![a-z0-9_]))"
)
_NAME_RIGHT_BOUNDARY = r"(?=$|[\s,，.。:：;；!！?？—–\-(（\[【\"”'’|]|(?:条件|规则)?(?:为|是))"
_TERM_RIGHT_BOUNDARY = r"(?=$|[\s,，.。:：;；!！?？)）\]】\"”'’|])"


def _prose_candidate(candidate: str) -> str:
    folded = " ".join(_normalize_comparisons(candidate).casefold().split())
    return re.sub(r"\s*(>=|<=|!=|<>|=|<|>)\s*", r"\1", folded)


def _prose_regions(text: str):
    normalized = _separate_parallel_annotations(_normalize_comparisons(text))
    candidates: dict[tuple[str, tuple[str, ...]], bool] = {}
    for match in _PROSE_REGION.finditer(normalized):
        name, argument = match.groups()
        if name[-1].isascii() or "." in name or re.search(r"[()+*/÷×]", argument):
            continue
        parts = tuple(
            _canonical_arg(_normalize_comparisons(part)) for part in re.split(r"[,，]", argument)
        )
        if not argument.strip() or any(not part for part in parts):
            continue
        if len(name) <= 2 and all(re.fullmatch(r"[\u4e00-\u9fff]{1,2}", part) for part in parts):
            continue
        key = (name.casefold(), parts)
        prefix = normalized[: match.start()].rstrip()
        if (
            _expression_operand(normalized, match)
            or prefix.endswith(".")
            or prefix.count("(") != prefix.count(")")
        ):
            candidates[key] = False
        else:
            candidates.setdefault(key, True)
    for (name, parts), allowed in candidates.items():
        if allowed:
            yield name, parts


def _bounded_prose_matches(term: str, folded_text: str, *, name_boundary: bool = False):
    normalized_term = _prose_candidate(term)
    if not normalized_term:
        return ()
    left = (
        r"(?<![=<>!a-z0-9_\u4e00-\u9fff])"
        if normalized_term[0] in "=<>!"
        else r"(?<![a-z0-9_\u4e00-\u9fff])"
    )
    right = _NAME_RIGHT_BOUNDARY if name_boundary else _TERM_RIGHT_BOUNDARY
    pattern = rf"{left}{re.escape(normalized_term)}{right}"
    return tuple(re.finditer(pattern, folded_text))


def _ordered_prose_parts(name: str, parts: tuple[str, ...], folded_clause: str) -> bool:
    name_matches = _bounded_prose_matches(name, folded_clause, name_boundary=False)
    for name_match in name_matches:
        if _CLAUSE_NEGATION.search(folded_clause[: name_match.start()]):
            continue
        position = name_match.end()
        for part in parts:
            tail = folded_clause[position:]
            matches = _bounded_prose_matches(part, tail)
            matched = next(
                (m for m in matches if not _CLAUSE_NEGATION.search(tail[: m.start()])),
                None,
            )
            if matched is None:
                break
            position += matched.end()
        else:
            return True
    return False


def _clean_qualification(clause: str) -> str:
    return clause.strip(" \t,，.。:：;；!！?？\"”'’|")


# Only erase boundaries in Unicode prose outside a flat annotation. Keep the
# inner tokens verbatim, including their case, order and direction.
_PROSE_LABEL = re.compile(r"[^\W\d_a-zA-Z]+(?:[ \t,:，：、]+[^\W\d_a-zA-Z]+)*")
_NOTE = re.compile(r"[（(]([\w \t→←↔,，、]+)[）)]")


def _annotation_key(clause: str):
    key = []
    offset = 0
    for note in _NOTE.finditer(clause):
        label = clause[offset : note.start()].strip()
        if label.endswith((",", ":", "，", "：")):
            label = label[:-1].rstrip()
        if not _PROSE_LABEL.fullmatch(label) or not note[1].strip():
            return None
        key.append(("".join(label.split()), note[1]))
        offset = note.end()
        if clause.startswith((",", "，"), offset):
            offset += 1
    tail = clause[offset:].strip().removesuffix(".").rstrip()
    if not key or (tail and not _PROSE_LABEL.fullmatch(tail)):
        return None
    return tuple(key), "".join(tail.split())


def _claim_fields(claim):
    if isinstance(claim, str):
        return (claim,)
    assertion = getattr(claim, "assertion", None) or getattr(claim, "summary_claim", "")
    fields = (assertion, *getattr(claim, "conditions", ()))
    return tuple(project_markdown(field) for field in fields)


_CLAUSE_TOKEN = re.compile(r"(?:[^'\"“”;；。\n]|'[^']*'|\"[^\"]*\")+|[;；。\n]")
_SQL_PAREN_SPACE = re.compile(r"('[^']*'|\"[^\"]*\")|(\()[ \t]+|[ \t]+(\))")


def _normalize_clause_spacing(clause: str) -> str:
    return _SQL_PAREN_SPACE.sub(lambda m: m.group(1) or m.group(2) or m.group(3), clause)


def _annotation_clauses(text):
    # Keep offsets into the unsplit text so an operator on another line still
    # binds its operand. Compare the original note before compatibility folding.
    depth = 0
    for match in _CLAUSE_TOKEN.finditer(text):
        clause = match[0]
        key = None
        if not depth and ("(" in clause or "（" in clause):
            if not _expression_operand(text, match, operators=_BOUNDARY_OPERATORS):
                key = _annotation_key(clause)
        yield clause, key
        depth += clause.count("(") + clause.count("（") - clause.count(")") - clause.count("）")


def _annotation_sequence(text):
    clauses = list(_annotation_clauses(text))
    while clauses and clauses[-1][1] is None and clauses[-1][0] in {"。", "."}:
        clauses.pop()
    if not any(key for _, key in clauses):
        return None
    result = []
    for clause, key in clauses:
        if key is not None:
            result.append(key)
        elif clause in {";", "；", "。", "\n"}:
            result.append(";" if clause == "；" else clause)
        elif _PROSE_LABEL.fullmatch(clause.strip()):
            result.append(("prose", "".join(clause.split())))
        else:
            result.append(_normalize_clause_spacing(clause))
    return tuple(result)


def _boundary_annotations(source, claims, *, reverse=False, raw_source=None):
    """Only one claim may account for the entire ordered evidence."""
    if len(claims) != 1:
        return set()
    candidate = "\n".join(_claim_fields(claims[0]))
    stage1 = hasattr(claims[0], "summary_claim")
    actual_source = raw_source if raw_source is not None else source
    sequence = _annotation_sequence(actual_source)
    if not sequence or sequence != _annotation_sequence(candidate):
        return set()
    preserved, ambiguous = set(), set()
    for clause, key in _annotation_clauses(candidate if reverse else actual_source):
        # Without raw Stage 1 source text, NFKC folding can erase superscripts.
        if (
            stage1
            and raw_source is None
            and key
            and any(re.search(r"\d", inner) for _, inner in key[0])
        ):
            return set()
        # One call identity may also occur in an executable context.
        target = preserved if key else ambiguous
        target.update(_facts_plain(clause)[1])
    return preserved - ambiguous


def claim_local_prose_annotations(source: str, claims, *, raw_source=None) -> frozenset:
    """Return source call identities preserved within their linked claim."""
    if not claims:
        return frozenset()
    source_calls = _facts_plain(source)[1]
    preserved = _boundary_annotations(source, claims, raw_source=raw_source)
    for name, parts in _prose_regions(source):
        matching = []
        negated_in_source = False
        for call in source_calls:
            if call[1] != name or len(call[2]) != len(parts):
                continue
            if all(
                isinstance(argument, tuple)
                and len(argument) > 1
                and argument[0] in ("raw", "value")
                and _canonical_arg(_normalize_comparisons(argument[1])) == _canonical_arg(part)
                for argument, part in zip(call[2], parts, strict=True)
            ):
                if call[0]:
                    negated_in_source = True
                    break
                matching.append(call)
        if not matching or negated_in_source:
            continue
        for claim in claims:
            assertion, *conditions = _claim_fields(claim)
            assertion_clauses = tuple(
                _prose_candidate(clause)
                for clause in _PROSE_CLAUSE_SEP.split(_normalize_comparisons(assertion))
            )
            normalized_conditions = tuple(
                _clean_qualification(_prose_candidate(condition)) for condition in conditions
            )
            name_clauses = [
                index
                for index, clause in enumerate(assertion_clauses)
                if any(
                    not _CLAUSE_NEGATION.search(clause[: m.start()])
                    for m in _bounded_prose_matches(name, clause, name_boundary=True)
                )
            ]
            if not name_clauses:
                continue
            if len(parts) == 1:
                part = _prose_candidate(parts[0])
                if any(
                    _prose_matches(name, part, assertion_clauses[index]) for index in name_clauses
                ):
                    preserved.update(matching)
                    break
                strict_name_clauses = [
                    index
                    for index in name_clauses
                    if not _CLAUSE_NEGATION.search(assertion_clauses[index])
                    and _bounded_prose_matches(name, assertion_clauses[index], name_boundary=False)
                ]
                if strict_name_clauses and (
                    any(
                        index + 1 < len(assertion_clauses)
                        and _clean_qualification(assertion_clauses[index + 1]) == part
                        for index in strict_name_clauses
                    )
                    or any(condition == part for condition in normalized_conditions)
                ):
                    preserved.update(matching)
                    break
            elif any(_ordered_prose_parts(name, parts, clause) for clause in assertion_clauses):
                preserved.update(matching)
                break
    return frozenset(preserved)


def claim_local_prose_fragment_preserved(source_fragment: str, claims) -> bool:
    normalized = _normalize_comparisons(source_fragment).strip()
    if not _PROSE_REGION.fullmatch(normalized):
        return False
    return bool(claim_local_prose_annotations(source_fragment, claims))


def _prose_matches(name: str, arg: str, candidate: str) -> bool:
    pattern = (
        rf"(?<![不非未无a-z0-9_]){re.escape(name)}"
        rf"(?:\s*[,，:：;；—–\-]\s*|\s+){re.escape(arg)}"
        rf"(?=$|[\s,，.。:：;；!！?？)）\]】\"”'’|])"
    )
    return any(
        not _CLAUSE_NEGATION.search(re.split(r"[,，;；。\n]", candidate[: match.start()])[-1])
        for match in re.finditer(pattern, candidate)
    )


def prose_parenthetical_preserved(source_fragment: str, candidate: str) -> bool:
    match = _PROSE_PARENTHETICAL.fullmatch(_normalize_comparisons(source_fragment).strip())
    if not match or match[1].isascii():
        return False
    arg = _canonical_arg(_normalize_comparisons(match[2]))
    tree = parse_formula_ast(arg)
    if not arg or (tree and tree[0] != "value"):
        return False
    return _prose_matches(match[1].casefold(), arg, _prose_candidate(candidate))


def _missing_calls_preserved(
    text, candidate, calls, missing, preserved_annotations, claims=None, *, allow_subset=False
):
    if allow_subset:
        return all((False, name, args) in preserved_annotations for name, args in missing)
    required = set()
    # Only an omitted note can be independent of the SQL obligation. A claim
    # repeating either part still has to preserve the complete annotation.
    notes = set(_sql_annotations(text)) if any(n.isascii() for _, n, _ in calls) else set()
    for name, args in missing:
        if name.isascii() or (True, name, args) in calls:
            return False
        if preserved_annotations and (False, name, args) in preserved_annotations:
            continue
        if len(args) != 1 or not isinstance(args[0], tuple) or args[0][0] not in ("raw", "value"):
            return False
        arg = args[0][1]
        if not arg or re.search(r"[()+*/÷×]", arg):
            return False
        if (False, name, (arg,)) in notes and name not in candidate and arg not in candidate:
            continue
        required.add((name, arg))

    if not required:
        return True
    normalized = _normalize_comparisons(text)
    source = _canonical_arg(normalized)
    found = set()
    for match in _PROSE_PARENTHETICAL.finditer(source):
        key = match[1], match[2]
        if key not in required:
            continue
        if _expression_operand(source, match):
            return False
        found.add(key)
    if found != required:
        return False
    if claims:
        claim_texts = [
            _prose_candidate(getattr(claim, "text", None) or getattr(claim, "summary_claim", ""))
            for claim in claims
        ]
        return all(
            any(_prose_matches(name, arg, ct) for ct in claim_texts) for name, arg in required
        )
    folded = _prose_candidate(candidate)
    return all(_prose_matches(name, arg, folded) for name, arg in required)


def _facts(text):
    return _facts_plain(project_markdown(text))


def _facts_plain(text):
    text = _normalize_comparisons(text)
    comparisons = {
        (op, Decimal(value), unit or "") for op, value, unit in _COMPARISON.findall(text)
    }
    if "(" not in text:
        return comparisons, set()
    calls = {
        (neg, name, tuple(parse_formula_ast(arg) or ("raw", arg) for arg in args))
        for neg, name, args in _extract_calls(text, include_annotations=True)
    }
    return comparisons, calls


def structured_defects(
    text,
    candidate,
    *,
    intervals=None,
    allow_subset=False,
    allow_prose_parenthetical=True,
    claims=None,
    raw_source=None,
):
    return plain_structured_defects(
        project_markdown(text),
        project_markdown(candidate),
        intervals=intervals,
        allow_subset=allow_subset,
        allow_prose_parenthetical=allow_prose_parenthetical,
        claims=claims,
        raw_source=project_markdown(raw_source) if raw_source is not None else None,
    )


def plain_structured_defects(
    text,
    candidate,
    *,
    intervals=None,
    allow_subset=False,
    allow_prose_parenthetical=True,
    claims=None,
    source_facts=None,
    candidate_facts=None,
    raw_source=None,
):
    codes = []
    before, calls = source_facts or _facts_plain(text)
    after, expressions = candidate_facts or _facts_plain(candidate)
    if before and after and not after <= before:
        codes.append("FORMULA_OR_UNIT_DRIFT")
    # A separator before a note can leave one side with no extracted call.
    # Bare arithmetic groups, however, must retain their existing treatment.
    separated = r"[,，:：]\s*[（(]"
    if (calls and expressions) or (
        allow_prose_parenthetical
        and (
            (calls and re.search(separated, candidate))
            or (re.search(separated, text) and (expressions or re.search(separated, candidate)))
        )
    ):
        if any((not neg, name, args) in expressions for neg, name, args in calls):
            codes.append("NEGATION_INVERSION")
        actual = {(name, args) for _, name, args in expressions}
        expected = {(name, args) for _, name, args in calls}
        missing = actual - expected if allow_subset else expected - actual
        if (
            not missing
            and text != candidate
            and (calls == expressions or not (calls and expressions))
        ):
            # Call facts case-fold their arguments. A flat prose annotation must
            # still preserve the spelling of each token and its qualification.
            source_key = _annotation_sequence(raw_source if raw_source is not None else text)
            if source_key:
                if claims and len(claims) > 1 and not (calls and expressions):
                    codes.append("FORMULA_OR_UNIT_DRIFT")
                else:
                    seq_candidate = (
                        "\n".join(_claim_fields(claims[0]))
                        if claims and len(claims) == 1
                        else candidate
                    )
                    candidate_key = _annotation_sequence(seq_candidate)
                    if (candidate_key and source_key != candidate_key) or (
                        candidate_key is None and not (calls and expressions) and not allow_subset
                    ):
                        codes.append("FORMULA_OR_UNIT_DRIFT")
        if missing and allow_prose_parenthetical:
            if allow_subset or not claims:
                preserved = _boundary_annotations(
                    text, claims or [candidate], reverse=allow_subset, raw_source=raw_source
                )
            else:
                preserved = claim_local_prose_annotations(text, claims, raw_source=raw_source)
            if _missing_calls_preserved(
                text, candidate, calls, missing, preserved, claims=claims, allow_subset=allow_subset
            ):
                missing = set()
        if missing:
            codes.append("FORMULA_OR_UNIT_DRIFT")
    bounds = set(_INTERVAL.findall(text)) if "-" in text else set()
    if len(bounds) == 1:
        pair = next(iter(bounds))
        start, end = pair
        cand_bounds = set(_INTERVAL.findall(candidate))
        if intervals is not None:
            drift = pair not in intervals or (
                (end, start) in cand_bounds and pair not in cand_bounds
            )
        elif cand_bounds:
            drift = pair not in cand_bounds
        else:
            first = candidate.find(start)
            drift = first == -1 or candidate.find(end, first + len(start)) == -1
        if drift:
            codes.append("TEMPORAL_DRIFT")
    before_dates = _plain_calendar_dates(text)
    after_dates = _plain_calendar_dates(candidate)
    if (
        "TEMPORAL_DRIFT" not in codes
        and before_dates
        and after_dates
        and (not after_dates <= before_dates if allow_subset else not before_dates <= after_dates)
    ):
        codes.append("FORMULA_OR_UNIT_DRIFT")
    return [AuditDefect(code=code, severity="SUBSTANTIVE") for code in dict.fromkeys(codes)]


def _strings(values):
    if isinstance(values, str):
        yield values
    elif isinstance(values, dict):
        yield from _strings(values.values())
    elif hasattr(values, "__iter__"):
        for value in values:
            yield from _strings(value)


_ASCII_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CODE_FENCE = re.compile(r"^```[^\r\n]*\r?\n(.*?)\s*```$", re.S)
_MD_SQL_INNER = re.compile(r"[\s().=<>!+\-*/]|\b(?:SELECT|CASE|WHEN|SUM|AVG|COUNT|MIN|MAX)\b", re.I)
_SQL_PLACEHOLDER = re.compile(
    r"(?<![A-Za-z0-9_\u4e00-\u9fff)\]])<[A-Za-z_\u4e00-\u9fff][A-Za-z0-9_\u4e00-\u9fff.-]*>"
    r"|\$\{[^}\r\n]+\}"
    r"|\{\{[^}\r\n]+\}\}"
    r"|(?<![:\w]):[A-Za-z_][A-Za-z0-9_]*"
    r"|(?<!\w)\?(?!\w)"
)
_SQL_QUOTED_LITERAL = re.compile(r"'(?:''|[^'])*'")
_FALLBACK_TOKEN = re.compile(r"[^\s+\-*/÷×=%<>!()（）\[\]{},;:'\"`]+")
_NUMERIC_TOKEN = re.compile(r"^\d+(?:\.\d+)?$")
_SQL_KEYWORDS = frozenset(
    {
        "abs",
        "all",
        "and",
        "as",
        "asc",
        "avg",
        "between",
        "by",
        "case",
        "cast",
        "coalesce",
        "count",
        "cross",
        "current",
        "desc",
        "distinct",
        "div",
        "else",
        "end",
        "exists",
        "false",
        "first",
        "following",
        "from",
        "full",
        "group",
        "having",
        "if",
        "ilike",
        "in",
        "inner",
        "is",
        "join",
        "last",
        "left",
        "like",
        "limit",
        "max",
        "min",
        "mod",
        "not",
        "null",
        "nullif",
        "nulls",
        "offset",
        "on",
        "or",
        "order",
        "outer",
        "over",
        "partition",
        "preceding",
        "range",
        "regexp",
        "right",
        "rlike",
        "round",
        "row",
        "rows",
        "select",
        "sum",
        "then",
        "true",
        "try_cast",
        "unbounded",
        "union",
        "when",
        "where",
    }
)


def unwrap_markdown_sql(expression: str) -> str:
    text = expression.strip()
    fence = _CODE_FENCE.fullmatch(text)
    if fence:
        text = fence.group(1).strip()
    while len(text) >= 2 and text[0] == "`":
        n = 0
        while n < len(text) and text[n] == "`":
            n += 1
        ticks = "`" * n
        if len(text) > 2 * n and text.endswith(ticks) and ticks not in text[n:-n]:
            inner = text[n:-n].strip()
            if inner and _MD_SQL_INNER.search(inner):
                text = inner
                continue
        break
    return text


def _tree_identifiers(tree: exp.Expression, *, skip: str | None = None) -> set[str]:
    names = set()
    for node in tree.find_all(exp.Column, exp.Table):
        names.update((node.name, node.db, node.catalog))
        if isinstance(node, exp.Column):
            names.add(node.table)
    return {n for n in names if n and n != skip}


def _fallback_sql_identifiers(expression: str) -> set[str]:
    cleaned = _SQL_QUOTED_LITERAL.sub(" ", expression)
    cleaned = _SQL_PLACEHOLDER.sub(" ", cleaned)
    names = set()
    for token in _FALLBACK_TOKEN.findall(cleaned):
        for part in token.split("."):
            item = part.strip("`\"' ")
            if not item or _NUMERIC_TOKEN.fullmatch(item) or item.casefold() in _SQL_KEYWORDS:
                continue
            names.add(item)
    return names


def formula_identifiers(expression: str | None) -> set[str]:
    if not expression:
        return set()
    tree = _parse_expression_tree(unwrap_markdown_sql(expression), allow_placeholder=False)
    if tree is None:
        return set()
    return {
        name
        for node in tree.find_all(exp.Column, exp.Table)
        if (name := node.name) and _ASCII_IDENT.fullmatch(name)
    }


def _parse_expression_tree(text: str, *, allow_placeholder: bool) -> exp.Expression | None:
    try:
        return sqlglot.parse_one(text, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        if not allow_placeholder:
            return None
    normalized = _SQL_PLACEHOLDER.sub("'__placeholder__'", text)
    if normalized == text:
        return None
    try:
        return sqlglot.parse_one(normalized, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return None


def expression_identifiers(expression: str | None, *, strict: bool = False) -> set[str]:
    if not expression or not expression.strip():
        return set()
    stripped = expression.strip()
    text = unwrap_markdown_sql(stripped)
    tree = _parse_expression_tree(text, allow_placeholder=not strict)
    if text == stripped:
        if tree is not None:
            return _tree_identifiers(tree)
    else:
        names = (
            set() if tree is None or isinstance(tree, exp.Anonymous) else _tree_identifiers(tree)
        )
        if not stripped.startswith("```") and (not names or isinstance(tree, exp.Alias)):
            raw_tree = _parse_expression_tree(stripped, allow_placeholder=False)
            if isinstance(raw_tree, exp.Column):
                return names | _tree_identifiers(raw_tree)
        if names:
            return names
    if strict:
        raise ValueError("物理表达式无法解析")
    return _fallback_sql_identifiers(text)


def physical_identifiers(item):
    names = {v.strip("`\"' ") for v in (*item.grain_columns, *item.dimensions)}
    for table in item.source_tables:
        names.update(part.strip("`\"' ") for part in table.split("."))
    for expression in [
        item.formula,
        *(f.expression for f in item.filters if f.kind != "EXPLANATORY"),
    ]:
        names.update(expression_identifiers(expression, strict=True))
    return {n for n in names if n}


def validate_public_content(
    values, *, restricted_identifiers=(), allow_business_equation: bool = False
) -> list[str]:
    errors = set()
    for value in _strings(values):
        normalized = unicodedata.normalize("NFKC", value)
        if has_sensitive_content(normalized):
            errors.add("SENSITIVE_CONTENT")
        if has_unsafe_source_scalar(normalized):
            errors.add("PHYSICAL_LEAK")
    return sorted(errors)
