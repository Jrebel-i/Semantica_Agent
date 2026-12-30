import re
import unicodedata
from decimal import Decimal

import sqlglot
from sqlglot import exp

from .contracts import AuditDefect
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
    return [
        f"{int(year):04d}-{int(month):02d}-{int(day):02d}"
        for year, _, month, day in _CALENDAR_PARTS.findall(text)
    ]


def extract_calendar_dates(text: str) -> set[tuple[int, int, int]]:
    if "-" not in text and "/" not in text:
        return set()
    return {
        (int(year), int(month), int(day)) for year, _, month, day in _CALENDAR_PARTS.findall(text)
    }


def extract_numeric_facts(text: str) -> set[tuple[Decimal, str]]:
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


def _extract_calls(text):
    text = unicodedata.normalize("NFKC", text)
    if "(" not in text or not _CALL_START.search(text):
        return set()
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
    return calls


def validate_quote(source, quote):
    if not quote.strip() or quote not in source["text"]:
        raise ValueError("引文不属于冻结来源")


def _normalize_comparisons(text: str) -> str:
    return unicodedata.normalize("NFKC", text).replace("≥", ">=").replace("≤", "<=")


_PROSE_PARENTHETICAL = re.compile(r"(?<![\w.])((?:[^\W\d_]|_)[\w.]*)\s*\(([^(),+*/÷×]+)\)")


def _prose_candidate(candidate: str) -> str:
    folded = " ".join(_normalize_comparisons(candidate).casefold().split())
    return re.sub(r"\s*(>=|<=|!=|<>|=|<|>)\s*", r"\1", folded)


def _prose_matches(name: str, arg: str, candidate: str) -> bool:
    return bool(
        re.search(
            rf"(?<![不非未无A-Za-z0-9_]){re.escape(name)}(?:\s*[,，:：;；—–\-]\s*|\s+)"
            rf"{re.escape(arg)}(?=$|[\s,，.。:：;；!！?？)）\]】\"”'’|])",
            candidate,
        )
    )


def prose_parenthetical_preserved(source_fragment: str, candidate: str) -> bool:
    match = _PROSE_PARENTHETICAL.fullmatch(_normalize_comparisons(source_fragment).strip())
    if not match or match[1].isascii():
        return False
    arg = _canonical_arg(match[2])
    tree = parse_formula_ast(arg)
    if not arg or (tree and tree[0] != "value"):
        return False
    return _prose_matches(match[1].casefold(), arg, _prose_candidate(candidate))


def _missing_calls_preserved(text, candidate, calls, missing):
    required = set()
    for name, args in missing:
        if (
            name.isascii()
            or (True, name, args) in calls
            or len(args) != 1
            or not isinstance(args[0], tuple)
            or args[0][0] not in ("raw", "value")
        ):
            return False
        arg = args[0][1]
        if not arg or re.search(r"[()+*/÷×]", arg):
            return False
        required.add((name, arg))

    source = _canonical_arg(_normalize_comparisons(text))
    operators = set("+-*/÷×=<>")
    found = set()
    for match in _PROSE_PARENTHETICAL.finditer(source):
        key = match[1], match[2]
        if key not in required:
            continue
        start, end = match.span()
        if source[start - 1 : start] in operators or source[end : end + 1] in operators:
            return False
        found.add(key)
    folded = _prose_candidate(candidate)
    return found == required and all(_prose_matches(name, arg, folded) for name, arg in required)


def _facts(text):
    text = _normalize_comparisons(text)
    comparisons = {
        (op, Decimal(value), unit or "") for op, value, unit in _COMPARISON.findall(text)
    }
    if "(" not in text:
        return comparisons, set()
    calls = {
        (neg, name, tuple(parse_formula_ast(arg) or ("raw", arg) for arg in args))
        for neg, name, args in _extract_calls(text)
    }
    return comparisons, calls


def structured_defects(
    text, candidate, *, intervals=None, allow_subset=False, allow_prose_parenthetical=True
):
    return _structured_defects(
        text, candidate, intervals, allow_subset, _facts, allow_prose_parenthetical
    )


def _structured_defects(
    text, candidate, intervals, allow_subset, facts, allow_prose_parenthetical=True
):
    codes = []
    before, calls = facts(text)
    after, expressions = facts(candidate)
    if before and after and not after <= before:
        codes.append("FORMULA_OR_UNIT_DRIFT")
    if calls and expressions:
        if any((not neg, name, args) in expressions for neg, name, args in calls):
            codes.append("NEGATION_INVERSION")
        actual = {(name, args) for _, name, args in expressions}
        expected = {(name, args) for _, name, args in calls}
        missing = actual - expected if allow_subset else expected - actual
        if missing and (
            allow_subset
            or not allow_prose_parenthetical
            or not _missing_calls_preserved(text, candidate, calls, missing)
        ):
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
    before_dates = extract_calendar_dates(text)
    after_dates = extract_calendar_dates(candidate)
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
