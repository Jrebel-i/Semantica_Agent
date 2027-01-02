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
_QUOTED_LIT = re.compile(r"'(?:''|\\.|[^'\\])*'|\"(?:\"\"|\\.|[^\"\\])*\"")


def _outside_quotes(text, transform):
    if "'" not in text and '"' not in text:
        return transform(text)
    pieces = []
    start = 0
    for match in _QUOTED_LIT.finditer(text):
        pieces.extend((transform(text[start:match.start()]), match[0]))
        start = match.end()
    pieces.append(transform(text[start:]))
    return "".join(pieces)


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
    return _outside_quotes(value.strip(), _canonical_unquoted_arg)


def _canonical_unquoted_arg(value):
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


def _extract_calls(text, *, include_annotations=False, outer_only=False, raw=False):
    if raw:
        text = _outside_quotes(text, lambda part: part.translate(str.maketrans("（），", "(),")))
    else:
        text = _outside_quotes(text, lambda part: unicodedata.normalize("NFKC", part))
    if "(" not in text or not _CALL_START.search(text):
        return set()
    text = _separate_parallel_annotations(text)
    calls = set()
    stack = []
    # Keep offsets into the original arguments while hiding quoted delimiters.
    syntax = _QUOTED_LIT.sub(lambda match: "\0" * len(match[0]), text)
    for token in _CALL_TOKEN.finditer(syntax):
        if token[0].endswith("("):
            stack.append((token, [], token.end()))
        elif stack:
            start, args, offset = stack.pop()
            # A bare group still delimits nested commas but never emits a call.
            argument = _canonical_arg(text[offset : token.start()]) if start[2] else ""
            if token[0] == ",":
                args.append(argument)
                stack.append((start, args, token.end()))
            elif start[2] and (not outer_only or not stack):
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
    return _outside_quotes(text, _normalize_unquoted_comparisons)


def _normalize_unquoted_comparisons(text):
    return unicodedata.normalize("NFKC", text).replace("≥", ">=").replace("≤", "<=")


_PROSE_PARENTHETICAL = re.compile(r"(?<![\w.])((?:[^\W\d_]|_)[\w.]*)\s*\(([^(),+*/÷×]+)\)")
_PROSE_REGION = re.compile(r"(?<![\w.])((?:[^\W\d_]|_)[\w.]*)\s*[（(]([^()（）]*)[）)]")
_PROSE_CLAUSE_SEP = re.compile(r"[;；。\n]")
_PROSE_OPERATORS = frozenset("+-*/÷×=<>!")
_BOUNDARY_OPERATORS = _PROSE_OPERATORS | frozenset(".%&|^~≠≤≥≈．％＋－＊／＝＜＞")
_SQL_CONTEXT = re.compile(
    r"\b(?:SELECT|FROM|WHERE|JOIN|HAVING|ORDER\s+BY|GROUP\s+BY|CASE|WHEN|THEN|ELSE"
    r"|END|CAST|QUALIFY|UNION|LIMIT|OFFSET|OVER|ON|AS)\b|::|≈",
    re.I,
)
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
    return _operand_boundaries(text[: match.start()], text[match.end() :], operators)


def _operand_boundaries(before, after, operators):
    before = before.rstrip()
    after = after.lstrip()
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
_NOTE = re.compile(r"[（(]([\w \t→←↔,，、]+|[A-Za-z]{2,}(?:/[A-Za-z]{2,})+)[）)]")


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


def _complete_claim(claim):
    # Stage 2 owns the projection of formula, filters, exceptions and scope.
    # Only assertion and conditions may independently establish a prose owner.
    if hasattr(claim, "assertion"):
        return project_markdown(claim.text)
    return "\n".join(_claim_fields(claim))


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
    if clauses and clauses[-1][1] is None and clauses[-1][0] in {"。", "."}:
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


_CJK_HEAD = re.compile(r"[\u4e00-\u9fff]{2,}")
_TYPE_TOKEN = re.compile(r"[A-Za-z][A-Za-z0-9_]*")
_PERCENT_NOTE = re.compile(r"(?:[<>]=?|[≥≤])\d+(?:\.\d+)?%[\u4e00-\u9fff]+")
_CODE_TUPLE = re.compile(r"[A-Z]{2,}(?:/[A-Z]{2,})+")
_DESCRIPTIVE_INTRO = re.compile(
    r"(?:(?:典型|常见|示例)[\u4e00-\u9fff]{1,4}|[本该此]项)[为是]"
)
_RESTRICTIVE_INTRO = re.compile(r"[仅只除非不无未每全均皆须必若如当转改视作旧原新限排禁]|否则|允许")


def _owned_rendering(label, inner, candidate, *, allow_terminal_period=True):
    if not _CJK_HEAD.fullmatch(label):
        return False
    intro = re.fullmatch(r"([\u4e00-\u9fff]*[为是])([\u4e00-\u9fff]{2,})", label)
    prefix, head = intro.groups() if intro else ("", label)
    if _TYPE_TOKEN.fullmatch(inner) and re.fullmatch(
        rf"{re.escape(prefix)}[ \t]*{re.escape(inner)}[ \t]*类型的{re.escape(head)}", candidate
    ):
        return True
    if _PERCENT_NOTE.fullmatch(inner):
        # Preserve the existing spelling equivalence for comparison symbols.
        inner = inner.replace("≥", ">=").replace("≤", "<=")
        candidate = candidate.replace("≥", ">=").replace("≤", "<=")
        candidate = re.sub(r"([<>]=?)[ \t]+(?=\d)", r"\1", candidate)
    if not inner.strip() or (re.search(r"[+*/÷×]", inner) and not _CODE_TUPLE.fullmatch(inner)):
        return False
    terminal = "[。.]?" if allow_terminal_period else ""
    if re.fullmatch(
        rf"{re.escape(label)}(?:[ \t]*[,，:：;；。—][ \t]*|\s+){re.escape(inner)}{terminal}",
        candidate,
    ):
        return True
    note = _PROSE_REGION.fullmatch(candidate)
    if not note or note[2] != inner:
        return False
    owner = note[1]
    if intro and label.startswith("本") and owner == "该" + label[1:]:
        return True
    if owner == head and _CODE_TUPLE.fullmatch(inner):
        return bool(_DESCRIPTIVE_INTRO.fullmatch(prefix) and not _RESTRICTIVE_INTRO.search(prefix))
    # One structural particle may precede an otherwise unchanged head.
    if len(owner) != len(label) + 1 or _CLAUSE_NEGATION.findall(owner) != _CLAUSE_NEGATION.findall(
        label
    ):
        return False
    index = next((i for i, char in enumerate(label) if owner[i] != char), len(label))
    return 2 <= index <= len(label) - 2 and owner[index:] == "的" + label[index:]


