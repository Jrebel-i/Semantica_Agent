"""Classify verified rule formulas without changing their evidence or resolving dependencies."""

import ast
import math
import re
import unicodedata
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from itertools import chain

import sqlglot
from sqlglot import exp
from sqlglot.dialects.doris import Doris

from semantica_agent.semantic_audit.grounding import _CLAUSE_NEGATION, validate_public_content
from semantica_agent.semantic_audit.public_text import unsafe_business_formula

from .evidence_identity import Rule, _specific, verified_aggregate_expression
from .formula_syntax import split_top_level_assignment
from .sql_variant_admission import _prepare_formula, is_sql_metric_expression


class FormulaClass(StrEnum):
    ARITHMETIC = "arithmetic"
    PHYSICAL_SQL = "physical_sql"
    BUSINESS_COMPOSITION = "business_composition"
    INVALID = "invalid"


@dataclass(frozen=True)
class FormulaAnalysis:
    kind: FormulaClass
    references: tuple[str, ...]
    # Preserve the original name-only equality contract for historical analyses.
    dotted_indices: frozenset[int] = field(default_factory=frozenset, compare=False)

    def occurrences(self):
        for index, name in enumerate(self.references):
            yield name, "dotted" if index in self.dotted_indices else "explicit"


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
_CONST_NULL = object()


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


def _constant_power(base: Fraction, exponent: Fraction, *, allow_fractional: bool = False):
    if base == 0 and exponent < 0:
        return _CONST_ERR
    if exponent.denominator != 1:
        if allow_fractional and base >= 0:
            return Fraction(0) if base == 0 else None
        return _CONST_ERR
    if abs(exponent) > 32:
        return _CONST_ERR
    return _bounded_fraction(base**exponent.numerator)


def _constant_call(name: str, args: list):
    """Fold exact numeric results only. None denotes an unknown operand, not SQL NULL."""
    if name in {"SUM", "AVG", "MIN", "MAX", "COUNT", "AGG"}:
        return None
    if name in {"IFNULL", "NVL", "NULLIF", "MOD", "POW", "POWER"} and len(args) != 2:
        return _CONST_ERR
    if name in {"ABS", "SQRT", "CEIL", "CEILING", "FLOOR"} and len(args) != 1:
        return _CONST_ERR
    if name in {"ROUND", "TRUNC", "TRUNCATE"} and len(args) > 2:
        return _CONST_ERR
    if name in {"COALESCE", "IFNULL", "NVL"}:
        return next((arg for arg in args if arg is not _CONST_NULL), _CONST_NULL)
    if name == "MOD" and args[1] == 0:
        return _CONST_ERR
    if name == "NULLIF":
        if None in args:
            return None
        return _CONST_NULL if args[0] == args[1] else args[0]
    if _CONST_NULL in args:
        return _CONST_NULL
    if None in args:
        return None

    value = args[0]
    if name == "ABS":
        return abs(value)
    if name == "FLOOR":
        return Fraction(math.floor(value))
    if name in {"CEIL", "CEILING"}:
        return Fraction(math.ceil(value))
    if name in {"POWER", "POW"}:
        return _constant_power(value, args[1], allow_fractional=True)
    if name == "SQRT":
        if value < 0:
            return _CONST_ERR
        root = Fraction(math.isqrt(value.numerator), math.isqrt(value.denominator))
        return root if root * root == value else None
    if name == "MOD":
        return _bounded_fraction(value - math.trunc(value / args[1]) * args[1])
    if name == "LEAST":
        return min(args)
    if name == "GREATEST":
        return max(args)
    if name in {"ROUND", "TRUNC", "TRUNCATE"}:
        digits = args[1] if len(args) == 2 else Fraction(0)
        if digits.denominator != 1 or abs(digits) > _MAX_CONST_BITS // 4:
            return _CONST_ERR
        scale = Fraction(10) ** digits.numerator
        magnitude = abs(value) * scale
        if name == "ROUND":
            magnitude += Fraction(1, 2)  # Decimal ties round away from zero.
        result = math.trunc(magnitude) / scale
        return _bounded_fraction(-result if value < 0 else result)
    return None


def _const_number(node: ast.AST, source: bytes, values: dict[ast.AST, object]):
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
        if inner is _CONST_NULL:
            return _CONST_NULL
        return -inner if inner is not None and isinstance(node.op, ast.USub) else inner
    if isinstance(node, ast.BinOp):
        left, right = values.get(node.left), values.get(node.right)
        if isinstance(node.op, (ast.Div, ast.Mod)) and right in (0, _CONST_NULL):
            return _CONST_ERR
        if _CONST_NULL in (left, right):
            return _CONST_NULL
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
                return _constant_power(left, right)
        except (ArithmeticError, ValueError, OverflowError):
            return _CONST_ERR
    return None


