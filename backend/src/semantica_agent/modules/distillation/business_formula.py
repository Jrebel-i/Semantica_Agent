"""Classify verified rule formulas without changing their evidence or resolving dependencies."""

import ast
import math
import re
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction

from sqlglot.dialects.doris import Doris

from semantica_agent.semantic_audit.grounding import validate_public_content
from semantica_agent.semantic_audit.public_text import unsafe_business_formula

from .evidence_identity import Rule, verified_aggregate_expression
from .formula_syntax import split_top_level_assignment
from .sql_variant_admission import is_sql_metric_expression


class FormulaClass(StrEnum):
    ARITHMETIC = "arithmetic"
    PHYSICAL_SQL = "physical_sql"
    BUSINESS_COMPOSITION = "business_composition"
    INVALID = "invalid"


@dataclass(frozen=True)
class FormulaAnalysis:
    kind: FormulaClass
    references: tuple[str, ...]


_INVALID = FormulaAnalysis(FormulaClass.INVALID, ())
_DOTTED_NAME = r"\b[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+\b"
_REF = re.compile(rf"\$\{{([^{{}}]+)\}}|({_DOTTED_NAME})")
_QUOTED_SQL_LITERAL = re.compile(r"'(?:''|[^'])*'")
_DOT_TOKEN = re.compile(r"[\w.]+(?:(?<=[0-9][eE])[+-][\w.]*)?")
_FLOAT_TOKEN = re.compile(r"(?:\d+\.\d+|\.\d+)(?:[eE][+-]?\d+)?", re.ASCII)
_DOTTED_IDENT_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)+", re.ASCII)
_NON_RESERVED_FORMULA_NAMES = frozenset(
    {
        "DATE",
        "TIME",
        "KEY",
        "VALUE",
        "TYPE",
        "LEVEL",
        "NAME",
        "CODE",
        "STATUS",
        "TEXT",
        "DATA",
        "TOTAL",
        "INDEX",
        "COMMENT",
        "SOURCE",
        "TARGET",
        "SCOPE",
        "RESULT",
        "YEAR",
        "MONTH",
        "DAY",
        "HOUR",
        "MINUTE",
        "SECOND",
        "COUNT",
        "SUM",
        "AVG",
        "MIN",
        "MAX",
        "NUMBER",
        "PERCENT",
    }
)
_SQL_VALUE_KEYWORDS = (
    frozenset(
        part.upper()
        for token in Doris.Tokenizer.KEYWORDS
        for part in token.split()
        if part.isascii() and part.isalpha()
    )
    | {
        "NONE",
        "RETURN",
        "RETURNING",
        "UNKNOWN",
        "ISNULL",
        "NOTNULL",
        "COLLATE",
        "QUALIFY",
        "LATERAL",
        "RECURSIVE",
        "TABLESAMPLE",
        "PIVOT",
        "UNPIVOT",
    }
) - _NON_RESERVED_FORMULA_NAMES
_FORMULA_AST_OPS = (
    ast.Expression,
    ast.BinOp,
    ast.UnaryOp,
    ast.Constant,
    ast.Name,
    ast.Attribute,
    ast.Call,
    ast.Load,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.Div,
    ast.Mod,
    ast.Pow,
    ast.UAdd,
    ast.USub,
)
_FORMULA_UNICODE_OPS = str.maketrans({"×": "*", "÷": "/", "−": "-"})


def _normalize_formula_outside_quotes(text: str) -> str:
    parts = []
    pos = 0
    for match in _QUOTED_SQL_LITERAL.finditer(text):
        parts.append(unicodedata.normalize("NFKC", text[pos : match.start()]))
        parts.append(match[0])
        pos = match.end()
    parts.append(unicodedata.normalize("NFKC", text[pos:]))
    return "".join(parts)


