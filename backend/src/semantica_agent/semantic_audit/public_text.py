"""Pure, dependency-free public-content and SQL disclosure checks."""

import re
import unicodedata
from urllib.parse import unquote

import sqlglot
from sqlglot import exp

_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]*"
_DEFAULT_SCOPE_LABEL = re.compile(
    r"(?:default\s+scope\s*(?:>=|≥)\s*\d{1,3}%(?:\s*fixed)?|"
    r"(?:业务)?默认(?:范围|筛选)\s*[（(]?(?:>=|≥)\s*\d{1,3}%(?:固定)?[）)]?)",
    re.I,
)
_CALENDAR_DATE = re.compile(r"(?<!\d)\d{4}([/-])(?:0?[1-9]|1[0-2])\1(?:0?[1-9]|[12]\d|3[01])(?!\d)")
_QPART = (
    r"(?:`[^`\r\n]{0,128}(?u:\w)[^`\r\n]{0,128}`"
    r'|"[^"\r\n]{0,128}(?u:\w)[^"\r\n]{0,128}"'
    r"|\[[^\]\r\n]{0,128}(?u:\w)[^\]\r\n]{0,128}\])"
)
_ANYPART = rf"(?:{_QPART}|{_IDENTIFIER})"
_UNARY_SIGN = r"[+~-]"
_UNARY = rf"(?:{_UNARY_SIGN}[ \t]*)*"
_ARITH_LHS = rf"(?:\b{_IDENTIFIER}|{_QPART}|\d|\))"
_ARITH_RHS = rf"(?:\d+|\.\d+|\b{_IDENTIFIER}|{_QPART}|\()"
_ARITH_OPERAND = (
    rf"(?:{_QPART}|\b{_IDENTIFIER}(?:[ \t]*\.[ \t]*{_IDENTIFIER})+"
    rf"|\b{_IDENTIFIER}|\d+(?:\.\d+)?|\.\d+|\([^()\r\n]{{1,128}}\))"
)
_BINARY_ARITHMETIC = re.compile(
    rf"(?P<left>{_ARITH_OPERAND})[ \t]*"
    rf"(?P<op>[+*/^&|]|<<|>>|<=>|-)[ \t]*"
    rf"(?P<unary>{_UNARY})"
    rf"(?P<right>{_ARITH_OPERAND}|\()",
    re.I | re.ASCII,
)
_BINARY_ARITHMETIC_ONLY = re.compile(
    rf"(?P<left>{_ARITH_OPERAND})[ \t]*"
    rf"(?P<op>[+*/^&-])[ \t]*"
    rf"(?P<unary>{_UNARY})"
    rf"(?P<right>{_ARITH_OPERAND}|\()",
    re.I | re.ASCII,
)
_UNARY_EXPRESSION = re.compile(
    rf"(?<![\w])(?:{_UNARY_SIGN}[ \t]*){{2,}}(?:{_ARITH_OPERAND}|\()",
    re.I | re.ASCII,
)
_QUALIFIED_SQL_REF = re.compile(
    rf"{_ANYPART}[ \t]*\.[ \t]*{_ANYPART}"
    rf'|{_IDENTIFIER}[`"\]]\.[ \t]*[`"\[]?{_IDENTIFIER}'
    rf'|{_IDENTIFIER}[ \t]*\.[`"\[]{_IDENTIFIER}',
    re.ASCII,
)
_MD_LINK_TARGET = re.compile(r"\]\([^)\r\n]+\)")
_SQL_STRING_LIT = re.compile(r"'(?:''|[^'])*'")
_SQL_MARKERS = re.compile(
    rf"\b(?:LIKE|ILIKE|RLIKE|REGEXP|BETWEEN|IS\s+(?:NOT\s+)?(?:NULL|TRUE|FALSE|UNKNOWN)|ISNULL|NOTNULL|CASE\s+WHEN)\b"
    rf"|\bNOT\s*(?:\(|[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]*\b)"
    rf"|\b{_IDENTIFIER}\s*\("
    rf"|{_ARITH_LHS}[ \t]*[+*/^&][ \t]*(?:{_UNARY}{_ARITH_RHS}|\.\d)"
    rf"|{_ARITH_LHS}[ \t]*(?:&|<<|>>|<=>)[ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|~[ \t]*(?:{_QPART}|\b{_IDENTIFIER}|\d|\()"
    rf"|{_QPART}[ \t]*[+*/^&][ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|{_ARITH_LHS}[ \t]*[+*/^&][ \t]*{_UNARY}{_QPART}"
    rf"|{_ARITH_LHS}[ \t]*%[ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|{_ARITH_LHS}[ \t]+(?:DIV|MOD)[ \t]+{_UNARY}{_ARITH_RHS}",
    re.I | re.ASCII,
)
_UNICODE_SQL_OPS = str.maketrans({"≥": ">=", "≤": "<=", "≠": "!=", "×": "*", "÷": "/", "−": "-"})
_FILTER_ARITH_SQL = re.compile(
    rf"(?:\b{_IDENTIFIER}|{_QPART}|\))[ \t]*(?:[+*/%^&]|[ \t]+-[ \t]+|-[ \t]*(?:[+-]|\.\d))[ \t]*"
    rf"{_UNARY}{_ARITH_RHS}"
    rf"|{_ARITH_LHS}[ \t]*%[ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|{_ARITH_LHS}[ \t]+(?:DIV|MOD)[ \t]+{_UNARY}{_ARITH_RHS}",
    re.I | re.ASCII,
)
_SQL_CLAUSE_OR_OP = re.compile(
    r"\b(?:select|from|where|join|insert|update|delete|drop|union|alter|create|collate)\b"
    r"|\b(?:sum|count|avg|min|max|agg|round|cast|coalesce)\s*\("
    r"|[a-zA-Z_]\w*\.[a-zA-Z_]\w*|[=<>]",
    re.I | re.ASCII,
)
_NON_CJK_SPAN = re.compile(
    r"(?:`(?:``|[^`\r\n])+`|'(?:\\.|''|[^'\\\r\n])*'|"
    r"[A-Za-z0-9_\"\[\]().+\-*/%^&|~!<>=,:;\s]){3,}"
)
_SPAN_SPLIT = re.compile(r"[,;:|!?]+")
_ABBREV_SLASH = re.compile(r"^[A-Z]/[A-Z]$")
_ABBREV_SLASH_TOKEN = re.compile(r"(?<![A-Za-z0-9_])[A-Z]/[A-Z](?![A-Za-z0-9_])")
_HYPHEN_CODE = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Z][A-Z0-9]*(?:-[A-Z0-9]+){2,}|(?:UTF|ISO)-\d+)(?![A-Za-z0-9_])",
    re.ASCII,
)
_SQL_STRONG_AST = (
    exp.Is,
    exp.In,
    exp.Like,
    exp.ILike,
    exp.RegexpLike,
    exp.Between,
    exp.Case,
    exp.Exists,
    exp.NullSafeEQ,
    exp.EQ,
    exp.NEQ,
    exp.GT,
    exp.GTE,
    exp.LT,
    exp.LTE,
    exp.IntDiv,
    exp.BitwiseNot,
    exp.BitwiseLeftShift,
    exp.BitwiseRightShift,
    exp.Select,
    exp.Subquery,
    exp.Collate,
    exp.Cast,
    exp.TryCast,
    exp.Extract,
    exp.Window,
)
_SQL_LOGIC_AST = (exp.Not, exp.And, exp.Or, exp.Xor)
_SQL_BITWISE_AST = (exp.BitwiseAnd, exp.BitwiseOr, exp.BitwiseXor)
_SQL_ARITH_AST = (exp.Add, exp.Mul, exp.Mod, exp.Pow)
_SOURCE = re.compile(
    r"(?<![a-z0-9])(?:(?:a[_-]zone|zone[_-]a)(?u:\s*)/|doc_[a-z0-9_]+)|(?:https?|file)://",
    re.I | re.ASCII,
)
_BUSINESS_FORMULA_UNSAFE = re.compile(
    r"[`;]|--|/\*|[a-z_]\w*\s*\.\s*[a-z_]|[a-z_]\w*\s*\(|\b(?:select|from|where|join|union|insert|update|delete|drop|case|when|group\s+by)\b|[a-z]+_\w+",
    re.I | re.ASCII,
)
_SENSITIVE_PATTERNS = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"),
    re.compile(
        r"(?i)\b(?:api_key|secret_key|password|dtb_dev_key|client_secret|access_token)"
        r"\s*[:=]\s*['\"]?[A-Za-z0-9_!@#$%^&*.-]{8,}"
    ),
)


