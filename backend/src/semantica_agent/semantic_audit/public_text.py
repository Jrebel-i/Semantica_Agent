"""Pure, dependency-free public-content and SQL disclosure checks."""

import re
import unicodedata
from datetime import date
from urllib.parse import unquote

import sqlglot
from sqlglot import exp
from sqlglot.dialects.doris import Doris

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


def _binary_pattern(operators):
    return re.compile(
        rf"(?P<left>{_ARITH_OPERAND})[ \t]*(?P<op>{operators})[ \t]*"
        rf"(?P<unary>{_UNARY})(?P<right>{_ARITH_OPERAND}|\()",
        re.I | re.ASCII,
    )


_BINARY_ARITHMETIC = _binary_pattern(r"[+*/^&|]|<<|>>|<=>|-")
_BINARY_ARITHMETIC_ONLY = _binary_pattern(r"[+*/^&-]")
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
_DIVISION_MARKER = rf"{_ARITH_LHS}(?:[ \t]*%[ \t]*|[ \t]+(?:DIV|MOD)[ \t]+){_UNARY}{_ARITH_RHS}"
_SQL_MARKERS = re.compile(
    rf"\b(?:LIKE|ILIKE|RLIKE|REGEXP|BETWEEN|IS\s+(?:NOT\s+)?(?:NULL|TRUE|FALSE|UNKNOWN)|ISNULL|NOTNULL|CASE\s+WHEN)\b"
    rf"|\bNOT\s*(?:\(|[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]*\b)"
    rf"|\b{_IDENTIFIER}\s*\("
    rf"|{_ARITH_LHS}[ \t]*(?:[+*/^&]|<<|>>|<=>)[ \t]*{_UNARY}{_ARITH_RHS}"
    rf"|~[ \t]*(?:{_QPART}|\b{_IDENTIFIER}|\d|\()"
    rf"|{_DIVISION_MARKER}",
    re.I | re.ASCII,
)
_UNICODE_SQL_OPS = str.maketrans({"≥": ">=", "≤": "<=", "≠": "!=", "×": "*", "÷": "/", "−": "-"})
_FILTER_ARITH_SQL = re.compile(
    rf"(?:\b{_IDENTIFIER}|{_QPART}|\))[ \t]*(?:[+*/^&]|[ \t]+-[ \t]+|-[ \t]*(?:[+-]|\.\d))[ \t]*"
    rf"{_UNARY}{_ARITH_RHS}"
    rf"|{_DIVISION_MARKER}",
    re.I | re.ASCII,
)
_SQL_OBJECT = r"(?:table|view|database|schema|index|function)"
_JOIN_KIND = r"(?:left|right|inner|outer|full|cross|semi|anti)"
_SNAKE_IDENT = r"[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]*"
_SQL_CLAUSE_OR_OP = re.compile(
    # A single projection, SQL keyword/literal, or physical snake_case identifier is SQL.
    # Two ordinary words after SELECT/FROM can be prose.
    rf"\bselect\b\s*(?:[*('`\"\[]|\d|(?:distinct|all|case|null|true|false|exists)\b|"
    rf"{_SNAKE_IDENT}\b|"
    rf"{_IDENTIFIER}\b(?:\s*[(,.;)`\"|]|\s*$|\s+(?:as|from|where|limit|union)\b|"
    rf"\s+{_IDENTIFIER}\s+from\b))"
    rf"|\bfrom\b\s*(?:[`\"\[(]|{_SNAKE_IDENT}\b|{_IDENTIFIER}\s*\.\s*{_ANYPART})"
    rf"|\bwhere\b\s*(?:[`\"\[(]|not\b|exists\b|(?:true|false|null)\b|\d|"
    rf"{_SNAKE_IDENT}\b|{_IDENTIFIER}\s*\.\s*{_ANYPART})"
    rf"|\bjoin\b\s*(?:[`\"\[(]|{_IDENTIFIER}\s*\.\s*{_ANYPART})"
    rf"|\bfrom\s+{_IDENTIFIER}\s+(?:as|where|join|group\s+by|order\s+by|limit)\b"
    rf"|\bwhere\s+{_IDENTIFIER}\s+(?:and\b|or\b|(?:not\s+)?(?:in\s*\(|like\b|ilike\b|rlike\b|regexp\b|between\b)"
    rf"|is\s+(?:not\s+)?(?:null|true|false|unknown)\b)"
    rf"|\bselect\s+(?:[a-z]\s+{_IDENTIFIER}|{_IDENTIFIER}\s+[a-z])\s*$"
    rf"|\b{_JOIN_KIND}\s+join\b"
    rf"|\bjoin\s+{_IDENTIFIER}\s+(?:(?:as\s+)?{_IDENTIFIER}\s+)?(?:on|using)\b"
    rf"|\b(?:insert\s+into|update\s+\S+\s+set|delete\s+from|(?:drop|alter)\s+{_SQL_OBJECT}"
    rf"|create\s+(?:or\s+replace\s+)?(?:temp(?:orary)?\s+)?{_SQL_OBJECT}"
    rf"|union(?:\s+all)?\s+select)\b"
    rf"|\bcollate\s+(?:{_ANYPART}|'(?:''|[^'])*')"
    r"|\bcase\s+when\b|\bnot\s*\("
    r"|\b(?:select|from|where|join|insert|update|delete|drop|union|alter|create|collate)\s*(?:/\*|--)"
    r"|\b(?:sum|count|avg|min|max|agg|round|cast|coalesce)\s*\("
    r"|[a-zA-Z_]\w*\.[a-zA-Z_]\w*|[=<>]",
    re.I | re.ASCII,
)
_NON_CJK_SPAN = re.compile(
    r"(?:`(?:``|[^`\r\n])+`|'(?:\\.|''|[^'\\\r\n])*'|"
    r"[A-Za-z0-9_\"\[\]().+\-*/%^&|~!<>=,:;\s]){3,}"
)
_SPAN_SPLIT = re.compile(r"[,;:|!?]+")
_TITLE_WORD = re.compile(r"[A-Z][a-z]{2,}|[A-Z]{2,6}")
_TITLE_TAG = re.compile(r"[A-Z]{1,4}[0-9]{1,2}")
_TITLE_DASH = re.compile(r"(?<![ \t])[ \t]+-[ \t]+")
_METADATA_COUNT = re.compile(r"\d+(?:[ \t]*[次条个])?")
_METADATA_SEPARATOR = re.compile(r"[;；,，、]")
_METADATA_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_CJK_PAREN_CHAR = r"[\u4e00-\u9fff\u3001，,\u2460-\u24730-9]"
_CJK_PAREN = rf"(?:[(（]{_CJK_PAREN_CHAR}*[\u4e00-\u9fff]{_CJK_PAREN_CHAR}*[)）])"
_CJK_RUN = rf"(?:[\u4e00-\u9fff]++|{_CJK_PAREN})+"
_CJK_LABEL = re.compile(rf"^{_CJK_RUN}(?:[ \t]*[:：][ \t]*(?:{_CJK_RUN})?)?[ \t]*")
# Doris tokenizes some clauses as a single multi-word keyword.
_SQL_TITLE_WORDS = frozenset(
    word.upper()
    for registry in (
        Doris.Tokenizer.KEYWORDS,
        Doris.Parser.FUNCTIONS,
        Doris.Parser.FUNCTION_PARSERS,
    )
    for keyword in registry
    for word in keyword.split()
)
_INVISIBLE = re.compile(r"[\u200b-\u200d\u2060\ufeff]")
_TRAILING_MINUS = re.compile(
    r"(?<=[A-Za-z0-9_'\"`\])])[ \t]*-[ \t]*[\r\n][ \t\r\n]*(?=[A-Za-z0-9_'\"`(\[])"
)
_LEADING_MINUS = re.compile(
    rf"(?m)^(?![ \t]*(?:#+|[-*+][ \t]+|\d+\.[ \t]+))"
    rf"([ \t]*(?:{_ARITH_OPERAND}|{_SQL_STRING_LIT.pattern})[ \t]*)"
    rf"[\r\n]+[ \t]*-[ \t\r\n]+"
    rf"(?=(?:{_ARITH_OPERAND}|{_SQL_STRING_LIT.pattern})[ \t]*(?:[\r\n]|$))",
    re.ASCII,
)
_QUOTED_SUBTRACTION = re.compile(
    rf"(?:{_ARITH_OPERAND}|{_SQL_STRING_LIT.pattern})[ \t]*-[ \t]*{_SQL_STRING_LIT.pattern}"
    rf"|{_SQL_STRING_LIT.pattern}[ \t]*-[ \t]*{_ARITH_OPERAND}",
    re.ASCII,
)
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
    normalized = re.sub(r"\s+", " ", _normalize_subtraction(cleaned))
    if bool(_BUSINESS_FORMULA_UNSAFE.search(normalized)) or contains_sql_qualified_ref(text):
        return True
    if "'" in normalized or '"' in normalized:
        return _contains_sql_expression(normalized, allow_titles=False)
    parts = (
        [part.strip() for part in normalized.split("=", 1)]
        if normalized.count("=") == 1
        else [normalized]
    )
    return any(_contains_sql_expression(part, allow_titles=False) for part in parts if part)