_ANNOTATION_TOKEN = re.compile(
    r"'(?:''|[^'\\]|\\.)*'|\"(?:\"\"|[^\"\\]|\\.)*\"|`[^`\r\n]+`|[()（）'\"`]"
)
_ANNOTATION_HEAD = re.compile(r"(?<!\w)([\u4e00-\u9fff]{2,})[ \t]*$")
_NOTE_PART = re.compile(
    _ANNOTATION_TOKEN.pattern + r"|[ \t]*(?:<->|->|<-|([,，;；、/]|[<>!=]+))[ \t]*"
)
_LIST_GAP = re.compile(r"[ \t]*[,，;；][ \t]*")


def _outer_notes(text):
    """Keep quoted strings and nested expressions inside their enclosing note."""
    stack = []
    for token in _ANNOTATION_TOKEN.finditer(text):
        mark = token[0]
        if mark in "(（":
            if not stack:
                head = _ANNOTATION_HEAD.search(text, 0, token.start())
                start = token.end()
            stack.append(")" if mark == "(" else "）")
        elif mark in ")）":
            if not stack or stack.pop() != mark:
                return
            if not stack and head:
                yield head, text[start : token.start()], token.end()
        elif len(mark) == 1:
            return


def _has_top_level_sep(code):
    depth = 0
    for token in _NOTE_PART.finditer(code):
        mark = token[0]
        if mark in "(（":
            depth += 1
        elif mark in ")）":
            depth -= 1
            if depth < 0:
                return True
        elif not depth and token[1] in (",", "，", ";", "；"):
            return True
    return depth != 0


def _note_pattern(inner):
    # Only top-level list separators may vary. A code span may lose its
    # delimiters, but its contents (including call arguments) stay literal.
    pieces = []
    offset = depth = 0
    for token in _NOTE_PART.finditer(inner):
        mark = token[0]
        if mark in "(（":
            depth += 1
        elif mark in ")）":
            depth -= 1
        elif not depth and (token[1] or mark.startswith("`")):
            pieces.append(re.escape(inner[offset : token.start()]))
            if token[1]:
                delimiter = "[,，;；]" if token[1] in ",，;；" else re.escape(token[1])
                left_gap = (
                    "[ \t]++"
                    if mark[0] in " \t" and inner[: token.start()][-1:] in "-!<>="
                    else "[ \t]*+"
                )
                right_gap = (
                    "[ \t]++"
                    if mark[-1] in " \t" and inner[token.end() :][:1] in "-!<>="
                    else "[ \t]*+"
                )
                pieces.append(rf"{left_gap}{delimiter}{right_gap}")
            elif (
                inner[: token.start()].rstrip().endswith((".", "．"))
                or inner[token.end() :].lstrip().startswith((".", "．", "(", "（"))
                or (token.start() > 0 and re.match(r"[A-Za-z0-9_]", inner[token.start() - 1]))
                or (token.end() < len(inner) and re.match(r"[A-Za-z0-9_]", inner[token.end()]))
                or _has_top_level_sep(mark[1:-1])
            ):
                # Keep delimiters whenever unwrapping could merge tokens, alter
                # qualification, or split arguments.
                pieces.append(re.escape(mark))
            else:
                pieces.append(rf"(?:{re.escape(mark)}|{re.escape(mark[1:-1])})")
            offset = token.end()
    pieces.append(re.escape(inner[offset:]))
    return "".join(pieces)


def _balanced_code_spans(inner):
    for token in _ANNOTATION_TOKEN.finditer(inner):
        if token[0].startswith("`"):
            depth = 0
            for ch in token[0][1:-1]:
                if ch in "(（":
                    depth += 1
                elif ch in ")）":
                    depth -= 1
                    if depth < 0:
                        return False
            if depth != 0:
                return False
    return True


def _ordinal_rendering(source, candidate):
    heading = re.match(r"^[ \t]*#+[ \t]+", source)
    if not heading:
        return False
    note = _PROSE_REGION.fullmatch(source[heading.end():].strip())
    if not note or not _CJK_HEAD.fullmatch(note[1]) or not re.fullmatch(
        r"[\u4e00-\u9fff①-⑳,，]+", note[2]
    ) or not re.search(r"[\u4e00-\u9fff]", note[2]):
        return False
    if re.search(r"[①-⑳]{2}", note[2]):
        return False
    body = _render_list_numbers(note[2])
    rendered = re.sub(r"^#+[ \t]+", "", candidate.strip())
    return body != note[2] and _ordered_annotations(f"{note[1]}（{body}）", rendered)


def _render_list_numbers(inner):
    return re.sub(r"[①-⑳]", lambda m: str(int(unicodedata.numeric(m[0]))), inner)