def _arithmetic_nodes(expr: str) -> list[ast.AST]:
    """Return an empty list for syntax outside the shared numeric expression grammar."""
    if len(expr) > _MAX_FORMULA_LEN or "\n" in expr or "\r" in expr:
        return []
    try:
        nodes = _formula_nodes(ast.parse(expr, mode="eval"))
    except (SyntaxError, RecursionError, ValueError):
        return []
    call_funcs = {node.func for node in nodes if isinstance(node, ast.Call)}
    for node in nodes:
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or not node.args:
                return []
            fname = node.func.id
            if fname.isascii():
                if fname.upper() not in _ALLOWED_FORMULA_FUNCS:
                    return []
            elif not _VALID_VAR_NAME.fullmatch(fname) or not all(
                isinstance(arg, ast.Name) and _CJK_QUALIFIER.fullmatch(arg.id) for arg in node.args
            ):
                return []
        elif isinstance(node, ast.Attribute):
            if (
                not isinstance(node.value, (ast.Name, ast.Attribute))
                or not node.attr.isascii()
                or node.attr.startswith("_")
            ):
                return []
        elif isinstance(node, ast.Name):
            if not _VALID_VAR_NAME.fullmatch(node.id):
                return []
            if node not in call_funcs and node.id.upper() in _SQL_VALUE_KEYWORDS:
                return []
        elif isinstance(node, ast.Constant) and type(node.value) not in (int, float):
            return []
    return nodes


def _valid_constants(expr: str, nodes: list[ast.AST]) -> bool:
    source = expr.encode("utf-8")
    values = {}
    for node in reversed(nodes):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            number = _constant_call(node.func.id.upper(), [values.get(arg) for arg in node.args])
        else:
            number = _const_number(node, source, values)
        if number is _CONST_ERR:
            return False
        if number is not None:
            values[node] = number
    return True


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
    nodes = _arithmetic_nodes(expr)
    return bool(nodes) and _valid_constants(expr, nodes)


# Match an entire operand. Never hide adjacent numbers, references or attributes
# from the AST by replacing only a suffix of an invalid expression.
_MULTIWORD = re.compile(
    r"(?:^|(?<=[(,+*/^%-])) *([A-Za-z_\u4e00-\u9fff]\w*(?: +[A-Za-z_\u4e00-\u9fff]\w*)+)"
    r"(?= *(?:$|[),+*/^%-]))"
)