def contains_sql_qualified_ref(text: str, *, allow_md_links: bool = False) -> bool:
    normalized = unicodedata.normalize("NFKC", text)
    if "." not in normalized:
        return False
    if allow_md_links:
        normalized = _MD_LINK_TARGET.sub("]()", normalized)
    normalized = _SQL_STRING_LIT.sub(" '' ", normalized)
    return bool(_QUALIFIED_SQL_REF.search(normalized))


def _is_plain_select_or_from_prose(tree, stripped: str) -> bool:
    if not isinstance(tree, exp.Select):
        return False
    if contains_sql_clause_or_operator(stripped):
        return False
    if not tree.expressions and re.fullmatch(r"select", stripped, re.I | re.ASCII):
        return True
    if not re.fullmatch(r"(?:select|from)\s+[a-z]{2,}\s+[a-z]{2,}", stripped, re.I | re.ASCII):
        return False
    if stripped[:4].lower() == "from":
        return True
    # Only exempt SELECT <plain_word> <plain_word> parsed as an unquoted Column alias
    # with no FROM/WHERE/other clauses (rejects literals like SELECT NULL result).
    if any(k != "expressions" and v for k, v in tree.args.items()):
        return False
    if len(tree.expressions) != 1 or not isinstance(tree.expressions[0], exp.Alias):
        return False
    alias = tree.expressions[0]
    return (
        isinstance(alias.this, exp.Column)
        and not alias.this.table
        and isinstance(alias.this.this, exp.Identifier)
        and not alias.this.this.quoted
        and isinstance(alias.args.get("alias"), exp.Identifier)
        and not alias.args["alias"].quoted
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
    if _is_plain_select_or_from_prose(tree, stripped):
        return False

    operators = set()
    physical = quoted = numeric = False
    for node in tree.walk():
        if isinstance(node, _SQL_STRONG_AST):
            return True
        if isinstance(node, exp.Column):
            if node.table:
                return True
            if isinstance(node.this, exp.Identifier) and node.this.quoted:
                physical = quoted = True
            elif re.fullmatch(_IDENTIFIER, node.name):
                physical = True
        elif isinstance(node, exp.Literal) and node.is_number:
            numeric = True
        operators.add(type(node))

    def contains(classes):
        return any(issubclass(kind, classes) for kind in operators)

    if (physical or numeric) and contains(_SQL_BITWISE_AST):
        return True
    if not physical:
        return False
    if contains(_SQL_LOGIC_AST + _SQL_ARITH_AST):
        return True
    if contains(exp.Div):
        return not _ABBREV_SLASH.fullmatch(stripped)
    return contains(exp.Sub) and (
        quoted
        or numeric
        or bool(re.search(r"[ \t]-[ \t]", stripped))
        or (
            contains(exp.Alias)
            and bool(re.search(rf"\bas\s+{_IDENTIFIER}\b", stripped, re.I | re.ASCII))
        )
    )


def _inline_code_spans(text: str):
    """Yield non-overlapping Markdown spans between equally long backtick runs."""
    runs = [match.span() for match in re.finditer(r"`+", text)]
    nearest = {}
    closing = {}
    for start, end in reversed(runs):
        width = end - start
        if width in nearest:
            closing[start] = nearest[width]
        nearest[width] = (start, end)
    offset = 0
    for start, end in runs:
        if start < offset or start not in closing:
            continue
        close, offset = closing[start]
        content = text[end:close]
        if content.startswith(" ") and content.endswith(" ") and content.strip():
            content = content[1:-1]
        yield start, offset, content


def _normalize_multi_backtick_spans(text: str) -> str:
    parts = []
    offset = 0
    for start, end, content in _inline_code_spans(text):
        parts.append(text[offset:start])
        parts.append(f"`{content}`" if re.fullmatch(_IDENTIFIER, content) else content)
        offset = end
    parts.append(text[offset:])
    return "".join(parts)


def _trim_unbalanced_enclosures(text: str) -> str:
    padding = " ,;:.|!?\t\r\n"
    value = text.strip(padding)
    if not value or (value[0] not in ")]" and value[-1] not in "(["):
        return value

    def trim(chars, excess):
        offset = 0
        for ch in chars:
            if ch not in padding:
                if excess.get(ch, 0) <= 0:
                    break
                excess[ch] -= 1
            offset += 1
        return offset

    # Only one end can have excess of a given pair. Count once, then consume each end.
    parens = value.count("(") - value.count(")")
    brackets = value.count("[") - value.count("]")
    left = trim(value, {")": -parens, "]": -brackets})
    right = trim(reversed(value), {"(": parens, "[": brackets})
    return value[left : len(value) - right]


def _candidate_sql_fragments(normalized: str):
    seen = set()
    whole = normalized.strip()
    sources = _NON_CJK_SPAN.findall(normalized)
    if "`" in normalized:
        sources.extend(content for _, _, content in _inline_code_spans(normalized))
    for span in dict.fromkeys(sources):
        framed = _is_md_framed_row(span)
        candidates = [] if framed else [span]
        if framed or _SPAN_SPLIT.search(span):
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
    return stripped.removeprefix("|").removesuffix("|").count("|") + 1


def _is_md_framed_row(line: str) -> bool:
    stripped = line.strip()
    return len(stripped) >= 3 and stripped.startswith("|") and stripped.endswith("|")


def _is_md_table_delim(line: str) -> bool:
    stripped = line.strip()
    if "|" not in stripped or "-" not in stripped:
        return False
    inner = stripped.removeprefix("|").removesuffix("|")
    cells = inner.split("|")
    return len(cells) >= 2 and all(re.fullmatch(r":?-{2,}:?", cell.strip()) for cell in cells)


def _markdown_table_lines(text: str) -> set[int]:
    if "-" not in text:
        return {idx for idx, line in enumerate(text.splitlines()) if _is_md_framed_row(line)}
    table_lines: set[int] = set()
    active = previous = 0
    for idx, line in enumerate(text.splitlines()):
        cols = _md_pipe_columns(line)
        if cols != active:
            active = cols if cols >= 2 and _is_md_table_delim(line) else 0
            if active and previous == cols:
                table_lines.add(idx - 1)
        if (
            active
            or _is_md_framed_row(line)
            or (cols >= 3 and _is_metadata_record(line, masked=True))
        ):
            table_lines.add(idx)
        previous = cols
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


def _is_metadata_date(value: str) -> bool:
    if not _METADATA_DATE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_metadata_title(title: str, *, masked: bool) -> bool:
    # Pipe detection runs after projection may have blanked the separators.
    if masked:
        segments = [title]
    else:
        segments = _TITLE_DASH.split(title)
        if len(segments) < 2:
            return False
    for index, segment in enumerate(segments):
        words = re.split(r"[ \t]+", segment)
        if index == 0 and len(words) < (3 if masked else 2):
            return False
        for pos, word in enumerate(words):
            allow_tag = pos >= 2 if masked else index > 0
            valid = bool(_TITLE_WORD.fullmatch(word)) or (
                allow_tag and bool(_TITLE_TAG.fullmatch(word))
            )
            if not valid or word.upper() in _SQL_TITLE_WORDS:
                return False
    return True


def _is_metadata_record(line: str, *, masked: bool = False) -> bool:
    line = line.strip(" \t")
    table = "|" in line
    if table:
        prefix, _, rest = line.partition("|")
        if prefix and line.endswith("|") and _CJK_LABEL.fullmatch(prefix):
            line = "|" + rest
        cells = line.removeprefix("|").removesuffix("|").split("|")
    else:
        # Consume a leading label before splitting commas inside its annotation.
        line = _CJK_LABEL.sub("", line.removesuffix("。"))
        if line.endswith((")", "）")):
            opening = "(" if line.endswith(")") else "（"
            title, marker, metadata = line[:-1].partition(opening)
            if not marker or not _is_metadata_title(title.rstrip(" \t"), masked=masked):
                return False
            clauses = _METADATA_SEPARATOR.split(metadata)
            if len(clauses) != 2 or not all(
                _CJK_LABEL.match(clause.lstrip(" \t")) for clause in clauses
            ):
                return False
            cells = [title, *clauses]
        else:
            cells = _METADATA_SEPARATOR.split(line)
    dated = counted = titled = False
    for raw in cells:
        cell = raw.strip(" \t")
        if table and cell in ("", "—", "-"):
            continue
        if not table:
            cell = _CJK_LABEL.sub("", cell)
        if _METADATA_COUNT.fullmatch(cell):
            counted = True
        elif _is_metadata_date(cell):
            dated = True
        elif not titled and _is_metadata_title(cell, masked=masked):
            titled = True
        else:
            return False
    return dated and counted and titled


def _has_sql_statement(normalized: str) -> bool:
    if contains_sql_clause_or_operator(normalized) or _parses_as_physical_sql(normalized):
        return True
    if ";" in normalized:
        return any(
            _parses_as_physical_sql(part)
            for part in re.split(r";+", normalized)
            if part.strip()
        )
    return False


def mask_metadata_title_dashes(text: str) -> str:
    """Check unmasked SQL first, then validate original cells before normalization."""
    if not _TITLE_DASH.search(text) or not _METADATA_DATE.search(text):
        return text
    normalized = _normalize_subtraction(unicodedata.normalize("NFKC", text))
    if _has_sql_statement(normalized):
        return text
    non_metadata = "\n".join(line for line in text.splitlines() if not _is_metadata_record(line))
    if non_metadata.strip() and _has_sql_statement(
        _normalize_subtraction(unicodedata.normalize("NFKC", non_metadata))
    ):
        return text

    def mask_line(match: re.Match[str]) -> str:
        line = match.group()
        if not _is_metadata_record(line):
            return line
        masked = re.sub(r"(?<=[ \t])-(?=[ \t])", " ", line)
        # Mask balanced metadata suffix parens only when verified on the original
        # dash-bearing title line so ordinary whitespace cannot fabricate a title.
        suffix = re.search(r"[(（]([^()（）]*)[)）](。?[ \t]*)$", masked)
        if suffix and "|" not in masked:
            masked = masked[: suffix.start()] + ", " + suffix[1] + suffix[2]
        return masked

    return re.sub(r"[^\r\n]+", mask_line, text)


def _normalize_subtraction(text: str) -> str:
    cleaned = _INVISIBLE.sub("", text)
    cleaned = _TRAILING_MINUS.sub(" - ", cleaned)
    return _LEADING_MINUS.sub(r"\1 - ", cleaned)


def _normalize_public_prose(text: str) -> str:
    normalized = _normalize_subtraction(unicodedata.normalize("NFKC", text))
    if any(chr(code) in normalized for code in _UNICODE_SQL_OPS):
        normalized = normalized.translate(_UNICODE_SQL_OPS)
    if "-" in normalized or "/" in normalized:
        normalized = _CALENDAR_DATE.sub(" ", normalized)
        normalized = _HYPHEN_CODE.sub(" ", normalized)
        normalized = _ABBREV_SLASH_TOKEN.sub(" ABBREV ", normalized)
    return normalized


def _contains_binary_arithmetic(
    normalized: str, original: str, *, arithmetic_only: bool = False
) -> bool:
    # Detect table columns before date removal or line folding changes their boundaries.
    scanned = (
        _normalize_public_prose(_mask_markdown_table_pipes(original))
        if "|" in normalized
        else normalized
    )
    if not any(op in scanned for op in "+*/^&|<>~-"):
        return False
    if "'" in scanned and "-" in scanned and _QUOTED_SUBTRACTION.search(scanned):
        return True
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


def contains_sql_clause_or_operator(normalized: str) -> bool:
    return bool(_SQL_CLAUSE_OR_OP.search(normalized))


def contains_sql_predicate_or_expression(text: str) -> bool:
    return _contains_sql_expression(text, allow_titles=True)


def _contains_sql_expression(text: str, *, allow_titles: bool) -> bool:
    prose = mask_metadata_title_dashes(text) if allow_titles else text
    normalized = _normalize_public_prose(prose)
    if (
        _has_sql_statement(normalized)
        or bool(_SQL_MARKERS.search(normalized))
        or _contains_binary_arithmetic(normalized, prose)
        or contains_sql_qualified_ref(text)
    ):
        return True
    return any(_parses_as_physical_sql(part) for part in _candidate_sql_fragments(normalized))


def contains_sql_arithmetic(text: str) -> bool:
    prose = mask_metadata_title_dashes(text)
    normalized = _normalize_public_prose(prose)
    return bool(_FILTER_ARITH_SQL.search(normalized)) or _contains_binary_arithmetic(
        normalized, prose, arithmetic_only=True
    )


def unsafe_public_text(text: str) -> bool:
    if has_unsafe_source_scalar(text):
        return True
    if _DEFAULT_SCOPE_LABEL.fullmatch(unicodedata.normalize("NFKC", text.strip())):
        return False
    return contains_sql_predicate_or_expression(text)