def _ordered_annotations(source, candidate):
    """Match the entire line in order. Only outer calls can be discharged."""
    norm_source = unicodedata.normalize("NFKC", source)
    norm_candidate = unicodedata.normalize("NFKC", candidate)
    if _SQL_CONTEXT.search(norm_source) or _SQL_CONTEXT.search(norm_candidate):
        return False
    left = right = 0
    prev_flattened = False
    boundary_ops = _BOUNDARY_OPERATORS | {"["}
    for head, raw, end in _outer_notes(source):
        inner = raw.strip(" \t")
        gap = source[left : head.start()]
        if prev_flattened and not gap and not (
            head[1][:1] in "与和及" and not re.search(r"[A-Za-z_]", inner)
        ):
            # Removing a closing parenthesis directly before another note merges tokens
            # unless a leading conjunction separates the flattened note from a pure prose note.
            return False
        if (
            not inner
            or "\n" in inner
            or _operand_boundaries(
                unicodedata.normalize("NFKC", source[: head.start()]),
                unicodedata.normalize("NFKC", source[end:]),
                boundary_ops,
            )
        ):
            return False
        if left and _LIST_GAP.fullmatch(gap):
            separator = _LIST_GAP.match(candidate, right)
            if not separator:
                return False
            right = separator.end()
        elif candidate.startswith(gap, right):
            right += len(gap)
        else:
            return False
        body = _note_pattern(inner)
        pattern = rf"(?P<open>[（(])[ \t]*+{body}[ \t]*+[）)]"
        outside_code = re.sub(r"`[^`\r\n]+`", " ", inner)
        if (
            (
                not re.search(r"[+*/÷×()（）]|(?:^|[ \t])-[ \t]+", outside_code)
                and _balanced_code_spans(inner)
            )
            or _CODE_TUPLE.fullmatch(inner)
            or re.fullmatch(r"[\u4e00-\u9fff]+(?:[ \t]*/[ \t]*[\u4e00-\u9fff]+)+", inner)
        ):
            pattern += rf"|[:：,，][ \t]*+{body}"
            # An explicit gloss can introduce a token, example or directed pair.
            # Keep its exact spelling and direction, including case and units.
            if re.fullmatch(r"(?:如[ \t]+)?\w+(?:[ \t]*[→←↔][ \t]*\w+)?", inner):
                pattern += rf"|[,，]?[ \t]*即[ \t]*+{re.escape(inner)}"
        match = re.compile(rf"{head[1]}[ \t]*+(?:{pattern})").match(candidate, right)
        if not match or _operand_boundaries(
            unicodedata.normalize("NFKC", candidate[: match.start()]),
            unicodedata.normalize("NFKC", candidate[match.end() :]),
            boundary_ops - {"."},
        ):
            return False
        if match["open"] and (match["open"], match[0][-1]) not in {("(", ")"), ("（", "）")}:
            return False
        prev_flattened = not match["open"]
        left, right = end, match.end()
    tail = candidate[right:]
    if prev_flattened and source[left:] and source[left : left + 1] not in " \t,，;；。.、:：":
        return False
    return bool(left) and (source[left:] == tail or (left == len(source) and tail in {"。", "."}))


def _outer_annotation_calls(text):
    # A conjunction can become part of the following call head after
    # flattening. Extract from the complete matched line in either direction.
    return {call for call in _facts_plain(text, outer_only=True)[1] if _CJK_HEAD.fullmatch(call[1])}


def _owned_annotation(source, candidate, *, reverse=False):
    """Prove a rendering, including all text on either side of each note."""
    if _ordered_annotations(source, candidate):
        return _outer_annotation_calls(candidate if reverse else source)
    if _SQL_CONTEXT.search(unicodedata.normalize("NFKC", source)) or _SQL_CONTEXT.search(
        unicodedata.normalize("NFKC", candidate)
    ):
        return set()
    for clause in _CLAUSE_TOKEN.finditer(source):
        content = clause[0].strip()
        note = _PROSE_REGION.match(content)
        if not note or not _CJK_HEAD.fullmatch(note[1]):
            continue
        tail = content[note.end() :]
        if tail and not _PROSE_LABEL.fullmatch(tail):
            continue
        before, after = source[: clause.start()], source[clause.end() :]
        if (
            _operand_boundaries(
                unicodedata.normalize("NFKC", before),
                unicodedata.normalize("NFKC", after),
                _BOUNDARY_OPERATORS | {"["},
            )
            or before.count("(") + before.count("（") != before.count(")") + before.count("）")
            or not candidate.startswith(before)
            or not candidate.endswith(after)
        ):
            continue
        replacement = candidate[len(before) : len(candidate) - len(after)].strip()
        if replacement.endswith(tail):
            replacement = replacement.removesuffix(tail)
            if _owned_rendering(
                *note.groups(), replacement, allow_terminal_period=not after and not tail
            ):
                return _facts_plain(replacement if reverse else note[0])[1]
    return set()


def _boundary_annotations(source, claims, *, reverse=False, raw_source=None):
    """Only one claim may account for the entire ordered evidence."""
    if len(claims) != 1:
        return set()
    candidate = _complete_claim(claims[0])
    stage1 = hasattr(claims[0], "summary_claim")
    actual_source = raw_source if raw_source is not None else source
    row = _qualified_row(actual_source, claims)
    if row is not None and not reverse:
        return row
    sequence = _annotation_sequence(actual_source)
    if not sequence or sequence != _annotation_sequence(candidate):
        if stage1 and raw_source is None:
            return set()
        return _owned_annotation(actual_source, candidate, reverse=reverse)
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
    text,
    candidate,
    calls,
    missing,
    preserved_annotations,
    claims=None,
    *,
    allow_subset=False,
    ordered=False,
):
    if allow_subset or ordered:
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


def _facts_plain(text, *, outer_only=False):
    text = _normalize_comparisons(text)
    comparisons = {
        (op, Decimal(value), unit or "") for op, value, unit in _COMPARISON.findall(text)
    }
    if "(" not in text:
        return comparisons, set()
    calls = {
        (neg, name, tuple(parse_formula_ast(arg) or ("raw", arg) for arg in args))
        for neg, name, args in _extract_calls(text, include_annotations=True, outer_only=outer_only)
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
        heading_lines=(raw_source if raw_source is not None else text, candidate),
    )