def _operand(match: re.Match[str]) -> str:
    words = match[1].split()
    # A non-ASCII description followed by an ASCII physical identifier isn't an arithmetic operand.
    has_non_ascii = any(not word.isascii() for word in words)
    has_ascii_ident = any("_" in word and word.isascii() for word in words)
    if _SQL_CLAUSE.search(match[1]) or (has_non_ascii and has_ascii_ident) or any(
        not _VALID_VAR_NAME.fullmatch(word)
        or (
            word.upper() in _SQL_VALUE_KEYWORDS
            and word.upper() not in {"ORDER", "GROUP", "BY", "WITH"}
        )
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
    # A sign attached to a described physical identifier is ambiguous with subtraction.
    if "_" in expr and re.search(
        r"[^\W\d_A-Za-z][^\W_]* [+-][A-Za-z_][A-Za-z0-9_]*", expr
    ):
        return False
    if re.search(r"[+\-]\s*[+\-]|[*/]\s*\+", expr):
        return False
    if re.search(r"[+*/^%-]", expr):
        expr = _MULTIWORD.sub(_operand, expr)
    return _valid_arithmetic_rhs(expr)


# Only sequences of words and list separators can be prose. Failed equations,
# calls, references, numeric expressions and comparisons never enter this grammar.
_PROSE_WORD = r"[^\W\d_][^\W_]*"
_PROSE = re.compile(rf"{_PROSE_WORD}(?:(?:\s*[,、]\s*|\s+){_PROSE_WORD})+")
_SQL_CLAUSE = re.compile(
    r"^\s*(?:show|use|grant|revoke|explain|describe|desc|set|begin|commit|rollback|drop|"
    r"delete|insert|update|merge|call|select|with|create|alter|truncate|exec|execute)\b"
    r"|\b(?:(?:group|order|partition)\s+by|case\s+when|having|limit|offset|distinct|then|"
    r"else|end|into|as|except|intersect|returning|values|qualify|window|table)\b",
    re.IGNORECASE,
)
_SQL_COMMAND_KEYWORDS = frozenset(
    {
        "ALTER",
        "ANALYZE",
        "BEGIN",
        "CALL",
        "CLOSE",
        "COMMIT",
        "COPY",
        "CREATE",
        "DEALLOCATE",
        "DECLARE",
        "DELETE",
        "DESC",
        "DESCRIBE",
        "DO",
        "DROP",
        "EXEC",
        "EXECUTE",
        "EXPLAIN",
        "FETCH",
        "GRANT",
        "INSERT",
        "LOAD",
        "LOCK",
        "MERGE",
        "OPEN",
        "PRAGMA",
        "PREPARE",
        "RELEASE",
        "REPLACE",
        "REVOKE",
        "ROLLBACK",
        "SAVEPOINT",
        "SET",
        "SHOW",
        "TRUNCATE",
        "UNLOCK",
        "UPDATE",
        "USE",
        "VACUUM",
    }
)
_PROSE_NEGATION_BEFORE = re.compile(
    r"(?:不|非|未|无|勿|莫|否|不得|不可|不能|不应|无需|禁止|严禁|不再|不要|避免|免于|"
    r"不允许|不可以|不应当|不准|不必|免予|"
    r"\b(?:not|no|never|without|except|exclude)\b)"
    r"(?:\s*(?:再|继续|重复|直接|进行|予以|加以|采用|使用))*\s*$",
    re.IGNORECASE,
)
_PROSE_TRAILING_CONTINUATION = re.compile(
    r"^(?:[\w.`．]|[ \t]*(?:[+\-*/=<>!≠≤≥]|\b(?:AND|OR|IN|IS|LIKE|BETWEEN)\b))",
    re.IGNORECASE,
)
_PROSE_NEGATION_ANY = re.compile(
    r"(?:不|非|未|无|勿|莫|否|不得|不可|不能|不应|无需|禁止|严禁|不再|不要|避免|免于|"
    r"不允许|不可以|不应当|不准|不必|免予|"
    r"\b(?:not|no|never|without|except|exclude)\b)",
    re.IGNORECASE,
)
_PROSE_IDENTIFIER = r"[A-Za-z_][A-Za-z0-9_]{0,127}"
_SUMMARY_ACTION = r"(?:使用|采用|按|按照|以|取|对)"
_SUMMARY_VERB = r"(?:汇总|求和|合计|计算|计数|求平均)"
_SUMMARY_OPERAND = rf"(?:{_PROSE_IDENTIFIER}|`{_PROSE_IDENTIFIER}`)"
_SUMMARY_START = re.compile(
    rf"{_SUMMARY_ACTION}\s+(?:{_PROSE_IDENTIFIER}|`{_PROSE_IDENTIFIER}(?:\.{_PROSE_IDENTIFIER})?`)"
    rf"(?:\s*[,，、/+\-*×÷]\s*\S+|\s+)"
)
_SUMMARY_SHAPE = re.compile(
    rf"^{_SUMMARY_ACTION}\s+(?:{_PROSE_IDENTIFIER}|`{_PROSE_IDENTIFIER}(?:\.{_PROSE_IDENTIFIER})?`)"
    rf"(?:\s*[,，、/+\-*×÷]\s*\S+|\s+).*?{_SUMMARY_VERB}",
    re.S,
)
_SUMMARY_CALC_CLAUSE = re.compile(r"(?:加|减|乘|除|另取|再取|加上|减去|扣除|剔除|累加|合并)")
_IDENTIFIER_SUMMARY = re.compile(
    rf"(?P<words>{_SUMMARY_ACTION})[ \t]+(?P<operand>{_SUMMARY_OPERAND})"
    rf"[ \t]+{_SUMMARY_VERB}"
)
_IDENTIFIER_PROSE = re.compile(
    rf"(?P<words>(?:{_PROSE_WORD}[ \t]+){{1,8}})"
    rf"(?P<operand>{_PROSE_IDENTIFIER}|`{_PROSE_IDENTIFIER}(?:\.{_PROSE_IDENTIFIER})?`)"
)
_PLACEHOLDER_UNITS = frozenset(
    {"none", "na", "null", "unknown", "tbd", "暂无", "待定", "无", "空", "未知", "待补充", "待确认"}
)
_AGGREGATE_CALL = re.compile(r"\b(?:SUM|AVG|MIN|MAX|COUNT)\s*\(", re.IGNORECASE)
_AGGREGATE_NAMES = frozenset({"SUM", "AVG", "MIN", "MAX", "COUNT"})


def _qualification_clauses(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"[,，;；。.]+", text) if s.strip()]