_ALLOWED_FORMULA_FUNCS = frozenset(
    {
        "ROUND",
        "ABS",
        "FLOOR",
        "CEIL",
        "CEILING",
        "COALESCE",
        "NULLIF",
        "IFNULL",
        "NVL",
        "LEAST",
        "GREATEST",
        "POWER",
        "POW",
        "SQRT",
        "MOD",
        "TRUNC",
        "TRUNCATE",
        "SUM",
        "AVG",
        "MIN",
        "MAX",
        "COUNT",
        "AGG",
    }
)
_MAX_INT_LITERAL = 10**38
_MAX_CONST_BITS = 2048
_MAX_FORMULA_LEN = 2048
_MAX_AST_DEPTH = 32
_MAX_AST_NODES = 256
_UNDERSCORE_NUMBER = re.compile(r"(?<![A-Za-z_\u4e00-\u9fff])\d[\d.]*+(?:[eE][+-]?\d*+)?_")
_CJK_QUALIFIER = re.compile(r"^[\u4e00-\u9fff][\u4e00-\u9fff0-9_]*$")
_VALID_VAR_NAME = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*|[\u4e00-\u9fffA-Za-z0-9_]*[\u4e00-\u9fff][\u4e00-\u9fffA-Za-z0-9_]*)$"
)
_CONST_ERR = object()


def _bounded_fraction(val: Fraction) -> Fraction | object:
    if (
        val.numerator.bit_length() > _MAX_CONST_BITS
        or val.denominator.bit_length() > _MAX_CONST_BITS
    ):
        return _CONST_ERR
    return val


def _formula_nodes(tree: ast.AST) -> list[ast.AST]:
    """Visit parents before their children so reverse order evaluates each constant once."""
    stack: list[tuple[ast.AST, int]] = [(tree, 0)]
    nodes = []
    while stack:
        node, depth = stack.pop()
        if len(nodes) >= _MAX_AST_NODES or depth > _MAX_AST_DEPTH:
            return []
        if not isinstance(node, _FORMULA_AST_OPS):
            return []
        nodes.append(node)
        for child in ast.iter_child_nodes(node):
            stack.append((child, depth + 1))
    return nodes


def _const_number(node: ast.AST, source: bytes, values: dict[ast.AST, Fraction]):
    if isinstance(node, ast.Constant):
        if type(node.value) is int:
            return _CONST_ERR if abs(node.value) > _MAX_INT_LITERAL else Fraction(node.value)
        if type(node.value) is not float or not math.isfinite(node.value):
            return _CONST_ERR
        # Single-line AST offsets are UTF-8 bytes. Check scale before forming a ratio.
        try:
            val = Decimal(source[node.col_offset : node.end_col_offset].decode("ascii"))
        except (ArithmeticError, ValueError):
            return _CONST_ERR
        if not val:
            return Fraction(0)
        if val.adjusted() < -_MAX_CONST_BITS or val.copy_abs() > _MAX_INT_LITERAL:
            return _CONST_ERR
        return _bounded_fraction(Fraction(val))
    if isinstance(node, ast.UnaryOp):
        inner = values.get(node.operand)
        return -inner if inner is not None and isinstance(node.op, ast.USub) else inner
    if isinstance(node, ast.BinOp):
        left, right = values.get(node.left), values.get(node.right)
        if isinstance(node.op, (ast.Div, ast.Mod)) and right == 0:
            return _CONST_ERR
        if left is None or right is None:
            return None
        try:
            if isinstance(node.op, ast.Add):
                return _bounded_fraction(left + right)
            if isinstance(node.op, ast.Sub):
                return _bounded_fraction(left - right)
            if isinstance(node.op, ast.Mult):
                return _bounded_fraction(left * right)
            if isinstance(node.op, ast.Div):
                return _bounded_fraction(left / right)
            if isinstance(node.op, ast.Mod):
                return _bounded_fraction(left % right)
            if isinstance(node.op, ast.Pow):
                if right.denominator == 1 and abs(right.numerator) <= 32:
                    exp_int = right.numerator
                    if left == 0 and exp_int < 0:
                        return _CONST_ERR
                    return _bounded_fraction(left**exp_int)
                return _CONST_ERR
        except (ArithmeticError, ValueError, OverflowError):
            return _CONST_ERR
    return None


