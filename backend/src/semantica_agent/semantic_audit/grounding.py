import re
import unicodedata
from decimal import Decimal

import sqlglot
from sqlglot import exp

from .contracts import AuditDefect
from .public_text import has_sensitive_content, unsafe_business_formula, unsafe_public_text

_COMPARISON = re.compile(r"(>=|<=|!=|<>|>|<|=)\s*(-?\d+(?:\.\d+)?)\s*(%?)")
_INTERVAL = re.compile(
    r"(\d{4}-\d\d-\d\d)\s*(?:至|到|through|to|and|[-—–~,/])\s*(\d{4}-\d\d-\d\d)", re.I
)
_CALL_TOKEN = re.compile(r"(?<![\w.])(?:(not)\s+)?([\w.]+)\s*\(|[(),]", re.I)


def _canonical_arg(value):
    return re.sub(r"\s*([(),])\s*", r"\1", " ".join(value.split())).casefold()


def _extract_calls(text):
    calls = set()
    stack = []
    for token in _CALL_TOKEN.finditer(text):
        if token[0].endswith("("):
            stack.append((token, [], token.end()))
        elif stack:
            start, args, offset = stack.pop()
            argument = _canonical_arg(text[offset : token.start()])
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


def _facts(text):
    text = unicodedata.normalize("NFKC", text).replace("≥", ">=").replace("≤", "<=")
    comparisons = {(op, Decimal(value), unit) for op, value, unit in _COMPARISON.findall(text)}
    return comparisons, _extract_calls(text)


def structured_defects(text, candidate, *, intervals=None):
    codes = []
    before, calls = _facts(text)
    after, expressions = _facts(candidate)
    if before and after and not after <= before:
        codes.append("FORMULA_OR_UNIT_DRIFT")
    if calls and expressions:
        if any((not neg, name, args) in expressions for neg, name, args in calls):
            codes.append("NEGATION_INVERSION")
        actual = {(name, args) for _, name, args in expressions}
        if any((name, args) not in actual for _, name, args in calls):
            codes.append("FORMULA_OR_UNIT_DRIFT")
    bounds = set(_INTERVAL.findall(text))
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


def _tree_identifiers(tree: exp.Expression) -> set[str]:
    names = set()
    for col in tree.find_all(exp.Column):
        for part in (col.name, col.table, col.db, col.catalog):
            if part:
                names.add(part)
    for table in tree.find_all(exp.Table):
        for part in (table.name, table.db, table.catalog):
            if part:
                names.add(part)
    return {n for n in names if n}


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
    try:
        tree = sqlglot.parse_one(unwrap_markdown_sql(expression), read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return set()
    names = {c.name for c in tree.find_all(exp.Column) if c.name and _ASCII_IDENT.fullmatch(c.name)}
    names.update(
        t.name for t in tree.find_all(exp.Table) if t.name and _ASCII_IDENT.fullmatch(t.name)
    )
    return names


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
    if text != stripped:
        inner_tree = _parse_expression_tree(text, allow_placeholder=not strict)
        inner_ids = (
            _tree_identifiers(inner_tree)
            if inner_tree is not None and not isinstance(inner_tree, exp.Anonymous)
            else set()
        )
        if inner_ids:
            if not stripped.startswith("```") and isinstance(inner_tree, exp.Alias):
                raw_tree = _parse_expression_tree(stripped, allow_placeholder=False)
                if isinstance(raw_tree, exp.Column):
                    return inner_ids | _tree_identifiers(raw_tree)
            return inner_ids
        if not stripped.startswith("```"):
            raw_tree = _parse_expression_tree(stripped, allow_placeholder=False)
            if isinstance(raw_tree, exp.Column):
                return _tree_identifiers(raw_tree)
        if strict:
            raise ValueError("物理表达式无法解析")
        return _fallback_sql_identifiers(text)
    tree = _parse_expression_tree(stripped, allow_placeholder=not strict)
    if tree is not None:
        return _tree_identifiers(tree)
    if strict:
        raise ValueError("物理表达式无法解析")
    return _fallback_sql_identifiers(stripped)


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
    restricted = {
        unicodedata.normalize("NFKC", name).casefold() for name in restricted_identifiers if name
    }
    errors = set()
    for value in _strings(values):
        normalized = unicodedata.normalize("NFKC", value)
        if has_sensitive_content(normalized):
            errors.add("SENSITIVE_CONTENT")
        unsafe = (
            unsafe_business_formula(value) if allow_business_equation else unsafe_public_text(value)
        )
        if unsafe or any(
            re.search(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])", normalized.casefold())
            for name in restricted
        ):
            errors.add("PHYSICAL_LEAK")
    return sorted(errors)