_ACTION = r"(?:保留|计入|按|以|取|采用|使用|对|针对|当|若)"
_ROLE = r"(?:作为|计作|视为|处理|计算|时|后|前|的)"
_OPERAND = re.compile(rf"{_ACTION}([\u3400-\u9fff]{{2,}}?){_ROLE}[\u3400-\u9fff]*")
_CONNECTOR = re.compile(rf"{_ACTION}|{_ROLE}")


def _unsafe_qualifications(text: str) -> bool:
    for suffix in (text, unicodedata.normalize("NFKC", text)):
        # Check dotted names before splitting sentence-final periods.
        if re.search(r"\w\.\w", suffix):
            return True
        for clause in _qualification_clauses(suffix):
            if (
                _SQL_CLAUSE.search(clause)
                or re.search(r"[+*/%=<>!≠≤≥−×÷$＄{}｛｝^|&~`()-]", clause)
                or any(
                    word.upper() in _SQL_COMMAND_KEYWORDS or word.upper() in _SQL_VALUE_KEYWORDS
                    for word in re.findall(_PROSE_IDENTIFIER, clause)
                )
            ):
                return True
    return False


def same_assertion(left: str, right: str) -> bool:
    def normalized(text: str) -> str:
        return re.sub(r"\s*([，。；：])\s*", r"\1", text.strip())

    return left == right or normalized(left) == normalized(right)


def _sibling_clauses(
    rule: Rule, sibling: Rule, trailing: list[str], *, facet: bool = False
) -> set[str]:
    # Match whole clauses in order. A negated or extended assertion must never
    # qualify by containing the original text as a substring.
    if (
        not isinstance(sibling, Rule)
        or sibling is rule
        or sibling.statement_type in {"reference", "skip", "scenario", "process"}
    ):
        return set()
    if facet and not same_assertion(sibling.assertion, rule.assertion):
        return set()
    clauses = (
        trailing
        if facet or sibling.assertion == rule.assertion
        else _qualification_clauses(sibling.assertion)
    )
    if not clauses or not any(
        trailing[i : i + len(clauses)] == clauses for i in range(len(trailing))
    ):
        return set()
    grounded = {item.strip() for item in sibling.exceptions}
    negative = {c for c in clauses if _CLAUSE_NEGATION.search(c.casefold())}
    if not grounded.issubset(negative):
        return set()
    affirmative = [c for c in clauses if c not in negative]
    for item in sibling.conditions:
        item = item.strip()
        if _CONNECTOR.fullmatch(item):
            return set()
        if item in affirmative:
            grounded.add(item)
            continue
        matches = [
            clause
            for clause in affirmative
            if (match := _OPERAND.fullmatch(clause))
            and match[1] == item
            and clause.count(item) == 1
        ]
        if len(matches) != 1 or (facet and not _FACET_ATOM.fullmatch(matches[0])):
            return set()
        grounded.add(matches[0])
    return grounded


_FacetLookup = Callable[[], Iterable[Rule]]
_FACET_VALUE = r"(?:正负值|正负数|正负号|正值|正数|正号|负值|负数|负号|零值|空值|异常值|原值|符号)"
_FACET_ACTION = r"(?:保留|计入|取|采用|使用|保持|沿用|维持|包含|允许|纳入)"
_FACET_ROLE = (
    r"(?:(?!(?:指标|对象|字段|列名|数据表|来源表))"
    r"[^\W\d_A-Za-z不非无未禁免忌且并或及与由对仅限针适]{2,6})"
)
_FACET_ATOM = re.compile(
    rf"(?:{_FACET_ACTION}{_FACET_VALUE}(?:(?:作为|计作|视为)(?:{_FACET_VALUE}|{_FACET_ROLE}))?"
    rf"|{_FACET_VALUE}(?:均|都)?{_FACET_ACTION}"
    rf"|{_FACET_VALUE}(?:按|以){_FACET_VALUE}(?:处理|计算)"
    rf"|(?:将)?{_FACET_VALUE}(?:设为|计作|视为)(?:{_FACET_VALUE}|{_FACET_ROLE}))"
)
_OWNED_CONTINUATION = re.compile(
    rf"^(?:{_FACET_ACTION}|{_FACET_VALUE}|不|非|无|未|禁|免|切忌|按|以|仅|当|若|如果|将)"
)


def _facet_values(text: str) -> set[str]:
    values = set(re.findall(_FACET_VALUE, text))
    if values & {"正负值", "正负数"}:
        values.update(("正负值", "正负数", "正值", "负值", "正数", "负数"))
    if values & {"正值", "正数"}:
        values.update(("正值", "正数"))
    if values & {"负值", "负数"}:
        values.update(("负值", "负数"))
    if values & {"正负号", "符号"}:
        values.update(("正负号", "符号", "正号", "负号"))
    return values