def has_sensitive_content(text: str) -> bool:
    return any(pattern.search(text) for pattern in _SENSITIVE_PATTERNS)


def has_unsafe_source_scalar(text: str) -> bool:
    return "\x00" in text or bool(_SOURCE.search(unquote(text).replace("\\", "/")))


def unsafe_business_formula(text: str) -> bool:
    if has_unsafe_source_scalar(text):
        return True
    cleaned = "".join(
        "" if unicodedata.category(ch) in ("Cf", "Cc") and not ch.isspace() else ch
        for ch in unicodedata.normalize("NFKC", text)
    )
    normalized = re.sub(r"\s+", " ", cleaned)
    if bool(_BUSINESS_FORMULA_UNSAFE.search(normalized)) or contains_sql_qualified_ref(text):
        return True
    if "'" in normalized or '"' in normalized:
        return contains_sql_predicate_or_expression(text)
    parts = (
        [part.strip() for part in normalized.split("=", 1)]
        if normalized.count("=") == 1
        else [normalized]
    )
    return any(contains_sql_predicate_or_expression(part) for part in parts if part)


def contains_sql_qualified_ref(text: str, *, allow_md_links: bool = False) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    if allow_md_links:
        normalized = _MD_LINK_TARGET.sub("]()", normalized)
    normalized = _SQL_STRING_LIT.sub(" '' ", normalized)
    return bool(_QUALIFIED_SQL_REF.search(normalized))