def _local_qualification(source, claims):
    # A filter obligation may quote just the prose cell. Its predicate is
    # checked against the enclosing evidence, not this local fragment.
    if not claims or len(claims) != 1:
        return False
    note = _PROSE_REGION.fullmatch(source)
    if not note or not _CJK_HEAD.fullmatch(note[2]):
        return False
    claim = claims[0]
    candidate = _complete_claim(claim)
    if hasattr(claim, "assertion") and (
        claim.statement_type != "filter" or candidate != project_markdown(claim.assertion)
    ):
        return False
    return bool(
        re.search(
            rf"[,，;；]\s*{re.escape(note[1])}\s*[,，:：—]\s*{re.escape(note[2])}$", candidate
        )
    )


def _compound_prose(text):
    # Preserve quoted literals when comparing projected punctuation and spacing.
    return _predicate_spacing(text.replace("，", ","))


def _unpacked_note_drift(source, candidate, claims, *, allow_subset):
    # A prose rendering can remove the last call or leave an unrelated SQL
    # call behind. Neither case proves that the original qualification survived.
    if claims and len(claims) == 1:
        candidate = _complete_claim(claims[0])
    if source == candidate or "|" in source:
        return False
    if not claims and any(name.isascii() for _, name, _ in _extract_calls(source)):
        # A suppressed trailing annotation must leave the entire executable span intact.
        sql_notes = set(_sql_annotations(source))
        for note in _PROSE_REGION.finditer(source):
            if (False, note[1], (note[2],)) in sql_notes and not source[note.end():].strip():
                sql = source[:note.start()].strip()
                return candidate.removesuffix(note[0]).strip() != sql
    end = note_count = 0
    standalone = True
    sql_ctx = bool(_SQL_CONTEXT.search(unicodedata.normalize("NFKC", source)))
    for head, inner, stop in _outer_notes(source):
        note_count += 1
        if "(" in inner or "（" in inner:
            if not sql_ctx:
                return True
            standalone = False
            break
        if source[end : head.start()].strip(" \t,，、;；"):
            standalone = False
        end = stop
    standalone = standalone and end and source[end:] in {"", "。", "."}
    for note in _PROSE_REGION.finditer(source):
        label, inner = note.groups()
        if not _CJK_HEAD.fullmatch(label.rsplit(".", 1)[-1]):
            continue
        if not claims and note[0] != source and label not in candidate and inner not in candidate:
            # A standalone comparison can be checked against a larger span.
            if _COMPARISON.search(candidate) and not _PROSE_REGION.search(candidate):
                continue
        # Another call with the same argument cannot vouch for this owner.
        norm_source_note = note[0]
        norm_candidate = candidate
        if _PERCENT_NOTE.fullmatch(inner):
            norm_source_note = norm_source_note.replace("≥", ">=").replace("≤", "<=")
            norm_candidate = norm_candidate.replace("≥", ">=").replace("≤", "<=")
            norm_inner = inner.replace("≥", ">=").replace("≤", "<=")
        else:
            norm_inner = inner
        if norm_source_note in norm_candidate or re.search(
            rf"(?<![\w.]){re.escape(label)}\s*[（(]{re.escape(norm_inner)}[）)]", norm_candidate
        ):
            # A repeated substring alone cannot prove order or scope when
            # the entire evidence consists of annotations.
            if standalone and (not claims or len(claims) == 1):
                stage2_claim = bool(claims and hasattr(claims[0], "assertion"))
                target_text = (
                    project_markdown(claims[0].assertion).strip()
                    if stage2_claim
                    else norm_candidate
                )
                if _PERCENT_NOTE.fullmatch(inner):
                    target_text = target_text.replace("≥", ">=").replace("≤", "<=")
                if norm_source_note == target_text:
                    continue
                if (
                    stage2_claim
                    and note_count == 1
                    and norm_source_note in target_text
                    and not re.search(r"[。.]{2}", target_text)
                    and _CLAUSE_NEGATION.findall(target_text) == _CLAUSE_NEGATION.findall(source)
                ):
                    continue
                key = _annotation_sequence(source)
                return not key or key != _annotation_sequence(target_text)
            continue
        if claims and len(claims) != 1:
            # A shared span may link an independent predicate and a complete
            # prose clause to separate claims. Never assemble the note across them.
            if (
                note[0] != source
                and note[0] in _PROSE_CLAUSE_SEP.split(source)
                and sum(_owned_rendering(label, inner, _complete_claim(claim)) for claim in claims)
                == 1
            ):
                continue
            return True
        if "(" in candidate or "（" in candidate:
            sequence = _annotation_sequence(source)
            if sequence and sequence == _annotation_sequence(candidate):
                return False
        if _owned_annotation(source, candidate):
            return False
        if allow_subset and _CJK_HEAD.fullmatch(inner) and candidate.endswith(label):
            if _CJK_HEAD.fullmatch(candidate) and candidate != label and inner not in candidate:
                continue
        # Compound qualifications can vary spacing around comparison operators.
        if (
            note[0] == source
            and re.search(r"[,，]", inner)
            and not re.search(r"['\"`]|->|<-|-[ \t]+[<>]|![ \t]+=", inner)
        ):
            if re.fullmatch(r"[\u4e00-\u9fff①-⑳,，]+", inner) and not re.search(r"[①-⑳]{2}", inner):
                inner = _render_list_numbers(inner)
            if _owned_rendering(label, _compound_prose(inner), _compound_prose(candidate)):
                continue
        return True
    return False


def _predicate_spacing(text):
    return re.sub(
        r"'(?:[^'\\]|\\.)*'|\"(?:[^\"\\]|\\.)*\"|[ \t]*([<>!=]+)[ \t]*",
        lambda m: m[1] if m[1] else m[0],
        text.strip(),
    )


def _table_cells(text, count=2):
    row = text.strip().removeprefix("|").removesuffix("|")
    if any(ch in row for ch in "\r\n") or r"\|" in row or row.count("`") % 2:
        return None
    cells = tuple(cell.strip() for cell in row.split("|"))
    if len(cells) != count or not all(cells) or any(c.count("`") % 2 for c in cells):
        return None
    return cells