def _negative_values(trailing: list[str]) -> set[str]:
    # Include prohibitions already covered by local fields or exact siblings.
    values = set()
    for clause in trailing:
        text = re.sub(r"(?<=[\u3400-\u9fff])\s+(?=[\u3400-\u9fff])", "", clause)
        if (
            _CLAUSE_NEGATION.search(text.casefold())
            or _PROSE_NEGATION_ANY.search(text)
            or re.search(r"切忌|禁用|忌用", text)
        ):
            values.update(_facet_values(text))
    return values


def _same_subject_context(rule: Rule, clause: str, after: str) -> bool:
    if clause.startswith((rule.target, rule.object)):
        return True
    pos = after.find(clause)
    if pos < 0:
        return False
    segments = re.split(r"[。；;]", after[:pos])
    prefix = segments[-1].strip(" ,，\t\n")
    if len(segments) > 1:
        # A clause in a later sentence must either stand directly under the
        # target or continue a sentence explicitly headed by the target.
        if prefix and not prefix.startswith((rule.target, rule.object)):
            return False
    for prev in re.split(r"[,，]", prefix):
        prev = prev.strip()
        if not prev or prev.startswith((rule.target, rule.object)):
            continue
        if not _OWNED_CONTINUATION.match(prev):
            return False
    return True


def _affirmative_facet(rule: Rule, clause: str, negative: set[str], after: str) -> bool:
    if not _same_subject_context(rule, clause, after):
        return False
    # Only whole structured conditions can own a conjunction. Each part must
    # independently have an implicit owner or name the exact target.
    for part in re.split(r"并且|且|并", clause):
        predicate = part.strip().removeprefix(rule.target).lstrip(" :：")
        if not _FACET_ATOM.fullmatch(predicate) or negative & _facet_values(predicate):
            return False
    return True


def qualification_measurements(rule: Rule, sibling: Rule) -> tuple[str | None, str | None] | None:
    units = {rule.unit, sibling.unit} - {None, "不适用"}
    precisions = {rule.precision, sibling.precision} - {None, "不适用"}
    if len(units) > 1 or len(precisions) > 1:
        return None
    return next(iter(units), None), next(iter(precisions), None)


def _qualifications_proved(
    rule: Rule,
    before: str,
    after: str,
    trailing: list[str],
    missing: set[str],
    verified_siblings: tuple[Rule, ...],
    facet_lookup: _FacetLookup | None,
) -> bool:
    # Pool only evidence that can coexist under a single unit/precision pair.
    # Keep alternatives so an unused sibling cannot poison a valid proof.
    coverage: dict[tuple[str | None, str | None], set[str]] = {}

    def add(sibling: Rule, clauses: set[str]) -> None:
        if not clauses:
            return
        key = qualification_measurements(rule, sibling)
        if key is not None:
            coverage.setdefault(key, set()).update(clauses)

    def complete() -> bool:
        # Only complementary partial measurements can form a new pair.
        units = {u for u, p in coverage if p is None}
        precisions = {p for u, p in coverage if u is None}
        pairs = ((u, p) for u in units for p in precisions)
        for unit, precision in chain(coverage, pairs):
            covered = set()
            for key in ((unit, precision), (unit, None), (None, precision), (None, None)):
                covered.update(coverage.get(key, ()))
            if missing <= covered:
                return True
        return False

    for sibling in verified_siblings:
        add(sibling, missing & _sibling_clauses(rule, sibling, trailing))
    if complete():
        return True
    prefix = before.strip().rstrip(":：").strip()
    if not facet_lookup or (prefix and prefix not in (rule.target, rule.object)):
        return False
    negative = _negative_values(trailing)
    allowed = {c for c in missing if _affirmative_facet(rule, c, negative, after)}
    if not allowed or not missing <= allowed.union(*coverage.values()):
        return False
    for sibling in facet_lookup():
        add(sibling, allowed & _sibling_clauses(rule, sibling, trailing, facet=True))
    return complete()