def _valid_arithmetic_rhs(rhs: str) -> bool:
    expr = re.sub(r"\$\{[^{}]+\}", " __ref__ ", rhs).translate(_FORMULA_UNICODE_OPS).strip()
    if (
        not expr
        or len(expr) > _MAX_FORMULA_LEN
        or any(ch in expr for ch in "[]{}#;\\\r\n")
        or "**" in expr
        or re.search(r"\b0[xXoObB][0-9a-fA-F_]+", expr)
        or _UNDERSCORE_NUMBER.search(expr, 0, expr.rfind("_") + 1)
        or re.search(r",\s*\)", expr)
        or re.search(r"(?:\w|\))[ \t]+\(", expr)
        or re.search(r"\)\s*\(", expr)
    ):
        return False
    expr = re.sub(r"(?<=\d)%(?=\s*(?:$|[+\-*/),]))", "/100", expr)
    expr = expr.replace("^", "**")
    try:
        nodes = _formula_nodes(ast.parse(expr, mode="eval"))
    except (SyntaxError, RecursionError, ValueError):
        return False
    if not nodes:
        return False
    source = expr.encode("utf-8")
    values = {}
    call_funcs = {node.func for node in nodes if isinstance(node, ast.Call)}
    for node in reversed(nodes):
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or not node.args:
                return False
            fname = node.func.id
            if fname.isascii():
                if fname.upper() not in _ALLOWED_FORMULA_FUNCS:
                    return False
            elif not _VALID_VAR_NAME.fullmatch(fname) or not all(
                isinstance(arg, ast.Name) and _CJK_QUALIFIER.fullmatch(arg.id) for arg in node.args
            ):
                return False
        elif isinstance(node, ast.Attribute):
            if (
                not isinstance(node.value, (ast.Name, ast.Attribute))
                or not node.attr.isascii()
                or node.attr.startswith("_")
            ):
                return False
        elif isinstance(node, ast.Name):
            if not _VALID_VAR_NAME.fullmatch(node.id):
                return False
            if node not in call_funcs and node.id.upper() in _SQL_VALUE_KEYWORDS:
                return False
        elif isinstance(node, (ast.Constant, ast.UnaryOp, ast.BinOp)):
            number = _const_number(node, source, values)
            if number is _CONST_ERR:
                return False
            if number is not None:
                values[node] = number
    return True


# Match an entire operand. Never hide adjacent numbers, references or attributes
# from the AST by replacing only a suffix of an invalid expression.
_MULTIWORD = re.compile(
    r"(?:^|(?<=[(,+*/-])) *([A-Za-z_\u4e00-\u9fff]\w*(?: +[A-Za-z_\u4e00-\u9fff]\w*)+)"
    r"(?= *(?:$|[),+*/-]))"
)


def _operand(match: re.Match[str]) -> str:
    words = match[1].split()
    # ORDER introduces a clause only with BY, which remains reserved.
    if any(
        not _VALID_VAR_NAME.fullmatch(word)
        or (word.upper() in _SQL_VALUE_KEYWORDS and word.upper() != "ORDER")
        for word in words
    ):
        return match[0]
    return "__term__"


def _arithmetic(rhs: str) -> bool:
    if len(rhs) > _MAX_FORMULA_LEN:
        return False
    expr = re.sub(r"[ \t\r\n]+", " ", rhs.translate(_FORMULA_UNICODE_OPS))
    depth = 0
    for char in expr:
        if char == "(":
            depth += 1
            if depth > _MAX_AST_DEPTH:
                return False
        elif char == ")":
            depth -= 1
    if re.search(r"[+*/-]", expr):
        expr = _MULTIWORD.sub(_operand, expr)
    return _valid_arithmetic_rhs(expr)