def _sql_expression(value):
    try:
        (tree,) = sqlglot.parse(value, read="doris")
        return tree
    except (sqlglot.errors.SqlglotError, ValueError, RecursionError):
        return None


_FREQUENCY_QUALIFIER = re.compile(r"((?:[<>]=?|[≥≤])\d+(?:\.\d+)?%)[\u4e00-\u9fff]*")


def _annotation_literal(note, content, literal):
    frequency = _FREQUENCY_QUALIFIER.fullmatch(content)
    return literal in (note, content) or bool(frequency and literal == frequency[1])


def _malformed_filter_annotation(source, literal):
    """Recognize filter notes even when the enclosing row cannot authenticate them."""
    if "|" not in source or "\n" in source.strip():
        return False
    for cell in source.strip().removeprefix("|").split("|")[1:]:
        note = cell.strip()
        match = _PROSE_REGION.fullmatch(note)
        if (
            not match and re.search(r"筛选|过滤", note) and any(ch in note for ch in "()（）")
            and (not literal or literal == source or literal in note or note in literal)
        ):
            return True
        if match and re.search(r"筛选|过滤", match[1]) and (
            literal == source or _annotation_literal(note, match[2], literal)
        ):
            return _filter_annotation_row(source, note) is None
    return False


def _filter_annotation_row(source, literal):
    cells = _table_cells(source) if "|" in source else None
    match = cells and _PROSE_REGION.fullmatch(cells[1])
    expr = _sql_expression(cells[0]) if match else None
    if isinstance(expr, exp.Paren):
        expr = expr.unnest()
    if (
        match and _annotation_literal(cells[1], match[2], literal)
        and isinstance(expr, (exp.Predicate, exp.Connector, exp.Not))
    ):
        return cells, match[2]
    return None


_EXCLUSION_WORDS = (
    r"exclude[ds]?|excluding|except|excepted|excepting|omit\w*|without|forbidden|prohibited"
)
_NEGATIVE = re.compile(
    rf"不|未|无|非|禁止|除外|排除|剔除|以外|!=|<>|≠|\b(?:no|not|never|cannot|[a-z]+n['’]t|unless|{_EXCLUSION_WORDS})\b",
    re.I,
)
_GREATER = r"大于|高于|晚于|超过|\b(?:more|greater) than"
_LESS = r"小于|低于|早于|\bless than"
_AT_LEAST = r"大于或?等于|至少|\b(?:at least|no less than)"
_AT_MOST = r"小于或?等于|至多|\b(?:at most|no more than)"
_COUNT_UNIT = r"[项个条种组类次份件位笔]"
_CJK_NUM_COUNT = re.compile(rf"[一二两三四五六七八九十百千万零〇]+[ \t]*{_COUNT_UNIT}")


def _bounded_label(value):
    value = value.strip()
    return bool(
        len(value) <= 32
        and re.fullmatch(r"(?:[^\W\d]+|[A-Za-z]+ [\u4e00-\u9fff]+)", value)
        and not re.search(r"符合|只限|限于|\b(?:only|except)\b", value, re.I)
        and not _CJK_NUM_COUNT.search(value)
        and (" " not in value or _heading_semantics(value.split(" ", 1)[1]))
        and not _NEGATIVE.search(value)
        and not re.search(
            rf"{_GREATER}|{_LESS}|{_AT_LEAST}|{_AT_MOST}|等于|属于|允许|要求|"
            r"全|所有|任[一意何]|均可|一律|始终|适用|通用|"
            r"若|如果|仅|当|必须|应当|可用|成立|满足|缺失|时$|[和与或及]|"
            r"(?:all|always|any|global|unlimited|if|when)\b",
            value,
            re.I,
        )
    )


def _heading_semantics(scope):
    return (
        not scope.isascii()
        and "_" not in scope
        and not scope.startswith(("仅", "只", "限"))
        and not re.search(
            r"全局|全部|所有|各|每|通用|不限|任意|为|等于|包含|启用|应用|有效|无效|可用|不可用|"
            r"存在|缺失|满足|符合|大于|小于|排除|除外|不计入|采用|路由|已|是|不是|登录|属于|仅限|只限|位于",
            scope,
        )
    )


def _safe_heading_label(scope):
    scope = scope.strip()
    return _bounded_label(scope) and _heading_semantics(scope)


_ANNOTATION_HEADING = re.compile(r"(?:口径变体|指标变体|指标|主题)[：:]\s*(.+)")


def _annotation_heading(scope, target):
    if _safe_heading_label(scope):
        return True
    heading = _ANNOTATION_HEADING.fullmatch(scope)
    return bool(heading and heading[1] == target and _safe_heading_label(target))


def _predicate_column_name(predicate: str) -> str | None:
    expr = _sql_expression(predicate)
    if expr is None:
        return None
    inner = expr.unnest()
    if isinstance(inner, exp.Not):
        inner = inner.this.unnest()
    if not isinstance(inner, exp.Predicate) or not isinstance(inner.this, exp.Column):
        return None
    cols = list(expr.find_all(exp.Column))
    if len(cols) != 1 or cols[0] is not inner.this or not inner.this.name:
        return None
    if any("." in part.name for part in inner.this.parts):
        return None
    return ".".join(part.name for part in inner.this.parts)


def _annotation_owner_matches(claim, target, predicate):
    if claim.target and claim.target != target:
        return False
    name = claim.object_name.strip()
    if not name or name == target:
        return True
    if claim.statement_type == "definition" and name == predicate:
        return True
    return (
        bool(target) and claim.target == target and claim.statement_type == "filter"
        and name == _predicate_column_name(predicate)
    )


def _annotation_role_matches(note, label):
    return not (
        re.search(r"默认|可选|示例", note)
        and re.search(r"强制|必选|必填|必须|应当|一律|禁止|不得|排除|非默认", label)
    )