def _grounded_identifier_prose(
    rule: Rule,
    text: str,
    verified_siblings: tuple[Rule, ...] = (),
    facet_lookup: _FacetLookup | None = None,
) -> bool:
    # Summary verbs may follow one operand, with a bounded affirmative prefix.
    phrase = text.strip()
    summary = _SUMMARY_START.search(phrase)
    match = (_IDENTIFIER_SUMMARY if summary else _IDENTIFIER_PROSE).fullmatch(phrase)
    if not match or _SQL_CLAUSE.search(phrase):
        return False
    words = match["words"]
    parts = match["operand"].strip("`").split(".")
    tokens = (*words.split(), *parts)
    if unsafe_business_formula(words) or any(
        word.upper() in _SQL_VALUE_KEYWORDS or word.upper() in _SQL_COMMAND_KEYWORDS
        for word in tokens
    ):
        return False
    plain_phrase = phrase.replace("`", "")
    if plain_phrase.isascii():
        try:
            statement = sqlglot.parse_one(plain_phrase, read="doris")
        except (sqlglot.errors.SqlglotError, RecursionError):
            pass
        else:
            if isinstance(statement, (exp.Command, exp.Query, exp.DML, exp.DDL)):
                return False
    left = r"(?<![A-Za-z0-9_])" if phrase[0].isascii() else ""
    structured = tuple(
        item.strip() for item in (*rule.conditions, *rule.exceptions) if item.strip()
    )
    if any(item not in rule.assertion for item in structured):
        return False
    local_clauses = {clause for item in structured for clause in _qualification_clauses(item)}
    for found in re.finditer(left + re.escape(phrase), rule.assertion):
        before = rule.assertion[: found.start()]
        after = rule.assertion[found.end() :]
        if _PROSE_NEGATION_BEFORE.search(before):
            continue
        if summary:
            before_clause = re.split(r"[,，;；。.\n]+", before)[-1].strip()
            if (
                _CLAUSE_NEGATION.search(before_clause.casefold())
                or _PROSE_NEGATION_ANY.search(before_clause)
                or re.search(r"[+\-*/×÷=<>!≠≤≥]", before_clause)
                or re.search(_PROSE_IDENTIFIER, before_clause)
            ):
                continue
            if (
                re.match(r"^[ \t]*(?:[A-Za-z0-9_`]|[+\-*/×÷=<>!≠≤≥])", after)
                or _unsafe_qualifications(after)
                or any(
                    re.search(_PROSE_IDENTIFIER, clause) or _SUMMARY_CALC_CLAUSE.search(clause)
                    for clause in _qualification_clauses(after)
                )
            ):
                continue
        if _PROSE_TRAILING_CONTINUATION.match(after):
            continue
        trailing = _qualification_clauses(after)
        # A prohibition containing the affirmative text cannot own both clauses.
        missing = set(trailing) - local_clauses
        if missing:
            if (not verified_siblings and not facet_lookup) or _unsafe_qualifications(after):
                continue
            local_conds = tuple(item.strip() for item in rule.conditions if item.strip())
            local_excs = tuple(item.strip() for item in rule.exceptions if item.strip())
            if any(
                (
                    any(clause in item for item in local_excs)
                    and not _CLAUSE_NEGATION.search(clause.casefold())
                )
                or (
                    any(clause in item for item in local_conds)
                    and _CLAUSE_NEGATION.search(clause.casefold())
                )
                for clause in trailing
            ):
                continue
            if not _qualifications_proved(
                rule, before, after, trailing, missing, verified_siblings, facet_lookup
            ):
                continue
        return True
    return False


def _grounded_prose(
    rule: Rule,
    text: str,
    normalized: str,
    verified_siblings: tuple[Rule, ...] = (),
    facet_lookup: _FacetLookup | None = None,
) -> bool:
    if rule.statement_type != "formula":
        return False
    # A second identifier after a summary cannot become the final operand
    # of the more general prose grammar, even if the first has no underscore.
    if not _PROSE.fullmatch(normalized.strip()) or _SUMMARY_START.search(normalized.strip()):
        return text == normalized and _grounded_identifier_prose(
            rule, text, verified_siblings, facet_lookup
        )
    if _SQL_CLAUSE.search(normalized) or unsafe_business_formula(text):
        return False
    if normalized.isascii():
        try:
            statement = sqlglot.parse_one(normalized, read="doris")
        except (sqlglot.errors.SqlglotError, RecursionError):
            pass  # Ordinary prose need not parse as SQL.
        else:
            if isinstance(statement, (exp.Command, exp.Query, exp.DML, exp.DDL)):
                return False
    phrase = re.sub(r"[\s|]+", " ", text).strip()
    evidence = re.sub(r"[\s|]+", " ", rule.assertion)
    left = r"(?<![A-Za-z0-9_])" if phrase[0].isascii() else ""
    right = r"(?![A-Za-z0-9_])" if phrase[-1].isascii() else ""
    return bool(re.search(left + re.escape(phrase) + right, evidence))