def _has_physical_token(tree: exp.Expression) -> bool:
    return any(
        bool(col.table)
        or (isinstance(col.this, exp.Identifier) and col.this.quoted)
        or bool(re.fullmatch(_IDENTIFIER, col.name))
        for col in tree.find_all(exp.Column)
    )


def _parses_as_physical_sql(normalized: str) -> bool:
    stripped = normalized.strip()
    if not stripped or stripped.startswith("|") or stripped.count("|") > 1:
        return False
    try:
        tree = sqlglot.parse_one(stripped, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return False
    if isinstance(tree, (exp.Identifier, exp.Literal)):
        return False
    if isinstance(tree, exp.Column):
        return bool(tree.table)
    if any(col.table for col in tree.find_all(exp.Column)):
        return True
    if any(isinstance(node, _SQL_STRONG_AST) for node in tree.walk()):
        return True
    physical = _has_physical_token(tree)
    if any(isinstance(node, _SQL_LOGIC_AST) for node in tree.walk()) and physical:
        return True
    if any(isinstance(node, _SQL_BITWISE_AST) for node in tree.walk()) and (
        physical or any(lit.is_number for lit in tree.find_all(exp.Literal))
    ):
        return True
    if any(isinstance(node, _SQL_ARITH_AST) for node in tree.walk()) and physical:
        return True
    if any(isinstance(node, exp.Div) for node in tree.walk()) and physical:
        return not _ABBREV_SLASH.fullmatch(stripped)
    if any(isinstance(node, exp.Sub) for node in tree.walk()) and physical:
        return bool(
            re.search(r"[ \t]-[ \t]", stripped)
            or any(
                isinstance(col.this, exp.Identifier) and col.this.quoted
                for col in tree.find_all(exp.Column)
            )
            or any(lit.is_number for lit in tree.find_all(exp.Literal))
        )
    return False


def _extract_inline_code_spans(text: str) -> list[str]:
    spans = []
    pos = 0
    length = len(text)
    while pos < length:
        if text[pos] != "`":
            pos += 1
            continue
        start = pos
        while pos < length and text[pos] == "`":
            pos += 1
        ticks = pos - start
        close = pos
        found = -1
        while close < length:
            if text[close] == "`":
                cstart = close
                while close < length and text[close] == "`":
                    close += 1
                if close - cstart == ticks:
                    found = cstart
                    break
            else:
                close += 1
        if found != -1:
            content = text[pos:found]
            if len(content) >= 2 and content[0] == " " and content[-1] == " " and content.strip():
                content = content[1:-1]
            spans.append(content)
            pos = found + ticks
    return spans


def _normalize_multi_backtick_spans(text: str) -> str:
    out = []
    pos = 0
    length = len(text)
    while pos < length:
        if text[pos] != "`":
            out.append(text[pos])
            pos += 1
            continue
        start = pos
        while pos < length and text[pos] == "`":
            pos += 1
        ticks = pos - start
        close = pos
        found = -1
        while close < length:
            if text[close] == "`":
                cstart = close
                while close < length and text[close] == "`":
                    close += 1
                if close - cstart == ticks:
                    found = cstart
                    break
            else:
                close += 1
        if found != -1:
            content = text[pos:found]
            if len(content) >= 2 and content[0] == " " and content[-1] == " " and content.strip():
                content = content[1:-1]
            out.append(f"`{content}`" if re.fullmatch(_IDENTIFIER, content) else content)
            pos = found + ticks
        else:
            out.append(text[start:pos])
    return "".join(out)


def _trim_unbalanced_enclosures(text: str) -> str:
    value = text.strip(" ,;:.|!?\t\r\n")
    changed = True
    while changed and value:
        changed = False
        for opener, closer in (("(", ")"), ("[", "]")):
            while value.endswith(opener) and value.count(opener) > value.count(closer):
                value = value[:-1].rstrip(" ,;:.|!?\t\r\n")
                changed = True
            while value.startswith(closer) and value.count(closer) > value.count(opener):
                value = value[1:].lstrip(" ,;:.|!?\t\r\n")
                changed = True
    return value


def _candidate_sql_fragments(normalized: str):
    seen = set()
    whole = normalized.strip()
    sources = list(_NON_CJK_SPAN.findall(normalized))
    sources.extend(_extract_inline_code_spans(normalized))
    for span in sources:
        candidates = _SPAN_SPLIT.split(span) if _is_md_framed_row(span) else [span]
        if any(sep in span for sep in ",;:|!?") and not _is_md_framed_row(span):
            candidates.extend(_SPAN_SPLIT.split(span))
        for raw_part in candidates:
            part = _trim_unbalanced_enclosures(raw_part)
            variants = [part]
            if "`" in part:
                unwrapped = _trim_unbalanced_enclosures(_normalize_multi_backtick_spans(part))
                if unwrapped != part:
                    variants.append(unwrapped)
                stripped = _trim_unbalanced_enclosures(part.strip("`"))
                if stripped and stripped != part and "`" not in stripped:
                    variants.append(stripped)
            for item in variants:
                if len(item) >= 3 and item != whole and item not in seen:
                    seen.add(item)
                    yield item


def _md_pipe_columns(line: str) -> int:
    stripped = line.strip()
    if "|" not in stripped:
        return 0
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return stripped.count("|") + 1


def _is_md_framed_row(line: str) -> bool:
    stripped = line.strip()
    return (
        len(stripped) >= 3
        and stripped.startswith("|")
        and stripped.endswith("|")
        and stripped.count("|") >= 2
    )


def _is_md_table_delim(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped or "-" not in stripped:
        return False
    inner = stripped.removeprefix("|").removesuffix("|")
    cells = inner.split("|")
    if len(cells) < 2:
        return False
    for cell in cells:
        token = cell.strip()
        if token.startswith(":"):
            token = token[1:]
        if token.endswith(":"):
            token = token[:-1]
        if len(token) < 2 or any(ch != "-" for ch in token):
            return False
    return True


def _markdown_table_lines(text: str) -> set[int]:
    lines = text.splitlines()
    col_counts = [_md_pipe_columns(line) for line in lines]
    table_lines: set[int] = set()
    idx = 0
    total = len(lines)
    while idx < total:
        line = lines[idx]
        if _is_md_framed_row(line):
            table_lines.add(idx)
        if not _is_md_table_delim(line):
            idx += 1
            continue
        cols = col_counts[idx]
        if cols < 2:
            idx += 1
            continue
        table_lines.add(idx)
        if idx > 0 and col_counts[idx - 1] == cols:
            table_lines.add(idx - 1)
        pos = idx + 1
        while pos < total and col_counts[pos] == cols:
            table_lines.add(pos)
            pos += 1
        idx = pos
    return table_lines


def _mask_markdown_table_pipes(text: str) -> str:
    if "|" not in text:
        return text
    table_lines = _markdown_table_lines(text)
    if not table_lines:
        return text
    lines = text.splitlines(keepends=True)
    return "".join(
        line.replace("|", " ") if idx in table_lines else line for idx, line in enumerate(lines)
    )


def _normalize_public_prose(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text).translate(_UNICODE_SQL_OPS)
    normalized = _CALENDAR_DATE.sub(" ", normalized)
    normalized = _HYPHEN_CODE.sub(" ", normalized)
    return _ABBREV_SLASH_TOKEN.sub(" ABBREV ", normalized)


def _contains_binary_arithmetic(normalized: str, *, arithmetic_only: bool = False) -> bool:
    scanned = _mask_markdown_table_pipes(normalized)
    pattern = _BINARY_ARITHMETIC_ONLY if arithmetic_only else _BINARY_ARITHMETIC
    for match in pattern.finditer(scanned):
        operator = match.group("op")
        left = match.group("left")
        right = match.group("right")
        unary = match.group("unary")
        if operator == "/" and _ABBREV_SLASH.fullmatch(match.group(0).strip()):
            continue
        if operator == "-" and not (
            unary
            or re.search(r"[\d_]", left)
            or re.search(r"[\d_]", right)
            or any(ch in left + right for ch in '`"[]().')
            or re.search(r"[ \t]-[ \t]", match.group(0))
        ):
            continue
        return True
    return False if arithmetic_only else bool(_UNARY_EXPRESSION.search(scanned))


def contains_sql_predicate_or_expression(text: str) -> bool:
    normalized = _normalize_public_prose(text)
    if (
        bool(_SQL_CLAUSE_OR_OP.search(normalized))
        or bool(_SQL_MARKERS.search(normalized))
        or _contains_binary_arithmetic(normalized)
        or contains_sql_qualified_ref(text)
        or _parses_as_physical_sql(normalized)
    ):
        return True
    return any(_parses_as_physical_sql(part) for part in _candidate_sql_fragments(normalized))


def contains_sql_arithmetic(text: str) -> bool:
    normalized = _normalize_public_prose(text)
    return bool(_FILTER_ARITH_SQL.search(normalized)) or _contains_binary_arithmetic(
        normalized, arithmetic_only=True
    )


def unsafe_public_text(text: str) -> bool:
    if has_unsafe_source_scalar(text):
        return True
    if _DEFAULT_SCOPE_LABEL.fullmatch(unicodedata.normalize("NFKC", text.strip())):
        return False
    return contains_sql_predicate_or_expression(text)