def _filter_annotation_preserved(row, claims, *, source=None):
    cells, content = row
    predicate, note = cells
    if len(claims) != 1 or getattr(claims[0], "statement_type", None) != "filter":
        return False
    claim = claims[0]
    return (
        not (claim.formula or claim.exceptions or claim.filters or any(claim.interval))
        and _annotation_owner_matches(claim, claim.target, predicate)
        and _annotation_role_matches(note, claim.scope)
        and _table_cells(claim.assertion) == cells
        and (
            claim.conditions in (cells, (predicate, content))
            or (
                claim.conditions == (predicate,)
                and source is not None
                and claim.assertion.strip() in (
                    source.strip(), source.strip().removeprefix("|").removesuffix("|").strip()
                )
                and (not claim.scope or _annotation_heading(claim.scope, claim.target))
            )
        )
        and _filter_note_preserved(note, predicate, claim)
    )


def _annotation_metadata_preserved(claim):
    return claim.unit in {"", "不适用"} and (
        claim.scope in {"", "全局", "不适用", "全部"}
        or _annotation_heading(claim.scope, claim.target)
    )


def _definition_annotation_preserved(row, definition, related, *, source):
    """The caller groups related claims by frozen evidence anchor."""
    cells, content = row
    predicate, note = cells
    filters = [c for c in related if c.statement_type == "filter"]
    if (
        not definition.target
        or not _annotation_owner_matches(definition, definition.target, predicate)
        or any(not _annotation_owner_matches(c, definition.target, predicate) for c in related)
        or not _filter_annotation_preserved(row, filters, source=source)
    ):
        return False
    witness = filters[0]
    return (
        witness.target == definition.target
        and witness.scope == definition.scope
        and witness.interval == definition.interval
        and _annotation_metadata_preserved(definition)
        and _annotation_metadata_preserved(witness)
        and not (definition.formula or definition.exceptions or definition.filters)
        # A bare percentage loses the role supplied by the annotation head.
        and (definition.assertion.strip() == note or _table_cells(definition.assertion) == cells)
        and definition.conditions in (
            (), (predicate,), (note,), (content,), cells, (predicate, content)
        )
    )


def _filter_note_preserved(note, predicate, claim):
    """Prove the complete prose cell independently of the executable formula."""
    fields = _claim_fields(claim)
    assertion = fields[0].strip(" 。.")
    cells = assertion.strip("|").split("|")
    if len(cells) == 2 and cells[0].strip() == predicate:
        assertion = cells[1].strip()
    elif assertion.startswith(predicate):
        assertion = assertion[len(predicate):].lstrip(" ,，;；\n")
    match = _PROSE_REGION.fullmatch(note)
    if not match or not _CJK_HEAD.fullmatch(match[1]):
        return False
    owner, content = match.groups()
    if not re.fullmatch(r"[\w \t→←↔]+", content):
        # Percentage qualifiers are safe only as a verbatim second cell.
        return bool(
            not getattr(claim, "formula", None)
            and _FREQUENCY_QUALIFIER.fullmatch(content)
            and assertion == note
            and fields[1:] in ((predicate,), (predicate, note), (predicate, content))
        )
    notes = [field for field in fields[1:] if field != predicate]
    if any(field != content and not _ordered_annotations(note, field) for field in notes):
        return False
    if assertion == owner:
        return content in notes
    if not assertion:
        return any(field != content for field in notes)
    return _ordered_annotations(note, assertion)


def _split_predicate_row(source, candidate, claims):
    """Check the two assertion blocks before projection loses field ownership."""
    if "|" not in source:
        return None
    roles = (
        {getattr(c, "statement_type", ""): c for c in claims}
        if claims and len(claims) == 2 else {}
    )
    typed = roles.keys() == {"filter", "formula"}
    definition_pair = roles.keys() == {"filter", "definition"}
    if not typed and not definition_pair and candidate.count("|") <= source.count("|"):
        return None
    cells = _table_cells(source)
    if not cells or not (row := _filter_annotation_row(source, cells[1])):
        return False if definition_pair and _malformed_filter_annotation(source, source) else None
    if definition_pair:
        return (
            candidate == "\n".join(_complete_claim(c) for c in claims)
            and _definition_annotation_preserved(row, roles["definition"], claims, source=source)
        )
    predicate, note = cells
    rhs = re.fullmatch(r".+?(?:<=|>=|<>|!=|[=<>])\s*([A-Za-z_]\w*\(.*\))", predicate)
    if not rhs or not isinstance(_sql_expression(rhs[1]), exp.Func):
        return None
    call = rhs[1]
    if claims:
        if not typed:
            return None
        filt, formula = roles["filter"], roles["formula"]
        return (
            candidate == "\n".join(_complete_claim(c) for c in claims)
            and all(c.assertion.strip() == source.strip() for c in claims)
            and (not formula.target or formula.target == filt.target)
            and _filter_annotation_preserved(row, [filt], source=source)
            and formula.formula == call
            and not (formula.exceptions or formula.filters)
            and formula.conditions in ((), (predicate,))
            and all(
                not any(c.interval)
                and c.unit in {"", "不适用"}
                and (not c.scope or _annotation_heading(c.scope, c.target))
                and not any(_facts_plain(c.scope))
                for c in claims
            )
        )
    # The full-span caller can supply only the flattened claim text. Require
    # one exact row per block and account for every non-metadata line.
    blocks = []
    for line in candidate.splitlines():
        if line.strip() == source.strip():
            blocks.append([])
        elif not blocks:
            return False
        else:
            blocks[-1].append(line)
    if len(blocks) != 2:
        return False
    # Scope is the last field. Never consume a repeated row field as a heading.
    unit_token = re.compile(
        r"^(?:千克|公斤|毫克|微克|克|吨|毫米|厘米|分米|千米|公里|米|平方米|立方米|"
        r"毫升|升|小时|分钟|毫秒|微秒|纳秒|百分比|百分点|万分比|千分比|万元|亿元|"
        r"千元|百元|元|角|分|天|日|月|年|周|季|秒|时|个|件|笔|次|条|份|张|单|人|户|台|套)$"
    )
    targets = set()
    has_scope = []
    for block in blocks:
        popped = False
        if block and block[-1] not in (predicate, call, note, row[1]):
            scope = block.pop()
            heading = _ANNOTATION_HEADING.fullmatch(scope)
            if heading:
                targets.add(heading[1])
            elif len(scope) < 2 or unit_token.fullmatch(scope):
                return False
            if not _annotation_heading(scope, heading[1] if heading else ""):
                return False
            popped = True
        has_scope.append(popped)
    paired = list(zip(blocks, has_scope, strict=True))
    return len(targets) <= 1 and any(
        (
            a in ([call], [call, predicate], [call, "不适用", predicate])
            or (a_scoped and a == [call, "不适用"])
        )
        and b
        in (
            [predicate],
            ["不适用", predicate],
            [predicate, note],
            ["不适用", predicate, note],
            [predicate, row[1]],
            ["不适用", predicate, row[1]],
        )
        for (a, a_scoped), (b, _) in (paired, paired[::-1])
    )