def _unit_qualified_label(rule: Rule, lhs: str, labels: set[str]) -> bool:
    if "unit" in (getattr(rule, "defaulted_fields", None) or ()):
        return False
    unit = _normalize_formula_outside_quotes(rule.unit or "").strip()
    if (
        not _specific(unit)
        or unit.casefold() in _PLACEHOLDER_UNITS
        or not re.fullmatch(r"\w+|%", unit)
        or set(unit) <= {"_"}
    ):
        return False
    base_labels = {
        label
        for label in labels
        if not re.search(rf"(?:\s+{re.escape(unit)}|\({re.escape(unit)}\))$", label, re.I)
    }
    if not any(lhs in (f"{label} {unit}", f"{label}({unit})") for label in base_labels):
        return False
    assertion = " ".join(_normalize_formula_outside_quotes(rule.assertion or "").split())
    return bool(re.search(rf"(?<!\w){re.escape(lhs)}\s*=", assertion))


def _valid_qualified_aggregate_rhs(rhs: str) -> bool:
    probe = _REF.sub("__dep__", rhs)
    try:
        _, node = _prepare_formula(probe)
    except ValueError:
        return False
    for func in node.find_all(exp.Anonymous):
        if func.name.upper() in _AGGREGATE_NAMES:
            return False
    for agg in node.find_all((exp.Sum, exp.Avg, exp.Min, exp.Max)):
        if agg.args.get("expressions"):
            return False
    return True


def _is_qualification(line: str) -> bool:
    if "${" in line or "`" in line:
        return False
    if re.fullmatch(r"[\u3400-\u9fff]{1,16}(?:/[\u3400-\u9fff]{1,12})?(?:条件|要求|范围)", line):
        if re.search(r"计算|公式|比值|比率|除以|相除|加上|减去|乘以|求和", line):
            return False
        if "/" in line:
            stem = re.sub(r"(?:条件|要求|范围)$", "", line)
            left, right = stem.split("/", 1)
            if re.search(r"[值额数率量]$", left) or re.search(r"[值额数率量]$", right):
                return False
        return True
    if line.startswith("按") and not re.search(r"[=<>]|\bIN\b", line, re.I) and re.search(
        r"筛选|分组", line
    ):
        match = re.fullmatch(r"按(已确认的)?(.{1,128}?)筛选(?:或|/)分组", line)
        if not match or not (match[1] or match[2].endswith(("字段", "维度"))):
            return False
        labels = re.split(r"[、或]", match[2])
        return all(
            re.fullmatch(r"[\u3400-\u9fff]{1,24}", label)
            and label not in {"字段", "已确认的"}
            and not re.search(
                r"计算|公式|比值|比率|比例|除以|相除|相乘|相加|相减|乘以|加上|减去|"
                r"求和|合计|总计|平均|均值|差值|差额|筛选|分组|[加减乘除与和及]",
                label,
            )
            for label in labels
        )
    if not re.search(r"[=<>]|\bIN\b", line, re.I) or re.search(r"[;#]|--|/\*", line):
        return False
    unquoted = _QUOTED_SQL_LITERAL.sub(" '' ", line)
    if re.search(r"\(\s*,|,\s*,|,\s*\)", unquoted):
        return False
    try:
        test = sqlglot.parse_one(line, read="doris")
    except (sqlglot.errors.SqlglotError, RecursionError):
        return False
    if not isinstance(test.this, exp.Column) or any(
        n.comments or isinstance(n, exp.Star) for n in test.walk()
    ):
        return False
    if isinstance(test, exp.In):
        return bool(test.expressions) and all(isinstance(n, exp.Literal) for n in test.expressions)
    return isinstance(test, (exp.EQ, exp.NEQ, exp.LT, exp.LTE, exp.GT, exp.GTE)) and isinstance(
        test.expression, (exp.Column, exp.Literal)
    )