# Only sequences of words and list separators can be prose. Failed equations,
# calls, references, numeric expressions and comparisons never enter this grammar.
_PROSE_WORD = r"[^\W\d_][^\W_]*"
_PROSE = re.compile(rf"{_PROSE_WORD}(?:(?:\s*[,、]\s*|\s+){_PROSE_WORD})+")
_SQL_CLAUSE = re.compile(
    r"\b(?:by|having|limit|offset|distinct|then|else|end|into|as|with|except|intersect|"
    r"returning|values|qualify|partition|window|table|alter|create|truncate|exec)\b",
    re.IGNORECASE,
)


def _grounded_prose(rule: Rule, text: str, normalized: str) -> bool:
    if rule.statement_type != "formula" or not _PROSE.fullmatch(normalized.strip()):
        return False
    if _SQL_CLAUSE.search(normalized) or unsafe_business_formula(text):
        return False
    return re.sub(r"[\s|]+", "", text) in re.sub(r"[\s|]+", "", rule.assertion)


def analyze_business_formula(rule: Rule) -> FormulaAnalysis:
    """Return dependencies for the reducer, leaving coverage checks to the caller."""
    text = rule.formula or ""
    if not text.strip():
        return FormulaAnalysis(FormulaClass.ARITHMETIC, ())
    if validate_public_content(text):
        return _INVALID
    normalized = _normalize_formula_outside_quotes(text)
    unquoted = _QUOTED_SQL_LITERAL.sub(" '' ", normalized)
    for match in _DOT_TOKEN.finditer(unquoted):
        token = match[0]
        if "." in token and not (
            _DOTTED_IDENT_TOKEN.fullmatch(token) or _FLOAT_TOKEN.fullmatch(token)
        ):
            return _INVALID

    if re.search(r"[+\-]\s*[+\-]|[*/]\s*\+", unquoted.translate(_FORMULA_UNICODE_OPS)):
        return _INVALID
    refs = list(_REF.finditer(normalized))
    remainder = _REF.sub("", normalized)
    if "{" in remainder or "}" in remainder:
        return _INVALID
    if any(match[1] is not None and not match[1].strip() for match in refs):
        return _INVALID

    lhs, rhs = split_top_level_assignment(normalized)
    if lhs is not None and " ".join(lhs.split()) != " ".join(
        _normalize_formula_outside_quotes(rule.target).split()
    ):
        return _INVALID
    aggregate = verified_aggregate_expression(rule)
    if aggregate and text.rstrip().endswith(aggregate) and normalized.rstrip().endswith(aggregate):
        physical = aggregate
    elif (
        lhs in (None, rule.target)
        and text in rule.assertion
        and normalized == text
        and "${" not in normalized
        # SQLGlot treats a variable followed by a parenthesized number as a UDF.
        and not re.fullmatch(r"[A-Za-z]\s+\(\s*[.\d]+\s*\)", rhs)
        and is_sql_metric_expression(rhs)
    ):
        physical = rhs
    else:
        physical = None

    # Only columns inside a verified physical RHS are exempt from resolution.
    start = len(normalized.rstrip()) - len(physical) if physical else len(normalized)
    names = tuple(
        (match[1] or match[2]).strip()
        for match in refs
        if match[1] is not None or match.start() < start
    )
    if physical:
        return FormulaAnalysis(FormulaClass.PHYSICAL_SQL, names)
    if any(match[2] and match[2].count(".") > 1 for match in refs):
        return _INVALID
    if _arithmetic(rhs):
        return FormulaAnalysis(FormulaClass.ARITHMETIC, names)
    if _grounded_prose(rule, text, normalized):
        return FormulaAnalysis(FormulaClass.BUSINESS_COMPOSITION, ())
    return _INVALID