def _qualified_row(source, claims):
    """Recognize a predicate and qualification, optionally headed by its field."""
    if not claims or "|" not in source:
        return None
    def row_cells(text):
        row = text.strip().removeprefix("|").removesuffix("|")
        return [cell.strip() for cell in row.split("|")]

    cells = row_cells(source)
    if len(cells) != 2 or not cells[0]:
        return None
    predicate, qualification = cells
    if (
        len(claims) == 1
        and getattr(claims[0], "statement_type", None) == "filter"
        and getattr(claims[0], "formula", None)
        and _extract_calls(predicate)
        and _filter_note_preserved(qualification, predicate, claims[0])
    ):
        return _facts_plain(qualification)[1]
    candidate_text = (
        claims[0]
        if len(claims) == 1 and isinstance(claims[0], str)
        else (
            getattr(claims[0], "summary_claim", None)
            if len(claims) == 1 and not hasattr(claims[0], "assertion")
            else None
        )
    )
    if (
        isinstance(candidate_text, str)
        and source != candidate_text
        and _extract_calls(predicate)
        and _PROSE_REGION.fullmatch(qualification)
        and _outer_annotation_calls(qualification)
        and "|" in candidate_text
    ):
        rendered = row_cells(candidate_text)
        if len(rendered) != 2 or rendered[0] != predicate or not _ordered_annotations(
            qualification, rendered[1]
        ):
            return set()
        return _facts_plain(qualification)[1]
    note = _PROSE_REGION.fullmatch(qualification)
    if not note or not _CJK_HEAD.fullmatch(note[1]) or not _PERCENT_NOTE.fullmatch(note[2]):
        return None
    fields = _complete_claim(claims[0]).splitlines()
    if len(fields) == 3 and re.match(rf"{re.escape(fields[0])}\b", predicate):
        fields = fields[1:]
    if len(fields) != 2:
        return set() if fields == [predicate] else None
    if len(claims) != 1 or _predicate_spacing(fields[0]) != _predicate_spacing(predicate):
        return set()
    condition = fields[1]
    # Stage 2 normalizes comparison symbols in the evidence before binding.
    if hasattr(claims[0], "assertion"):
        condition = condition.replace("≥", ">=").replace("≤", "<=")
    if condition == qualification or _owned_rendering(*note.groups(), condition):
        return _facts_plain(qualification)[1]
    return set()


def _case_note_calls(source, candidate, claims):
    # Prove the typed ELSE operand against a single intact CASE before
    # discounting a repeated prose suffix in the reverse call comparison.
    sql = source.strip()
    if not candidate.startswith(sql):
        return set()
    tail = candidate[len(sql):].strip()
    if claims and len(claims) == 1 and hasattr(claims[0], "assertion"):
        claim = claims[0]
        if claim.formula and claim.formula.strip() != sql:
            return set()
        non_default_unit = (
            claim.unit and "unit" not in claim.defaulted_fields and claim.unit != "不适用"
        )
        if claim.filters or non_default_unit or any(claim.interval):
            return set()
        else_notes = [
            entry.strip()
            for entry in (*claim.conditions, *claim.exceptions)
            if re.search(r"[（(]\s*ELSE\b", entry, re.I)
        ]
        if claim.assertion.strip() == sql and len(else_notes) == 1:
            tail = else_notes[0]
        elif claim.assertion.startswith(sql) and not else_notes:
            tail = claim.assertion[len(sql):].strip()
        else:
            return set()
    return _typed_case_note_calls(sql, tail)


def _typed_case_note_calls(sql, tail):
    if re.search(r"--|/\*|#", sql):
        return set()
    tree = _parse_expression_tree(sql, allow_placeholder=False)
    case = tree.this if isinstance(tree, exp.Sum) else tree
    if not isinstance(case, exp.Case) or len(list(case.find_all(exp.Case))) != 1:
        return set()
    fallback = case.args.get("default")
    if len(case.args["ifs"]) != 1 or not isinstance(fallback, (exp.Literal, exp.Boolean, exp.Null)):
        return set()
    literal = fallback.sql()
    value = re.escape(literal)
    suffix = re.fullmatch(
        rf"(?:条件(?:未|不)成立时[,，]?[ \t]*)?(?:每行以[ \t]*{value}[ \t]*)?"
        rf"(参与求和|参与加总|取值|默认值)(?:（ELSE[ \t]+{value}）|\(ELSE[ \t]+{value}\))[。.]?",
        tail,
    )
    if not suffix or ("求和" in suffix[1] or "加总" in suffix[1]) and not isinstance(tree, exp.Sum):
        return set()
    return _facts_plain(suffix[0])[1]


_COMPAT_DIGIT = re.compile(r"[①-⑳¹²³⁰⁴-⁹]")