def analyze_business_formula(
    rule: Rule,
    *,
    verified_siblings: tuple[Rule, ...] = (),
    facet_lookup: _FacetLookup | None = None,
) -> FormulaAnalysis:
    """Return dependencies for the reducer, leaving coverage checks to the caller."""
    text = rule.formula or ""
    if not text.strip():
        return FormulaAnalysis(FormulaClass.ARITHMETIC, ())
    if validate_public_content(text):
        return _INVALID
    normalized = _normalize_formula_outside_quotes(text)
    unquoted = _QUOTED_SQL_LITERAL.sub(" '' ", normalized)
    if re.search(r"\bIN\s*\(\s*,|\bIN\s*\([^)]*(?:,\s*,|,\s*\))", unquoted, re.I):
        return _INVALID
    for match in _DOT_TOKEN.finditer(unquoted):
        token = match[0]
        if "." in token and not (
            _DOTTED_IDENT_TOKEN.fullmatch(token) or _FLOAT_TOKEN.fullmatch(token)
        ):
            return _INVALID

    if re.search(
        r"(?:^|\s)/(?=[A-Za-z0-9._-]*[A-Za-z])[A-Za-z0-9._-]+/"
        r"(?=[A-Za-z0-9._-]*[A-Za-z])[A-Za-z0-9._/-]+",
        normalized,
    ):
        return _INVALID
    refs = list(_REF.finditer(normalized))
    for match in refs:
        if match[1] is None:
            continue
        name = match[1].strip()
        if not name or (
            "." in name and (name.count(".") != 1 or not _DOTTED_IDENT_TOKEN.fullmatch(name))
        ):
            return _INVALID
    remainder = _REF.sub("", normalized)
    if "${" in remainder or re.search(r"[{}]", _QUOTED_SQL_LITERAL.sub("", remainder)):
        return _INVALID

    # Only project a complete, verbatim list locally. Mixed lists cannot be
    # parsed as SQL arithmetic on boolean results or lose an operand.
    base, *lines = re.split(r"\r?\n[ \t]*\+[ \t]*", text)
    if lines:
        qualifications = [_is_qualification(line.strip()) for line in lines]
        # A malformed filter clause can otherwise parse as an arithmetic identifier.
        if any(qualifications) or any(
            not re.search(r"[=<>]|\bIN\b", line, re.I)
            and re.match(r"按.*(?:筛选|分组)", line.strip())
            for line in lines
        ):
            if (
                not all(qualifications)
                or not base.strip()
                or rule.statement_type != "formula"
                or text.strip() != rule.assertion.strip()
                or any("\n" in line.strip() for line in lines)
            ):
                return _INVALID
            return analyze_business_formula(
                rule.model_copy(update={"formula": base, "assertion": base}),
                verified_siblings=verified_siblings,
            )

    lhs, rhs = split_top_level_assignment(normalized)
    if lhs is not None:
        lhs = " ".join(lhs.split())
        labels = {
            " ".join(_normalize_formula_outside_quotes(label).split())
            for label in (rule.target, rule.object, rule.display_label)
            if label
        }
        if lhs not in labels:
            if not _unit_qualified_label(rule, lhs, labels):
                return _INVALID
            if _AGGREGATE_CALL.search(_QUOTED_SQL_LITERAL.sub("''", rhs)):
                if not _valid_qualified_aggregate_rhs(rhs):
                    return _INVALID
            elif re.search(r"\(\s*[,)]|,\s*[,)]", _QUOTED_SQL_LITERAL.sub("''", rhs)):
                return _INVALID
    # The aggregate verifier accepts only the exact target as an assignment label.
    # After validating aliases above, verify the unchanged RHS independently.
    aggregate = verified_aggregate_expression(
        rule if lhs is None else rule.model_copy(update={"formula": rhs})
    )
    if aggregate and text.rstrip().endswith(aggregate) and normalized.rstrip().endswith(aggregate):
        physical = aggregate
    elif (
        text in rule.assertion
        and normalized == text
        and "${" not in normalized
        # SQLGlot treats a variable followed by a parenthesized number as a UDF.
        and not re.fullmatch(r"[A-Za-z]\s+\(\s*[.\d]+\s*\)", rhs)
        and is_sql_metric_expression(rhs)
    ):
        # Single-word arithmetic can also parse as SQL. Check its constants without
        # imposing business operator or percentage syntax on SQL expressions.
        numeric = " ".join(rhs.split()) if "'" not in rhs else rhs
        if not _valid_constants(numeric, _arithmetic_nodes(numeric)):
            return _INVALID
        physical = rhs
    else:
        physical = None

    # Only columns inside a verified physical RHS are exempt from resolution.
    start = len(normalized.rstrip()) - len(physical) if physical else len(normalized)
    visible = [m for m in refs if m[1] is not None or m.start() < start]
    names = tuple((m[1] or m[2]).strip() for m in visible)
    dotted = frozenset(i for i, m in enumerate(visible) if m[2] is not None)
    if physical:
        return FormulaAnalysis(FormulaClass.PHYSICAL_SQL, names, dotted)
    if any(match[2] and match[2].count(".") > 1 for match in refs):
        return _INVALID
    if _SUMMARY_SHAPE.match(rhs.strip()):
        if (
            rule.statement_type == "formula"
            and text == normalized
            and _grounded_identifier_prose(rule, text, verified_siblings, facet_lookup)
        ):
            return FormulaAnalysis(FormulaClass.BUSINESS_COMPOSITION, ())
        return _INVALID
    if _arithmetic(rhs):
        return FormulaAnalysis(FormulaClass.ARITHMETIC, names, dotted)
    if _grounded_prose(rule, text, normalized, verified_siblings, facet_lookup):
        return FormulaAnalysis(FormulaClass.BUSINESS_COMPOSITION, ())
    return _INVALID