def _raw_executable_calls(text):
    return {
        (neg, name, args)
        for neg, name, args in _extract_calls(text, raw=True, include_annotations=True)
        if not _CJK_HEAD.fullmatch(name)
    }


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
    heading_lines=None,
):
    codes = []
    original = raw_source if raw_source is not None else text
    split = None
    if allow_prose_parenthetical and text in original:
        split = _split_predicate_row(original, candidate, claims)
        if split is False:
            codes.append("FORMULA_OR_UNIT_DRIFT")
        elif split:
            candidate, claims, candidate_facts = text, None, None
    # A local qualifier has no SQL facts of its own. When the enclosing row
    # is available, verify both raw cells before comparing the fragment.
    if not split and raw_source and (row := _filter_annotation_row(raw_source, text)):
        cells, _ = row
        if claims:
            claim = claims[0]
            preserved = (
                _filter_annotation_preserved(row, claims, source=raw_source)
                and candidate == _complete_claim(claim)
                and (not heading_lines or heading_lines[1] == claim.text)
            )
        else:
            preserved = _table_cells(candidate) == cells
        if not preserved:
            codes.append("FORMULA_OR_UNIT_DRIFT")
        else:
            # Only the first cell and its exact condition duplicate are owned
            # by the predicate. Recompute facts from all remaining fields.
            remainder = [cells[1]]
            if claims:
                remainder.extend((claim.unit, *claim.conditions[1:], claim.scope))
                if any(any(_facts_plain(field)) for field in (claim.unit, claim.scope)):
                    codes.append("FORMULA_OR_UNIT_DRIFT")
            candidate_facts = _facts_plain("\n".join(remainder))
    elif split is None and raw_source and _malformed_filter_annotation(raw_source, text):
        codes.append("FORMULA_OR_UNIT_DRIFT")
    annotations = False
    before, calls = source_facts or _facts_plain(text)
    after, expressions = candidate_facts or _facts_plain(candidate)
    if (
        allow_prose_parenthetical and expressions - calls
        and re.search(r"[（(]\s*ELSE\b", candidate, re.I)
    ):
        expressions = expressions - _case_note_calls(text, candidate, claims)
        if expressions - calls:
            codes.append("FORMULA_OR_UNIT_DRIFT")
    if before and after and not after <= before:
        codes.append("FORMULA_OR_UNIT_DRIFT")
    if (
        not expressions
        and not allow_subset
        and calls
        and ((raw_source and text in raw_source) or re.fullmatch(r"[A-Za-z_]\w*\(.*\)", text))
        and any(name.isascii() for _, name, _ in calls)
    ):
        codes.append("FORMULA_OR_UNIT_DRIFT")
    # A contiguous prose literal can start inside the CJK token captured as
    # a call name. Compare against its enclosing spelling before folding.
    if raw_source and text in raw_source and calls and not allow_subset:
        if (
            allow_prose_parenthetical
            and text != raw_source
            and "|" not in raw_source
            and all(_CJK_HEAD.fullmatch(name) for _, name, _ in calls)
            and not _SQL_CONTEXT.search(text)
            and not _raw_executable_calls(raw_source)
        ):
            assertion = _claim_fields(claims[0])[0] if claims and len(claims) == 1 else candidate
            if assertion.strip() == text.strip() and text in candidate and expressions == calls:
                annotations = True
            elif regions := [
                m[0] for m in _PROSE_REGION.finditer(raw_source) if text in m[0] or m[0] in text
            ]:
                if (
                    text not in assertion
                    or text not in candidate
                    or not all(region in assertion and region in candidate for region in regions)
                ):
                    codes.append("FORMULA_OR_UNIT_DRIFT")
                elif expressions == _facts_plain(raw_source)[1]:
                    calls = expressions
                    annotations = True
    # Preserve raw arguments at every nesting depth before NFKC can merge tokens.
    if calls & expressions and _COMPAT_DIGIT.search(original + candidate):
        raw_src = _raw_executable_calls(original)
        raw_cand = _raw_executable_calls(candidate)
        if not (raw_cand <= raw_src if allow_subset else raw_src == raw_cand):
            codes.append("FORMULA_OR_UNIT_DRIFT")
    if (
        allow_prose_parenthetical
        and not annotations
        and any(not name.isascii() for _, name, _ in calls)
    ):
        local = _local_qualification(original, claims)
        if not local and claims and any(hasattr(claim, "assertion") for claim in claims):
            # Missing source calls and additional executable calls are independent.
            if any(name.isascii() for _, name, _ in expressions - calls):
                codes.append("FORMULA_OR_UNIT_DRIFT")
        row = _qualified_row(original, claims or [candidate])
        if not local and row is None and (not claims or len(claims) == 1):
            rendered = _complete_claim(claims[0]) if claims else candidate
            if claims and hasattr(claims[0], "assertion"):
                claim = claims[0]
                # Default metadata cannot supply a missing qualifier. For a
                # standalone gloss, prove the entire assertion on its own.
                if (
                    not (claim.conditions or claim.exceptions or claim.filters or claim.formula)
                    and not any(claim.interval)
                    and (not claim.unit or "unit" in claim.defaulted_fields)
                    and claim.scope.strip() in {"", "全部", "全局", "不适用", claim.target}
                ):
                    rendered = project_markdown(claim.assertion)
            if original != rendered:
                left, right = heading_lines or (original, rendered)
                annotations = (
                    _ordered_annotations(original, rendered)
                    or _ordinal_rendering(left, rendered)
                    or (not claims and _ordinal_rendering(right, original))
                )
        if row is not None:
            if not row:
                codes.append("FORMULA_OR_UNIT_DRIFT")
        elif (
            not local
            and not annotations
            and _unpacked_note_drift(original, candidate, claims, allow_subset=allow_subset)
        ):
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
            and not annotations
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
            if annotations:
                preserved = _outer_annotation_calls(rendered if allow_subset else original)
            elif allow_subset or not claims:
                preserved = _boundary_annotations(
                    text, claims or [candidate], reverse=allow_subset, raw_source=raw_source
                )
            else:
                preserved = claim_local_prose_annotations(text, claims, raw_source=raw_source)
            if _missing_calls_preserved(
                text,
                candidate,
                calls,
                missing,
                preserved,
                claims=claims,
                allow_subset=allow_subset,
                ordered=annotations,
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
